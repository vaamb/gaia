from __future__ import annotations

from abc import ABC, ABCMeta, abstractmethod
import asyncio
from asyncio import  Future, sleep, Task
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import inspect
from logging import getLogger, Logger
from pathlib import Path
import sys
import textwrap
from types import EllipsisType
import typing as t
from typing import Any, ClassVar, Literal, NamedTuple, Self, Type
from uuid import UUID, uuid4
import warnings
from weakref import WeakValueDictionary

from anyio.to_thread import run_sync
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosed

import gaia_validators as gv
from gaia_validators import safe_enum_from_name, safe_enum_from_value

from gaia.config import GaiaConfigHelper
from gaia.dependencies import check_dependencies
from gaia.exceptions import DeviceError, HardwareNotFound
from gaia.hardware._websocket import WebSocketHardwareManager
from gaia.hardware.multiplexers import Multiplexer
from gaia.hardware.utils import get_i2c, hardware_logger, is_raspi, uv_pkg_msg
from gaia.utils import format_error, pin_bcm_to_board, pin_board_to_bcm, pin_translation

if sys.version_info < (3, 15):
    from typing_extensions import sentinel

if t.TYPE_CHECKING:  # pragma: no cover
    from websockets import ServerConnection

    from gaia_validators.image import SerializableImage

    if is_raspi():
        from adafruit_blinka.microcontroller.bcm283x.pin import Pin
        import busio
    else:
        from gaia.hardware._compatibility import busio, Pin


class InvalidAddressError(ValueError):
    """Raised when an invalid address is provided."""
    pass


# ---------------------------------------------------------------------------
#   Enums
# ---------------------------------------------------------------------------
class Measure(Enum):
    """Enum representing different types of measurements that can be taken by hardware."""
    absolute_humidity = "absolute_humidity"
    aqi = "AQI"
    capacitive = "capacitive"
    dew_point = "dew_point"
    eco2 = "eCO2"
    humidity = "humidity"
    light = "light"
    moisture = "moisture"
    temperature = "temperature"
    tvoc = "TVOC"
    # Camera-specific measures
    mpri = "MPRI"
    ndrgi = "NDRGI"
    vari = "VARI"
    ndvi = "NDVI"


class Unit(Enum):
    """Enum representing different units of measurement."""
    celsius_degree = "°C"
    lux = "lux"
    gram_per_cubic_m = "g.m-3"
    ppb = "ppb"
    ppm = "ppm"
    rel_humidity = "% humidity"
    RWC = "RWC"


class SensorRead(NamedTuple):
    sensor_uid: str
    measure: str
    value: float | None


Capability = Literal[
    "actuator",
    "camera",
    "dimmer",
    "sensor",
    "switch",
]


Interface = Literal[
    "GPIO",
    "I2C",
    "OneWire",
    "PiCamera",
    "WebSocket",
]


# ---------------------------------------------------------------------------
#   Utility functions
# ---------------------------------------------------------------------------
def ip_is_valid(address: str) -> bool:
    import re

    ip_regex: str = r"(?:([0-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-5])(\.(?!$)|$)){4}"
    return bool(re.match(ip_regex, address))


def str_to_hex(address: str) -> int:
    if address.lower() in ("def", "default"):
        return 0
    return int(address, base=16)


# ---------------------------------------------------------------------------
#   Validation models
# ---------------------------------------------------------------------------
class WebSocketMessage(gv.BaseModel):
    uuid: UUID | None = None
    data: Any


# ---------------------------------------------------------------------------
#   Hardware address
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Address(ABC):
    """Represents a hardware address with support for different connection types.

    This class handles different types of hardware addresses including GPIO, I2C, SPI,
    and supports multiplexed connections.

    Attributes:
        main: The main address or pin number.
        multiplexer_address: The address of the multiplexer if used.
        multiplexer_channel: The channel number on the multiplexer if used.
    """
    main: int | str | None
    multiplexer_address: int | None
    multiplexer_channel: int | None

    @staticmethod
    def from_str(address_string: str) -> Address:
        """Initialize an Address from a string representation.

        Args:
            address_string: String representation of the address.

        Raises:
            InvalidAddressError: For invalid GPIO pin numbers.

        Example:
            # GPIO address
            addr = Address("GPIO_17")

            # I2C address without multiplexer
            addr = Address("I2C_0x10")

            # I2C address with multiplexer
            addr = Address("I2C_0x70#1@0x10")
        """
        address_components = address_string.split("_", maxsplit=1)
        address_type = address_components[0].lower()
        try:
            address_number = address_components[1]
        except IndexError:
            address_number = None

        # The hardware is using a standard GPIO pin
        if address_type in {"board", "bcm", "gpio"}:
            # These hardware need to have an address specified
            assert address_number is not None
            # Get the pin number in the proper format and validate it
            try:
                pin_number = int(address_number)
            except ValueError as e:
                raise InvalidAddressError(f"Invalid pin number: {address_number}") from e

            if address_type == "board":
                # Translate the pin number from "board" to "BCM" format
                if pin_number not in pin_board_to_bcm:
                    raise InvalidAddressError(f"Board pin {pin_number} is not a valid GPIO pin")
                pin_number = pin_translation(pin_number, "to_BCM")
            else:
                if pin_number not in pin_bcm_to_board:
                    raise InvalidAddressError(f"BCM pin {pin_number} is not a valid GPIO pin")
            return GPIOAddress(pin_number, None, None)

        # The hardware is using the I2C protocol
        elif address_type == "i2c":
            # These hardware need to have a str address specified
            assert isinstance(address_number, str)
            i2c_components = address_number.split("@")
            if len(i2c_components) == 1:
                # Format: "I2C_0x10", no multiplexer used
                try:
                    main = str_to_hex(i2c_components[0])
                except ValueError as e:
                    raise InvalidAddressError(f"Invalid I2C address: {i2c_components[0]}") from e
                multiplexer_address = None
                multiplexer_channel = None
            elif len(i2c_components) == 2:
                # Format: "I2C_0x70#1_0x10"
                try:
                    main = str_to_hex(i2c_components[1])
                    multiplexer_components = i2c_components[0].split("#")
                    if len(multiplexer_components) != 2:
                        raise ValueError
                    multiplexer_address = str_to_hex(multiplexer_components[0])
                    multiplexer_channel = int(multiplexer_components[1])
                except (ValueError, IndexError) as e:
                    raise InvalidAddressError(
                        "Invalid multiplexed I2C address format. Expected format: "
                        "'I2C_<multiplexer_addr>#<channel>@<device_addr>'"
                    ) from e
            else:
                raise InvalidAddressError(f"Invalid address type: {address_type}. {Address._hint()}")
            return I2CAddress(main, multiplexer_address, multiplexer_channel)

        # The hardware is using the one wire protocol
        elif address_type == "onewire":
            main = address_number if address_number != "default" else None
            return OneWireAddress(main, None, None)

        # The hardware is a Pi Camera
        elif address_type.lower() == "picamera":
            return PiCameraAddress(None, None, None)

        # The hardware is using WebSockets
        elif address_type.lower() == "websocket":
            if address_number is not None and not ip_is_valid(address_number):
                raise InvalidAddressError(
                    "Invalid websocket address format. Expected format: "
                    "'WEBSOCKET' or 'WEBSOCKET_<remote_ip_addr>'"
                )
            return WebSocketAddress(address_number, None, None)

        # The hardware is using the SPI protocol
        elif address_type == "spi":
            raise NotImplementedError("SPI address type is not currently supported.")
        # The address is not valid
        else:
            raise InvalidAddressError(f"Invalid address type: {address_type}. {Address._hint()}")

    @abstractmethod
    def __repr__(self) -> str: ...

    @staticmethod
    def _hint() -> str:
        """Provide usage hints for address formatting.

        Returns:
            str: Formatted help text explaining the address format options.
        """
        return textwrap.dedent("""
            Different types of address can be used: "GPIO" (using board or bcm
            numbers), "I2C" and "SPI" (currently not implemented).

            Here are some examples for the different address types:
            
            GPIO:
                Board numbers: "BOARD_37"
                        where "37" is the pin number using the board notation
                BCM/GPIO numbers: "BCM_27"  == "GPIO_27"
                        where "32" is the pin number using the gpio notation
            
            I2C:
                Without a multiplexer: "I2C_0x10"
                        where "0x10" is the address of the hardware in hexadecimal
                With a multiplexer: "I2C_0x70#1@0x10"
                        where "0x70" is the address of the multiplexer in hexadecimal,
                        "1" the channel used and "0x10" the address of the hardware
                        in hexadecimal
                Alternatively, you can use the place holder "I2C_default" to use the 
                default I2C address of the hardware.
            
            1-Wire:
                "ONEWIRE_d1b4570a6461" where "d1b4570a6461" is the address of the 
                 hardware in hexadecimal.
                Alternatively, you can use the place holder "ONEWIRE_default" to 
                use the default 1-Wire address of the group of hardware.
            
            SPI:
                Not implemented yet
        """)

    @property
    def is_multiplexed(self) -> bool:
        """Check if this address uses a multiplexer.

        Returns:
            bool: True if the address uses a multiplexer, False otherwise.
        """
        return (
            self.multiplexer_address is not None
            and self.multiplexer_channel is not None
        )


@dataclass(frozen=True)
class GPIOAddress(Address):
    main: int
    multiplexer_address: None
    multiplexer_channel: None

    def __repr__(self) -> str:
        return f"GPIO_{self.main}"


@dataclass(frozen=True)
class I2CAddress(Address):
    main: int
    multiplexer_address: int | None
    multiplexer_channel: int | None

    def __repr__(self) -> str:
        if self.is_multiplexed:
            # For type narrowing, it is tested in `is_multiplexed`
            assert self.multiplexer_address is not None
            return (
                f"I2C_{hex(self.multiplexer_address)}#"
                f"{self.multiplexer_channel}@{hex(self.main)}"
            )
        return f"I2C_{hex(self.main)}"


@dataclass(frozen=True)
class SPIAddress(Address):
    main: int
    multiplexer_address: int | None
    multiplexer_channel: int | None

    def __repr__(self) -> str:
        return f"SPI_{hex(self.main)}"


@dataclass(frozen=True)
class OneWireAddress(Address):
    main: str | None
    multiplexer_address: None
    multiplexer_channel: None

    def __repr__(self) -> str:
        return f"ONEWIRE_{self.main if self.main is not None else 'default'}"


@dataclass(frozen=True)
class PiCameraAddress(Address):
    main: None
    multiplexer_address: None
    multiplexer_channel: None

    def __repr__(self) -> str:
        return "PICAMERA"


@dataclass(frozen=True)
class WebSocketAddress(Address):
    main: str | None
    multiplexer_address: None
    multiplexer_channel: None

    def __repr__(self) -> str:
        return f"WEBSOCKET_{self.main}" if self.main else "WEBSOCKET"


# ---------------------------------------------------------------------------
#   Base Hardware
# ---------------------------------------------------------------------------
class _MetaHardware(ABCMeta):
    instances: WeakValueDictionary[str, Hardware] = WeakValueDictionary()

    def __call__(cls, *args, **kwargs) -> Hardware:
        uid = kwargs["uid"]
        try:
            return cls.instances[uid]
        except KeyError:
            # Valid ignore: cls.__new__ in metaclass __call__ always returns an
            #  instance of the concrete subclass
            hardware: Hardware = cls.__new__(cls, *args, **kwargs)  # ty: ignore[invalid-assignment]
            hardware.__init__(*args, **kwargs)
            if kwargs.get("ecosystem_uid"):
                cls.instances[uid] = hardware
            return hardware


class Hardware(metaclass=_MetaHardware):
    """
    Base class for all hardware config creation and when creating hardware
    object from config file.
    A minimal hardware should have an uid (cf under), a name, an address,
    a model name, a type and a level.
    When creating a new hardware, use the
    specificConfig("your_environment").create_new_hardware() method. This will
    automatically generate a unique uid, properly format info and save it in
    ecosystems.cfg
    """
    _requirements_error: ClassVar[Exception | None | EllipsisType] = ...
    capabilities: ClassVar[frozenset[Capability]]

    @classmethod
    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        if inspect.isabstract(cls):
            return  # abstract classes don't need a hardware mixin yet
        # Check address
        address_mixins = {
            base for base in cls.__mro__
            if HardwareAddressMixin in getattr(base, "__bases__", ())
        }
        if len(address_mixins) != 1:
            raise TypeError(
                f"{cls.__name__} must include exactly one HardwareAddressMixin "
                f"subclass in its MRO, found {len(address_mixins)}: "
                f"{[b.__name__ for b in address_mixins]}"
            )
        # Check interface
        interfaces = {
            base.__dict__["interface"]
            for base in cls.__mro__
            if "interface" in base.__dict__
        }
        if len(interfaces) != 1:
            raise TypeError(
                f"{cls.__name__} must include exactly one `interface` in its MRO, "
                f"found {len(address_mixins)}: {interfaces}"
            )
        cls.interface = interfaces.pop()
        # Check types
        type_mixins = {
            base for base in cls.__mro__
            if HardwareTypeMixin in getattr(base, "__bases__", ())
        }
        if len(type_mixins) < 1:
            raise TypeError(
                f"{cls.__name__} must include at least one HardwareTypeMixin "
                f"subclass in its MRO, found none."
            )
        # Check capabilities
        capabilities = frozenset(
            base.__dict__["capability"]
            for base in cls.__mro__
            if "capability" in base.__dict__
        )
        if len(capabilities) < 1:
            raise TypeError(
                f"{cls.__name__} must include at least one `capability` in its "
                f"MRO, found none."
            )
        cls.capabilities = capabilities

    def __init__(
            self,
            ecosystem_uid: str,
            uid: str,
            name: str,
            address: str,
            level: gv.HardwareLevel,
            type: gv.HardwareType,
            model: str,
            *,
            groups: set[str] | list[str] | None = None,
            measures: list[gv.Measure] | None = None,
            plants: list[str] | None = None,
            active: bool = True,
            multiplexer_model: str | None = None,
    ) -> None:
        self._logger: Logger = getLogger(f"gaia.hardware.{uid}")
        self._ecosystem_uid: str = ecosystem_uid
        self._uid: str = uid
        self._name: str = name
        self._active: bool = active
        self._level: gv.HardwareLevel = level
        self._type: gv.HardwareType = type
        self._groups: set[str] = set(groups) if groups else set()
        self._model: str = model
        self._address = self.validate_address(address)
        if multiplexer_model is None and self._address.is_multiplexed:
            raise ValueError("Multiplexed address should be used with a multiplexer.")
        if multiplexer_model is not None and not self._address.is_multiplexed:
            raise ValueError("Multiplexer can only be used with a multiplexed address.")
        if multiplexer_model:
            # For type narrowing, if `multiplexer_model` is set, so is `address.multiplexer_address`
            assert self._address.multiplexer_address is not None
            multiplexer_cls = Multiplexer.get_model_subclass(multiplexer_model)
            self._multiplexer = multiplexer_cls(
                i2c_address=self._address.multiplexer_address)
        else:
            self._multiplexer = None
        measures = measures or []
        self._measures: dict[Measure, Unit | None] = self._format_measures(measures)
        self._plants = plants or []

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<{self.__class__.__name__}({self._uid}, name={self._name}, "
            f"model={self._model})>"
        )

    @classmethod
    def from_config(
            cls,
            hardware_config: gv.HardwareConfig,
            ecosystem_uid: str,
    ) -> Self:
        # Should only be used directly for validation
        return cls(
            ecosystem_uid=ecosystem_uid,
            uid=hardware_config.uid,
            name=hardware_config.name,
            active=hardware_config.active,
            address=hardware_config.address,
            level=hardware_config.level,
            type=hardware_config.type,
            groups=hardware_config.groups,
            model=hardware_config.model,
            measures=hardware_config.measures,
            plants=hardware_config.plants,
            multiplexer_model=hardware_config.multiplexer_model,
        )

    @classmethod
    @abstractmethod
    def validate_address(cls, address_str: str) -> Address: ...

    @classmethod
    async def _on_check_requirements(cls) -> None | Exception:
        """Override in subclasses for requirement checks logic."""
        pass

    @classmethod
    async def check_requirements(cls) -> None:
        if cls._requirements_error is Ellipsis:
            # The check hasn't been performed yet
            maybe_error = await cls._on_check_requirements()
            if isinstance(maybe_error, Exception):
                # Log the failed requirement
                hardware_logger.error(
                    f"Requirements not met for hardware {cls.__name__}. "
                    f"{format_error(maybe_error)}.")
            cls._requirements_error = maybe_error

        if cls._requirements_error is not None:
            # There was an error before, raise it
            raise cls._requirements_error

    async def _on_initialize(self) -> None:
        """Override in subclasses for initialization logic."""
        pass

    @classmethod
    async def initialize(
            cls,
            hardware_cfg: gv.HardwareConfig,
            ecosystem_uid: str,
    ) -> Self:
        if hardware_cfg.uid in _MetaHardware.instances:
            raise RuntimeError(f"Hardware {hardware_cfg.uid} already exists.")
        # Get the subclass needed based on the model used
        hardware_cls = cls.get_model_subclass(hardware_cfg.model)
        # Make sure the requirements are met
        await hardware_cls.check_requirements()
        if hardware_cfg.multiplexer_model is not None:
            multiplexer_cls = Multiplexer.get_model_subclass(hardware_cfg.multiplexer_model)
            await multiplexer_cls.check_requirements()
        # Create hardware
        hardware = hardware_cls.from_config(hardware_cfg, ecosystem_uid)
        # Perform subclass-specific initialization routine
        await hardware._on_initialize()
        # If the hardware is an actuator, put it in a safe state
        if isinstance(hardware, ActuatorMixin):
            await hardware.fail_safe()
        # Valid ignore: hardware_cls is a subclass of cls, so `_unsafe_from_config`
        #  returns a compatible Self
        return hardware  # ty: ignore[invalid-explicit-return]

    async def _on_terminate(self) -> None:
        """Override in subclasses for termination logic."""
        pass

    async def terminate(self) -> None:
        # If the hardware is an actuator, put it back in a safe state
        if isinstance(self, ActuatorMixin):
            await self.fail_safe()
        # Perform subclass-specific termination routine
        await self._on_terminate()

    def _format_measures(
            self,
            measures: list[gv.Measure],
    ) -> dict[Measure, Unit | None]:
        rv: dict[Measure, Unit | None] = {}
        for m in measures:
            measure = safe_enum_from_name(Measure, m.name.lower())
            try:
                # Valid ty ignore: whe `m.unit` is `None`, it falls through to the exception path
                unit = safe_enum_from_value(Unit, m.unit)  # ty: ignore[invalid-argument-type]
            except ValueError:
                unit = None
            rv[measure] = unit
        return rv

    @classmethod
    def get_mounted(cls) -> WeakValueDictionary[str, Self]:
        # Valid ignore: instances stores all Hardware subclasses; Self narrowing is caller's responsibility
        return _MetaHardware.instances  # ty: ignore[invalid-explicit-return]

    @classmethod
    def get_mounted_by_uid(cls, uid: str) -> Self | None:
        # Valid ignore: instances stores all Hardware subclasses; Self narrowing is caller's responsibility
        return _MetaHardware.instances.get(uid)  # ty: ignore[invalid-explicit-return]

    @classmethod
    def detach_instance(cls, uid: str) -> None:
        _MetaHardware.instances.pop(uid)

    @property
    def ecosystem_uid(self) -> str | None:
        return self._ecosystem_uid

    @property
    def uid(self) -> str:
        return self._uid

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, new_name: str) -> None:
        self._name = new_name

    @property
    def active(self) -> bool:
        return self._active

    @active.setter
    def active(self, new_active: bool) -> None:
        self._active = new_active

    @property
    def address(self) -> Address:
        return self._address

    @property
    def address_repr(self) -> str:
        return str(self._address)

    @property
    def model(self) -> str:
        return self._model

    @property
    def level(self) -> gv.HardwareLevel:
        return self._level

    @property
    def type(self) -> gv.HardwareType:
        return self._type

    @property
    def groups(self) -> set[str]:
        if "__type__" in self._groups:
            return self._groups - {"__type__"} | {self._type.name}
        return self._groups

    @property
    def measures(self) -> dict[Measure, Unit | None]:
        return self._measures

    @property
    def plants(self) -> list[str]:
        return self._plants

    @property
    def multiplexer(self) -> Multiplexer | None:
        return self._multiplexer

    @property
    def multiplexer_model(self) -> str | None:
        if self._multiplexer:
            return self._multiplexer.__class__.__name__
        return None

    @classmethod
    def get_model_subclass(cls, model: str) -> Type[Hardware]:
        from gaia.hardware import hardware_models

        try:
            return hardware_models[model]
        except KeyError:
            raise HardwareNotFound(f"{model} is not implemented.")

    def dict_repr(self, shorten: bool = False) -> gv.HardwareConfigDict:
        # Valid ignores: implicit conversion done by pydantic
        return gv.HardwareConfig(
            uid=self._uid,
            name=self._name,
            active=self._active,
            address=self.address_repr,
            type=self._type,
            level=self._level,
            groups=self._groups,
            model=self._model,
            measures=self._measures,
            plants=self._plants,
            multiplexer_model=self.multiplexer_model,
        ).model_dump(exclude_defaults=shorten)


class HardwareTypeHint(ABC):
    """Type-hint only class"""
    if t.TYPE_CHECKING:
        # Attributes
        ecosystem_uid: str
        uid: str
        name: str
        active: bool
        @property
        def address(self) -> Address: ...

        address_repr: str
        model: str
        level: gv.HardwareLevel
        type: gv.HardwareType
        groups: set[str]
        measures: dict[Measure, Unit | None]
        @property
        def plants(self) -> list[str]: ...

        multiplexer: Multiplexer | None
        multiplexer_model: str | None

        _logger: Logger

        # Callables
        def _format_measures(
                self,
                measures: list[gv.Measure],
        ) -> dict[Measure, Unit | None]: ...

        @classmethod
        async def _on_check_requirements(cls) -> None | Exception: ...

        async def _on_initialize(self) -> None: ...

        async def _on_terminate(self) -> None: ...

# ---------------------------------------------------------------------------
#   Mixins for each address type
# ---------------------------------------------------------------------------
class HardwareAddressMixin(HardwareTypeHint):
    """Marker base for hardware address-protocol mixins."""

    interface: ClassVar[Interface]


class gpioAddressMixin(HardwareAddressMixin):
    """Protocol mixin for GPIO-addressed hardware. Expects `self.address: GPIOAddress`."""

    interface = "GPIO"

    IN = 0
    OUT = 1

    if t.TYPE_CHECKING:
        @property
        def address(self) -> GPIOAddress: ...

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._pin: Pin | None = None

    @classmethod
    def validate_address(cls, address_str: str) -> GPIOAddress:
        address = Address.from_str(address_str)
        if not isinstance(address, GPIOAddress):  # pragma: no cover
            raise ValueError(
                "GPIO hardware address must be of type: 'GPIO_pinNumber', "
                "'BCM_pinNumber' or 'BOARD_pinNumber'"
            )
        return address

    @classmethod
    async def _on_check_requirements(cls) -> None | Exception:
        maybe_error = await super()._on_check_requirements()
        if maybe_error is not None:
            return maybe_error
        try:
            cls._get_pin_library()
        except Exception as e:
            return e
        return None

    @classmethod
    def _get_pin_library(cls):
        if is_raspi():  # pragma: no cover
            try:
                from adafruit_blinka.microcontroller.bcm283x.pin import Pin
            except ImportError:
                raise RuntimeError(
                    f"Adafruit blinka package is required. "
                    f"{uv_pkg_msg('adafruit-blinka')}"
                )
        else:
            from gaia.hardware._compatibility import Pin
        return Pin

    def _get_pin(self) -> Pin:
        Pin = self._get_pin_library()
        address = self.address.main
        # GPIO hardware should have int addresses
        assert isinstance(address, int)
        return Pin(address)

    @property
    def pin(self) -> Pin:
        if self._pin is None:
            self._pin = self._get_pin()
        return self._pin


class i2cAddressMixin(HardwareAddressMixin):
    """Protocol mixin for I2C-addressed hardware. Expects `self.address: I2CAddress`."""

    interface = "I2C"

    default_address: ClassVar[int | None] = None

    if t.TYPE_CHECKING:
        @property
        def address(self) -> I2CAddress: ...

    @classmethod
    def validate_address(cls, address_str: str) -> I2CAddress:
        address = Address.from_str(address_str)
        if not isinstance(address, I2CAddress):  # pragma: no cover
            raise ValueError(
                "I2C hardware address must be of type: 'I2C_default' or 'I2C_0' "
                "to use default sensor I2C address, or of type 'I2C_hexAddress' "
                "to use a specific address"
            )
        # Use the hardware ´default_address´ if the address provided in the config is 0x0 (== "default")
        if address.main != 0x0:
            return address
        if cls.default_address is None:
            raise ValueError("Cannot use a default address with this hardware.")
        return I2CAddress(
            cls.default_address, address.multiplexer_address, address.multiplexer_channel)

    def _get_i2c(self) -> busio.I2C:
        if self.multiplexer is not None:
            multiplexer_channel = self.address.multiplexer_channel
            # For type narrowing, it is set at the same time as `multiplexer`
            assert multiplexer_channel is not None
            return self.multiplexer.get_channel(multiplexer_channel)
        else:
            return get_i2c()


class OneWireAddressMixin(HardwareAddressMixin):
    """Protocol mixin for 1-Wire-addressed hardware. Expects `self.address: OneWireAddress`."""

    interface = "OneWire"

    if t.TYPE_CHECKING:
        @property
        def address(self) -> OneWireAddress: ...

    @classmethod
    def validate_address(cls, address_str: str) -> OneWireAddress:
        address = Address.from_str(address_str)
        if not isinstance(address, OneWireAddress):  # pragma: no cover
            raise ValueError(
                "OneWire hardware address must be of type: 'ONEWIRE_hexAddress' "
                "to use a specific address or 'ONEWIRE_default' to use the default "
                "address"
            )
        return address

    async def _on_initialize(self) -> None:
        await super()._on_initialize()

        def check_1w_enabled() -> None:
            import subprocess
            lsmod = subprocess.Popen("lsmod", stdout=subprocess.PIPE)
            grep = subprocess.Popen(("grep", "-i", "w1_"), stdin=lsmod.stdout)
            return_code = grep.wait()
            if return_code != 0:
                raise RuntimeError(
                    "1-wire is not enabled. Run `sudo raspi-config` and enable 1-wire."
                )

        if is_raspi():
            await run_sync(check_1w_enabled)

    @property
    def device_address(self) -> str | None:
        assert not isinstance(self.address.main, int)
        return self.address.main


class PiCameraAddressMixin(HardwareAddressMixin):
    """Protocol mixin for PiCamera hardware."""

    interface = "PiCamera"

    if t.TYPE_CHECKING:
        @property
        def address(self) -> PiCameraAddress: ...

    @classmethod
    def validate_address(cls, address_str: str) -> PiCameraAddress:
        address = Address.from_str(address_str)
        if not isinstance(address, PiCameraAddress):  # pragma: no cover
            raise ValueError("PiCamera address must be 'PICAMERA'")
        return address


# Sentinel for requests whose connection closed before the device responded
_CONNECTION_CLOSED = sentinel("CONNECTION_CLOSED")


class WebSocketAddressMixin(HardwareAddressMixin):
    """Protocol mixin for WebSocket-addressed hardware. Expects Hardware attributes."""

    interface = "WebSocket"
    
    _websocket_manager: WebSocketHardwareManager | None = None

    if t.TYPE_CHECKING:
        @property
        def address(self) -> WebSocketAddress: ...

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if WebSocketAddressMixin._websocket_manager is None:
            manager = WebSocketHardwareManager()
            WebSocketAddressMixin._websocket_manager = manager
        self._websocket_manager = WebSocketAddressMixin._websocket_manager
        # Pending requests with the connection they were sent on
        self._requests: dict[UUID, tuple[ServerConnection, Future]] = {}
        self._task: Task | None = None

    @classmethod
    def validate_address(cls, address_str: str) -> WebSocketAddress:
        address = Address.from_str(address_str)
        if not isinstance(address, WebSocketAddress):  # pragma: no cover
            raise ValueError(
                "WebSocket hardware address must be of type: 'WEBSOCKET' or "
                "'WEBSOCKET_<remote_ip_addr>'"
            )
        return address

    @classmethod
    async def _on_check_requirements(cls) -> None | Exception:
        maybe_error = await super()._on_check_requirements()
        if maybe_error is not None:
            return maybe_error

        if cls._websocket_manager is not None and cls._websocket_manager.is_running:
            # The manager is already running correctly, no need to further check
            return None

        if not GaiaConfigHelper.config_is_set():
            warnings.warn(
                "Using `WebSocketHardware.check_requirements()` will materialize "
                "Gaia's whole app configuration."
            )
        port = GaiaConfigHelper.get_config().HARDWARE_WEBSOCKET_PORT
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=1)

        except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
            # Could not connect, the port is free
            pass
        else:
            writer.close()
            await writer.wait_closed()
            return RuntimeError("WebSocketHardware's port is not free")
        return None

    async def _on_initialize(self) -> None:
        await super()._on_initialize()
        await self.register()

    async def _on_terminate(self) -> None:
        await super()._on_terminate()
        await self.unregister()

    @property
    def connected(self) -> bool:
        return self.websocket_manager.get_connection(self.uid) is not None

    @property
    def websocket_manager(self) -> WebSocketHardwareManager:
        if self._websocket_manager is None:
            raise RuntimeError("WebsocketManager not initialized")
        return self._websocket_manager

    async def _connection_loop(self) -> None:
        # Runs until `unregister()` cancels it
        while True:
            # Wait for the device to (re)connect
            connection = await self.websocket_manager.wait_for_connection(self.uid)
            try:
                await self._listening_loop(connection)
            except ConnectionClosed:
                # The connection closed, wait for the device to reconnect
                pass
            finally:
                # No response can come from this connection anymore
                self._fail_pending_requests(connection)

    def _fail_pending_requests(self, connection: ServerConnection) -> None:
        for request_connection, future in self._requests.values():
            if request_connection is connection and not future.done():
                future.set_result(_CONNECTION_CLOSED)

    async def _listening_loop(self, connection: ServerConnection) -> None:
        async for msg in connection:
            try:
                parsed_msg = WebSocketMessage.model_validate_json(msg)
                # `WebSocketAddressMixin` work on the master-slave model and should
                #  never receive an unsolicited message (with no request UUID)
                #  once the device has registered
                if parsed_msg.uuid is None:
                    self._logger.error(
                        f"Received a message without uuid: {parsed_msg.data}")
                    continue
                uuid: UUID = parsed_msg.uuid
                data: Any = parsed_msg.data
                if uuid not in self._requests:
                    self._logger.error(
                        f"Received a message with an unknown uuid {uuid}: {data}")
                    continue
                _, future = self._requests[uuid]
                if future.done():
                    # Duplicate response, or the request timed out or was canceled
                    self._logger.error(
                        f"Received an unexpected response to request {uuid}: {data}")
                    continue
                future.set_result(data)
            except ValidationError:
                self._logger.error(
                    f"Encountered an error while parsing the message {msg}")
                continue

    async def _send_msg_and_forget(self, msg: Any) -> None:
        connection = self.websocket_manager.get_connection(self.uid)
        if connection is None:
            raise ConnectionError(f"Hardware '{self.uid}' is not registered.")
        payload = WebSocketMessage(uuid=None, data=msg).model_dump_json()
        await connection.send(payload)

    async def _send_msg_and_wait(self, msg: Any, timeout: int | float = 60) -> Any:
        connection = self.websocket_manager.get_connection(self.uid)
        if connection is None:
            raise ConnectionError(f"Hardware '{self.uid}' is not registered.")
        uuid: UUID = uuid4()
        payload = WebSocketMessage(uuid=uuid, data=msg).model_dump_json()
        future: Future = Future()
        self._requests[uuid] = (connection, future)
        try:
            await connection.send(payload)
            response = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            self._logger.error(f"Timeout while waiting for response from device '{self.uid}'")
            raise
        finally:
            self._requests.pop(uuid, None)
        if response is _CONNECTION_CLOSED:
            raise ConnectionError(
                f"The connection with '{self.uid}' closed before it responded.")
        return response

    async def _execute_action(self, action: dict, error_msg: str) -> Any:
        try:
            response = await self._send_msg_and_wait(action)
        except (ConnectionError, ConnectionClosed, TimeoutError) as e:
            self._logger.error(f"{error_msg}. Could not connect: {e}")
            raise DeviceError(f"Could not connect: {e}") from e
        if not isinstance(response, dict):
            self._logger.error(f"{error_msg}. Received an invalid response: {response}")
            raise DeviceError("Invalid response")
        if response.get("status") != "success":
            msg = response.get("message", "")
            self._logger.error(f"{error_msg}. {msg}" if msg else error_msg)
            raise DeviceError(msg)
        if "data" not in response:
            self._logger.error(f"{error_msg}. Received a response without data: {response}")
            raise DeviceError("Response without data")
        return response["data"]

    async def register(self) -> None:
        if not self.websocket_manager.is_running:
            await self.websocket_manager.start()
        assert not isinstance(self.address.main, int)
        await self.websocket_manager.register_hardware(self.uid, self.address.main)
        if self._task is None:  # Don't orphan the loop if registered twice
            self._task = asyncio.create_task(self._connection_loop())
            await sleep(0)  # Allow the task to start

    async def unregister(self) -> None:
        try:
            await self._send_msg_and_forget("disconnecting")
        except (ConnectionError, ConnectionClosed):
            # The device is not connected
            pass
        await self.websocket_manager.unregister_hardware(self.uid)
        if self._task is not None:
            self._task.cancel()
            await sleep(0)  # Allow the task to be canceled
            self._task = None
        # If not more hardware are registered, there is no need to keep the manager
        #  running
        if (
                self.websocket_manager.is_running
                and self.websocket_manager.registered_hardware == 0
        ):
            await self.websocket_manager.stop()
            WebSocketAddressMixin._websocket_manager = None


# ---------------------------------------------------------------------------
#   Mixin for each hardware type
# ---------------------------------------------------------------------------
class HardwareTypeMixin(HardwareTypeHint):
    """Marker base for hardware type mixins (Actuator, Sensor, Camera)."""

    capability: ClassVar[Capability]


class ActuatorMixin(HardwareTypeMixin):
    """Base mixin for actuator-type hardware."""

    capability = "actuator"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if self.type not in gv.HardwareType.actuator:
            raise ValueError("Type should be in `HardwareType.actuator`")

    async def fail_safe(self) -> bool:
        """Put the actuator in a safe state. Return whether it succeeded."""
        return True


class SwitchMixin(ActuatorMixin):
    """Mixin for switch actuators."""

    capability = "switch"

    async def fail_safe(self) -> bool:
        others_ok = await super().fail_safe()
        success = await self.turn_off()
        if not success:
            self._logger.warning("Failed to turn off")
        return success and others_ok

    @abstractmethod
    async def turn_on(self) -> bool: ...

    @abstractmethod
    async def turn_off(self) -> bool: ...

    @abstractmethod
    async def get_status(self) -> bool: ...


class DimmerMixin(ActuatorMixin):
    """Mixin for dimmer actuators."""

    capability = "dimmer"

    async def fail_safe(self) -> bool:
        others_ok = await super().fail_safe()
        success = await self.set_pwm_level(0)
        if not success:
            self._logger.warning("Failed to set PWM level to 0")
        return success and others_ok

    @abstractmethod
    async def set_pwm_level(self, level: float | int) -> bool: ...

    @abstractmethod
    async def get_pwm_level(self) -> int | float: ...


class DimmableSwitchMixin(DimmerMixin, SwitchMixin):
    """Mixin for switch and dimmer actuators."""


class SensorMixin(HardwareTypeMixin):
    """Mixin for sensor-type hardware."""

    capability = "sensor"

    measures_available: ClassVar[dict[Measure, Unit | None] | EllipsisType | None] = None

    def __init__(self, *args, **kwargs) -> None:
        if self.measures_available is None:
            raise NotImplementedError(
                "'cls.measures_available' should either be a dict with "
                "´measure: unit´ as entries, or ´...´ as value."
            )
        kwargs["type"] = gv.HardwareType.sensor
        super().__init__(*args, **kwargs)
        self._device: Any | None = None

    @property
    def device(self) -> Any:
        if self._device is None:
            self._device = self._get_device()
        return self._device

    def _get_device(self) -> Any:
        raise NotImplementedError(
            "This method must be implemented in a subclass"
        )  # pragma: no cover

    def _format_measures(
            self,
            measures: list[gv.Measure],
    ) -> dict[Measure, Unit | None]:
        formatted_measures: dict[Measure, Unit | None] = \
            super()._format_measures(measures)

        # If no measure is specified ...
        if not formatted_measures:
            # ... make sure we have some default measures available ...
            if self.measures_available is Ellipsis:
                raise ValueError(
                    f"Measures must be specified for sensor model '{self.model}'."
                )
            # ... and return them
            assert isinstance(self.measures_available, dict)
            return self.measures_available

        # If we don't have any default measures available don't perform any check
        if self.measures_available is Ellipsis:
            return formatted_measures

        # Otherwise, validate the measures
        assert isinstance(self.measures_available, dict)
        err = ""
        for measure in formatted_measures:
            if measure not in self.measures_available:
                err += (
                    f"Measure '{measure.name}' is not valid for sensor "
                    f"model '{self.model}'.\n"
                )
        if err:
            raise ValueError(err)
        # Assign the unit from the default measures available
        return {
            measure: self.measures_available[measure]
            for measure in formatted_measures
        }

    @abstractmethod
    async def get_data(self) -> list[SensorRead]: ...


class LightSensorMixin(SensorMixin):
    """Mixin for light sensor."""
    @abstractmethod
    async def get_lux(self) -> float | None: ...
    """A fast path that don't get other measures for the light routine"""


class CameraMixin(HardwareTypeMixin):
    """Mixin for camera-type hardware."""

    capability = "camera"

    def __init__(self, *args, **kwargs) -> None:
        check_dependencies("camera")
        super().__init__(*args, **kwargs)
        self._device: Any | None = None
        self._camera_dir: Path | None = None

    @classmethod
    async def _on_check_requirements(cls) -> None | Exception:
        maybe_error = await super()._on_check_requirements()
        if maybe_error is not None:
            return maybe_error
        try:
            check_dependencies("camera")
        except Exception as e:
            return e
        return None

    @property
    def device(self) -> Any:
        if self._device is None:
            self._device = self._get_device()
        return self._device

    def _get_device(self) -> Any:
        raise NotImplementedError(
            "This method must be implemented in a subclass"
        )  # pragma: no cover

    @abstractmethod
    async def get_image(self, size: tuple | None = None) -> SerializableImage: ...

    #async def get_video(self) -> io.BytesIO:
    #    raise NotImplementedError(
    #        "This method must be implemented in a subclass"
    #    )

    @property
    def camera_dir(self) -> Path:
        if self._camera_dir is None:
            if not GaiaConfigHelper.config_is_set():
                warnings.warn(
                    "Accessing `CameraMixin.camera_dir` without a config set will "
                    "materialize Gaia's whole app configuration.")

            app_config = GaiaConfigHelper().get_config()
            base_dir = app_config.get_path("DIR")
            self._camera_dir = base_dir / f"camera/{self.ecosystem_uid}"
            if not self._camera_dir.exists():
                self._camera_dir.mkdir(parents=True)
        return self._camera_dir

    async def load_image(self, image_path: Path) -> SerializableImage:
        from gaia.dependencies import SerializableImage

        image = await run_sync(SerializableImage.read, str(image_path))
        return image

    async def save_image(
            self,
            image: SerializableImage,
            image_path: Path | None = None,
    ) -> Path:
        if image_path is None:
            timestamp: datetime | None = image.metadata.get("timestamp", None)
            if timestamp is None:
                timestamp = datetime.now(tz=timezone.utc)
            file_name = f"{self.uid}-{timestamp.isoformat(timespec='seconds')}"
            image_path = self.camera_dir / file_name
        await run_sync(image.write, image_path)
        return image_path


# ---------------------------------------------------------------------------
#   Other simple mixins
# ---------------------------------------------------------------------------
class PlantLevelMixin:
    if t.TYPE_CHECKING:
        @property
        def plants(self) -> list[str]: ...

    def __init__(self, *args, **kwargs) -> None:
        kwargs["level"] = gv.HardwareLevel.plants
        super().__init__(*args, **kwargs)
        if not self.plants:  # pragma: no cover
            raise ValueError(
                "Plants-level hardware should be provided a plant name "
                "as kwarg with the key name 'plants'."
            )


# ---------------------------------------------------------------------------
#   "Half-concrete" classes
# ---------------------------------------------------------------------------
class Actuator(ActuatorMixin, Hardware):
    """Base `half-concrete` class for actuator."""


class Sensor(SensorMixin, Hardware):
    """Base `half-concrete` class for sensor."""


class Camera(CameraMixin, Hardware):
    """Base `half-concrete` class for camera."""
