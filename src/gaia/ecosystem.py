from __future__ import annotations

from copy import deepcopy
import logging
import sys
import typing
from typing import Literal, Mapping, overload, Self

import gaia_validators as gv
from gaia_validators import EMPTY

from gaia.actuator_handler import ActuatorHandler, ActuatorHub
from gaia.config import EcosystemConfig
from gaia.exceptions import HardwareNotFound, SubroutineNotFound
from gaia.hardware.abc import (
    Actuator, ActuatorMixin, Camera, Capability, Hardware, Sensor)
from gaia.subroutines import (
    Climate, Health, Light, Pictures, Sensors, subroutine_dict,
    subroutine_names, SubroutineNames, SubroutineTemplate, Weather)
from gaia.utils import format_error
from gaia.virtual import VirtualEcosystem

if sys.version_info < (3, 12):
    from typing_extensions import Unpack
else:
    from typing import Unpack


if typing.TYPE_CHECKING:  # pragma: no cover
    from gaia_validators.image import SerializableImage

    from gaia.engine import Engine
    from gaia.events import Events


class _EcosystemPayloads:
    def __init__(self, ecosystem: Ecosystem) -> None:
        self.ecosystem = ecosystem
        self.config = ecosystem.config

    @property
    def base_info(self) -> gv.BaseInfoConfig:
        return gv.BaseInfoConfig(
            uid=self.config.uid,
            name=self.config.name,
            status=self.ecosystem.started,
            engine_uid=self.ecosystem.engine.uid,
        )

    @property
    def management(self) -> gv.ManagementConfig:
        return gv.ManagementConfig(**self.config.managements)

    @property
    def chaos_parameters(self) -> gv.ChaosParameters:
        return self.config.chaos_parameters

    @property
    def nycthemeral_info(self) -> gv.NycthemeralCycleInfo:
        return gv.NycthemeralCycleInfo(
            **self.config.nycthemeral_cycle,
            **self.config.lighting_hours.model_dump(),
        )

    @property
    def climate(self) -> list[gv.ClimateConfig]:
        return [
            self.config.get_climate_config(parameter)
            for parameter in self.config.climate
        ]

    @property
    def weather(self) -> list[gv.WeatherConfig]:
        return [
            self.config.get_weather_config(parameter)
            for parameter in self.config.weather
        ]

    @property
    def hardware(self) -> list[gv.HardwareConfig]:
        return [
            self.config.get_hardware_config(uid)
            for uid in self.config.hardware_dict
        ]

    @property
    def plants(self) -> list[gv.PlantConfig]:
        return [
            self.config.get_plant_config(uid)
            for uid in self.config.plants_dict
        ]

    @property
    def actuators_record(self) -> list[gv.ActuatorStateRecord]:
        return self.ecosystem.actuator_hub.as_records()

    actuators_data = actuators_record

    @property
    def sensors_data(self) -> gv.SensorsData | EMPTY:
        return self.ecosystem.sensors_data


class Ecosystem:
    """An Ecosystem class that manages subroutines

    The Ecosystem will take care of creating, starting and stopping the required
    subroutines that will themselves act on the physical ecosystem parameters

    :param ecosystem_id: The name or the uid of an ecosystem, as written in
                          'ecosystems.cfg'
    """
    def __init__(
            self,
            ecosystem_id: str,
            engine: Engine | None = None,
    ) -> None:
        if engine is None:
            from gaia import Engine

            engine = Engine()
        self._engine: Engine = engine
        self._config: EcosystemConfig = \
            self.engine.config.get_ecosystem_config(ecosystem_id)
        self._uid: str = self.config.uid
        self._name: str = self.config.name
        self._payloads: _EcosystemPayloads = _EcosystemPayloads(self)
        self.logger: logging.Logger = logging.getLogger(
            f"gaia.engine.{self._name.replace(' ', '_')}")
        self.logger.info("Initializing the ecosystem.")
        self._virtual_self: VirtualEcosystem | None = None
        if self.engine.config.app_config.VIRTUALIZATION:
            virtual_cfg = self.engine.config.app_config.VIRTUALIZATION_PARAMETERS
            virtual_eco_cfg: dict = virtual_cfg.get("ecosystems", {}).get(self.uid, {})
            self._virtual_self = VirtualEcosystem(
                self, self.engine.virtual_world, **virtual_eco_cfg)
        self._hardware: dict[str, Hardware] = {}
        self._failing_hardware: dict[str, gv.AnonymousHardwareConfigDict] = {}
        self._alarms: list = []
        self.actuator_hub: ActuatorHub = ActuatorHub(self)
        self._subroutines: dict[SubroutineNames, SubroutineTemplate] = {
            name: subroutine_dict[name](self)
            for name in subroutine_names
        }
        self._started: bool = False
        self.logger.debug("Ecosystem initialization successful.")

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"{self.__class__.__name__}({self.uid}, name={self.name}, "
            f"status={self.started}, engine={self._engine})"
        )

    # ---------------------------------------------------------------------------
    #   Creation and deletion
    # ---------------------------------------------------------------------------
    async def _async_init(self) -> None:
        pass

    @classmethod
    async def initialize(
            cls,
            ecosystem_id: str,
            engine: Engine | None = None,
    ) -> Self:
        """Create and initialize a new Ecosystem instance.

        This is the preferred way to create an Ecosystem, as it handles
        async hardware initialization. If initialization fails, all
        resources are cleaned up before re-raising the exception.

        :param ecosystem_id: The name or UID of the ecosystem as defined
                             in the configuration.
        :param engine: The Engine instance to attach to. If None, a new
                       Engine will be created.
        :return: A fully initialized Ecosystem instance.
        """
        # Sync initialization of the ecosystem
        ecosystem = cls(ecosystem_id, engine)
        # Finalization of the initialization
        try:
            await ecosystem._async_init()
        except Exception:
            await ecosystem.terminate()
            raise
        return ecosystem

    async def terminate(self) -> None:
        """Release all resources held by the ecosystem.

        This method cleans up subroutines and actuator handlers. It should be
        called when the ecosystem is no longer needed.

        :raises RuntimeError: If the ecosystem is currently running. Call
                              stop() first.
        """
        if self._started:
            raise RuntimeError("Cannot terminate a running ecosystem. Stop it first")
        # Terminate the subroutines first
        self.terminate_subroutines()
        # Detach the virtual ecosystem
        if self.virtualized:
            self._virtual_self = None

    # ---------------------------------------------------------------------------
    #   Properties
    # ---------------------------------------------------------------------------
    @property
    def uid(self) -> str:
        return self._uid

    @property
    def name(self) -> str:
        return self._name

    @property
    def started(self) -> bool:
        return self._started

    @property
    def config(self) -> EcosystemConfig:
        return self._config

    @property
    def engine(self) -> Engine:
        return self._engine

    @property
    def event_handler(self) -> Events:
        return self._engine.event_handler

    @property
    def virtual_self(self) -> VirtualEcosystem:
        if self._virtual_self is None:
            raise AttributeError(
                "'VIRTUALIZATION' needs to be set in GaiaConfig to use virtualization.")
        return self._virtual_self

    @property
    def virtualized(self) -> bool:
        return self._virtual_self is not None

    # ---------------------------------------------------------------------------
    #   Subroutines management
    # ---------------------------------------------------------------------------
    @overload
    def get_subroutine(self, subroutine_name: Literal["sensors"]) -> Sensors: ...
    @overload
    def get_subroutine(self, subroutine_name: Literal["light"]) -> Light: ...
    @overload
    def get_subroutine(self, subroutine_name: Literal["climate"]) -> Climate: ...
    @overload
    def get_subroutine(self, subroutine_name: Literal["weather"]) -> Weather: ...
    @overload
    def get_subroutine(self, subroutine_name: Literal["pictures"]) -> Pictures: ...
    @overload
    def get_subroutine(self, subroutine_name: Literal["health"]) -> Health: ...

    def get_subroutine(self, subroutine_name: SubroutineNames) -> SubroutineTemplate:
        """Retrieve a subroutine by name.

        :param subroutine_name: The name of the subroutine to retrieve.
        :return: The subroutine instance.
        :raises SubroutineNotFound: If no subroutine exists with the given name.
        """
        try:
            return self._subroutines[subroutine_name]
        except KeyError:
            raise SubroutineNotFound(f"Subroutine '{subroutine_name}' is not valid.")

    async def enable_subroutine(self, subroutine_name: SubroutineNames) -> None:
        """Enable a Subroutine

        This will mark the subroutine as managed in the configuration file.

        :param subroutine_name: The name of the Subroutine to enable
        """
        subroutine = self.get_subroutine(subroutine_name)
        subroutine.enable()
        await self.config.save()

    async def disable_subroutine(self, subroutine_name: SubroutineNames) -> None:
        """Disable a Subroutine

        This will mark the subroutine as not managed in the configuration file.

        :param subroutine_name: The name of the Subroutine to disable
        """
        subroutine = self.get_subroutine(subroutine_name)
        subroutine.disable()
        await self.config.save()

    async def start_subroutine(self, subroutine_name: SubroutineNames) -> None:
        """Start a Subroutine

        :param subroutine_name: The name of the Subroutine to start
        """
        self.logger.debug(f"Starting the subroutine '{subroutine_name}'.")
        subroutine = self.get_subroutine(subroutine_name)
        try:
            await subroutine.start()
        except Exception as e:
            # Log without re-raising so the ecosystem can run in a degraded
            # state with its other subroutines if one fails to start
            self.logger.error(
                f"Encountered an error while starting the subroutine "
                f"'{subroutine}'. {format_error(e)}.",
                exc_info=e,
            )

    async def stop_subroutine(self, subroutine_name: SubroutineNames) -> None:
        """Stop a Subroutine

        :param subroutine_name: The name of the subroutine to stop
        """
        self.logger.debug(f"Stopping the subroutine '{subroutine_name}'.")
        subroutine = self.get_subroutine(subroutine_name)
        try:
            await subroutine.stop()
        except Exception as e:
            self.logger.error(
                f"Encountered an error while stopping the subroutine "
                f"'{subroutine}'. {format_error(e)}.",
                exc_info=e,
            )

    async def refresh_subroutine(self, subroutine_name: SubroutineNames) -> None:
        """Refresh a subroutine's state based on current configuration.

        :param subroutine_name: The name of the subroutine to refresh.
        """
        subroutine = self.get_subroutine(subroutine_name)
        try:
            await subroutine.refresh()
        except Exception as e:
            self.logger.error(
                f"Encountered an error while refreshing the subroutine "
                f"'{subroutine}'. {format_error(e)}.",
                exc_info=e,
            )

    def get_subroutine_status(self, subroutine_name: SubroutineNames) -> bool:
        """Check whether a subroutine is currently running.

        :param subroutine_name: The name of the subroutine to check.
        :return: True if the subroutine is started, False otherwise.
        """
        subroutine = self.get_subroutine(subroutine_name)
        return subroutine.started

    async def refresh_subroutines(self) -> None:
        """Start and stop the Subroutines based on the 'ecosystem.cfg' file"""
        self.logger.debug("Refreshing the subroutines.")
        # Make sure the sensors and light subroutines are started first and stopped last
        def order_subroutines(to_keep: set[SubroutineNames]) -> list[SubroutineNames]:
            return [n for n in subroutine_names if n in to_keep]

        subroutines_enabled = self._config.get_subroutines_enabled()
        subroutines_needed = set(subroutine_names).intersection(subroutines_enabled)
        if not subroutines_needed and not self.subroutines_started:
            self.logger.debug("No subroutine needed.")
            return

        # First, stop the subroutines not needed anymore
        to_stop = order_subroutines(self.subroutines_started - subroutines_needed)
        for subroutine_name in reversed(to_stop):
            await self.stop_subroutine(subroutine_name)
        # Then, update the subroutines already running
        for subroutine_name in order_subroutines(self.subroutines_started):
            await self.refresh_subroutine(subroutine_name)
        # Finally, start the new subroutines
        to_start = subroutines_needed - self.subroutines_started
        for subroutine in order_subroutines(to_start):
            await self.start_subroutine(subroutine)

    def terminate_subroutines(self) -> None:
        """Remove all subroutine instances from the ecosystem.

        This does not gracefully stop subroutines — use stop_subroutine() for that.
        Called during ecosystem termination to release subroutine resources.
        """
        for subroutine_name in [*self._subroutines.keys()]:
            del self._subroutines[subroutine_name]

    @property
    def subroutines_started(self) -> set[SubroutineNames]:
        return {
            subroutine_name
            for subroutine_name, subroutine in self._subroutines.items()
            if subroutine.started
        }

    @property
    def manageable_subroutines(self) -> dict[SubroutineNames, bool]:
        """Return a dict with the manageability status of the subroutines."""
        return {
            subroutine_name: subroutine.manageable
            for subroutine_name, subroutine in self._subroutines.items()
        }

    # ---------------------------------------------------------------------------
    #   Hardware management
    # ---------------------------------------------------------------------------
    def _check_hardware_is_up_to_date(self) -> None:
        if not self.started:
            return
        hardware_needed: set[str] = self.get_hardware_needed()
        hardware_existing: set[str] = set(self._hardware.keys())
        if hardware_needed != hardware_existing:
            self.logger.warning(
                "The hardware is not up to date. Run `ecosystem.refresh_hardware()` "
                "to update it.")

    @property
    def hardware(self) -> dict[str, Hardware]:
        """Return the hardware mounted (/active) in the ecosystem."""
        self._check_hardware_is_up_to_date()
        return self._hardware

    def get_hardware_needed(self) -> set[str]:
        hardware_needed: set[str] = set(
            hardware_uid for hardware_uid in self.config.hardware_dict.keys()
            if self.config.hardware_dict[hardware_uid]["active"]
        )
        return hardware_needed - self._failing_hardware.keys()

    def get_actuators(self, actuator_group: str) -> dict[str, Actuator]:
        """Return a dict with the UIDs and the corresponding mounted actuators
        belonging to an actuator group.

        :param actuator_group: The actuator group name.
        :return: Dict of actuator UIDs and the corresponding mounted actuators.
        """
        return {
            uid: hardware
            for uid, hardware in self.hardware.items()
            if (
                    isinstance(hardware, Actuator)
                    and actuator_group in hardware.groups
            )
        }

    @overload
    def get_hardware_with_capability(
        self, capability: Literal["actuator", "dimmer", "switch"]
    ) -> Mapping[str, Actuator]: ...

    @overload
    def get_hardware_with_capability(
        self, capability: Literal["camera"]
    ) -> Mapping[str, Camera]: ...

    @overload
    def get_hardware_with_capability(
        self, capability: Literal["sensor"]
    ) -> Mapping[str, Sensor]: ...

    def get_hardware_with_capability(self, capability: Capability) -> Mapping[str, Hardware]:
        """Return a dict with the UIDs and the corresponding mounted hardware
        having a given capability.

        :param capability: The hardware capability (e.g. "sensor", "camera").
        :return: Dict of hardware UIDs and the corresponding mounted hardware.
        """
        return {
            uid: hardware
            for uid, hardware in self.hardware.items()
            if capability in hardware.capabilities
        }

    async def add_hardware(
            self,
            hardware_uid: str,
    ) -> Hardware:
        """Mount a hardware device to the ecosystem.

        :param hardware_uid: The UID of the hardware to mount, as defined in
                             the configuration.
        :return: The initialized Hardware instance.
        :raises ValueError: If the hardware is already mounted.
        """
        # Use `self._hardware` not to have spurious warnings from
        #  `self._check_hardware_is_up_to_date()`
        if hardware_uid in self._hardware:
            error_msg = f"Hardware {hardware_uid} is already mounted."
            self.logger.error(error_msg)
            raise ValueError(error_msg)
        hardware_config = self.config.get_hardware_config(hardware_uid)
        # Ensure a virtual hardware is returned if virtualization is enabled
        if (
                self.engine.config.app_config.VIRTUALIZATION
                and hardware_config.type & gv.HardwareType.sensor
        ):
            if not hardware_config.model.startswith("virtual"):
                hardware_config.model = f"virtual{hardware_config.model}"
        try:
            hardware: Hardware = await Hardware.initialize(hardware_config, self.uid)
            self.logger.debug(f"Hardware {hardware.name} has been set up.")
            self._hardware[hardware.uid] = hardware
            return hardware
        except Exception as e:
            uid = hardware_config.uid
            self.logger.error(
                f"Encountered an exception while setting up hardware '{uid}'. "
                f"{format_error(e)}."
            )
            raise

    async def _add_hardware_no_raise(
            self,
            hardware_uid: str,
    ) -> None:
        try:
            await self.add_hardware(hardware_uid)
        except Exception as e:
            self.logger.debug(
                f"Couldn't add hardware '{hardware_uid}' to ecosystem.",
                exc_info=e,
            )
            self._failing_hardware[hardware_uid] = \
                deepcopy(self.config.hardware_dict[hardware_uid])

    async def remove_hardware(self, hardware_uid: str) -> None:
        """Dismount a hardware device from the ecosystem.

        :param hardware_uid: The UID of the hardware to dismount.
        :raises HardwareNotFound: If the hardware is not currently mounted.
        """
        # Use `self._hardware` not to have spurious warnings from
        #  `self._check_hardware_is_up_to_date()`
        if hardware_uid not in self._hardware:
            error_msg = f"Hardware '{hardware_uid}' not found."
            self.logger.error(error_msg)
            raise HardwareNotFound(error_msg)

        hardware = self._hardware[hardware_uid]
        await hardware.terminate()
        # If the hardware is an actuator, reset actuator handlers using it
        if isinstance(hardware, ActuatorMixin):
            for actuator_handler in self.actuator_hub.actuator_handlers.values():
                if hardware in actuator_handler.get_linked_actuators():
                    actuator_handler.reset_cached_actuators()
            # The PIDs may have lost their only actuator in a direction
            for pid in self.actuator_hub.pids.values():
                pid.reset_direction()
        del self._hardware[hardware_uid]
        self.logger.debug(f"Hardware {hardware.name} has been dismounted.")

    async def initialize_hardware(self) -> None:
        """Mount all active hardware defined in the configuration.

        This is called when the ecosystem starts to set up the initial
        hardware state.
        """
        # assert not self._hardware  # Hardware are initialized before starting when testing
        for hardware_uid in self.get_hardware_needed():
            await self._add_hardware_no_raise(hardware_uid)

    async def refresh_hardware(self) -> None:
        """Synchronize mounted hardware with the current configuration.

        This method:
        1. Dismounts hardware that is no longer in the configuration
        2. Remounts hardware whose configuration has changed
        3. Mounts newly added hardware
        4. Resets actuator handlers and PIDs to reflect hardware changes, and
           turns the newly mounted actuators to the state of their group
        """
        # Give failing hardware a new chance if their config changed and remove
        # hardware that have been removed from the config
        for hardware_uid, failed_config in [*self._failing_hardware.items()]:
            if self.config.hardware_dict.get(hardware_uid) != failed_config:
                del self._failing_hardware[hardware_uid]
        needed: set[str] = self.get_hardware_needed()
        existing: set[str] = set(self._hardware)
        stale: set[str] = set()
        # Use `self._hardware` not to have spurious warnings from
        #  `self._check_hardware_is_up_to_date()`
        for hardware_uid in self._hardware:
            in_config = self.config.hardware_dict.get(hardware_uid)
            if in_config is None or not in_config["active"]:
                # Hardware was removed from config or isn't activated so won't be
                # in `needed`, go to next
                continue
            # /!\ Do not hold a reference to hardware or its reference count will never reach 0
            current = gv.to_anonymous(self._hardware[hardware_uid].dict_repr(), "uid")
            # When virtualization is enabled, the mounted hardware's model gets
            # a "virtual" prefix (cf. `add_hardware`) that the config doesn't have
            if (
                    current["model"].startswith("virtual")
                    and not in_config["model"].startswith("virtual")
            ):
                current["model"] = current["model"].removeprefix("virtual")
            if current != in_config:
                stale.add(hardware_uid)
        # First remove hardware not needed anymore
        for hardware_uid in existing - needed:
            await self.remove_hardware(hardware_uid)
        # Then update the staled hardware
        for hardware_uid in stale:
            await self.remove_hardware(hardware_uid)
            await self._add_hardware_no_raise(hardware_uid)
        # Finally mount the missing hardware
        for hardware_uid in needed - existing:
            await self._add_hardware_no_raise(hardware_uid)
        # Reset cached actuators and turn the newly mounted ones to the state of
        #  their group (as they start in a fail-safe mode)
        for actuator_handler in self.actuator_hub.actuator_handlers.values():
            actuator_handler.reset_cached_actuators()
            if actuator_handler.status or actuator_handler.level:
                await actuator_handler.resync()
        # Reset the pids as the number of actuators might have changed
        for pid in self.actuator_hub.pids.values():
            pid.reset()
            pid.reset_direction()

    async def terminate_hardware(self) -> None:
        """Terminate and dismount all hardware.

        Called when the ecosystem stops to release hardware resources.
        """
        # Use `self._hardware` not to have spurious warnings from
        #  `self._check_hardware_is_up_to_date()`
        for hardware_uid in [*self._hardware.keys()]:
            hardware = self._hardware[hardware_uid]
            await hardware.terminate()
            del self._hardware[hardware_uid], hardware
        # Actuator handlers continue to exist after a stop, remove their
        # references to the hardware
        for actuator_handler in self.actuator_hub.actuator_handlers.values():
            actuator_handler.reset_cached_actuators()
        # Give failing hardware a chance to start on the next start
        self._failing_hardware.clear()

    def get_actuator_groups_needed(self) -> set[str]:
        rv = set()
        for hardware_uid, hardware in self.hardware.items():
            if (
                    isinstance(hardware, ActuatorMixin)
                    and hardware.active
                    and hardware_uid not in self._failing_hardware
            ):
                rv.update(hardware.groups)
        return rv

    # ---------------------------------------------------------------------------
    #   Lifecycle management
    # ---------------------------------------------------------------------------
    async def start(self) -> None:
        """Start the Ecosystem

        When started, the Ecosystem will automatically start and stop the
        Subroutines based on the 'ecosystem.cfg' file
        """
        if self.started:
            raise RuntimeError(f"Ecosystem {self.name} is already running")
        self.logger.info("Starting the ecosystem.")
        try:
            # Update config
            await self.config.update_chaos_time_window()
            await self.refresh_lighting_hours()
            # Start the virtual ecosystem
            if self.virtualized:
                self.virtual_self.start()
            # Mount all the hardware
            await self.initialize_hardware()
            # Mount the actuator handlers linked to active hardware
            await self.actuator_hub.mount_needed_handlers()
            # Refresh subroutines
            await self.refresh_subroutines()
            # Send ecosystems info
            if self.engine.message_broker_started and self.event_handler.registered:
                await self.event_handler.send_ecosystems_info(self.uid)
        except Exception as e:
            self.logger.error(
                f"Encountered an error while starting the ecosystem. "
                f"{format_error(e)}"
            )
            subroutines_to_stop: list[SubroutineNames] = subroutine_names
            for subroutine in reversed(subroutines_to_stop):
                if self._subroutines[subroutine].started:
                    await self.stop_subroutine(subroutine)
            await self.terminate_hardware()
            if self.virtualized:
                self.virtual_self.stop()
            raise
        else:
            self.logger.debug("Ecosystem successfully started.")
            self._started = True

    async def stop(self) -> None:
        """Stop the Ecosystem"""
        if not self.started:
            raise RuntimeError("Cannot stop an ecosystem that hasn't started")
        self.logger.info("Shutting down the ecosystem.")
        for subroutine in reversed(subroutine_names):
            if self._subroutines[subroutine].started:
                await self.stop_subroutine(subroutine)
        if any(
                self._subroutines[subroutine].started
                for subroutine in subroutine_names
        ):
            self.logger.error("Failed to stop the ecosystem.")
            raise RuntimeError(f"Failed to stop ecosystem {self.name}")
        # Dismount all the hardware
        await self.terminate_hardware()
        # Terminate the actuator hub
        await self.terminate_actuator_hub()
        # Stop the virtual ecosystem
        if self.virtualized:
            self.virtual_self.stop()
        self.logger.debug("Ecosystem successfully stopped.")
        self._started = False

    async def refresh(self) -> None:
        await self.refresh_hardware()
        # Mount the handlers of new groups before the subroutines need them ...
        await self.actuator_hub.mount_needed_handlers()
        await self.refresh_subroutines()
        # ... and unmount the ones of groups gone once the subroutines released them
        await self.actuator_hub.unmount_unneeded_handlers()
        await self.refresh_lighting_hours(send_info=False)

    # ---------------------------------------------------------------------------
    #   Config and specific subroutines interaction
    # ---------------------------------------------------------------------------
    # Actuator
    @property
    def actuators_state(self) -> dict[str, gv.ActuatorStateDict]:
        return self.actuator_hub.as_dict()

    async def turn_actuator(
            self,
            actuator_group: str,
            mode: gv.ActuatorModePayload | str = gv.ActuatorModePayload.automatic,
            level: float = 100.0,
            countdown: float = 0.0,
    ) -> None:
        """Turn the actuator to the specified mode

        :param actuator_group: the name of an actuator group, ex: 'light'.
        :param mode: the mode to which the actuator needs to be set. Can be
                     'on', 'off' or 'automatic'.
        :param level: the level to which the actuator needs to be set. Can be
                      a float between 0 and 100.
        :param countdown: the delay before which the actuator will be turned to
                          the specified mode.
        """
        if isinstance(actuator_group, gv.HardwareType):
            actuator_group = actuator_group.name
        # Get actuator handler
        actuator_handler = self.actuator_hub.actuator_handlers.get(actuator_group)
        if not actuator_handler:
            raise ValueError(
                f"Actuator group '{actuator_group}' is not mounted. No subroutine "
                f"managing it is currently running."
            )
        validated_mode: gv.ActuatorModePayload = \
            gv.safe_enum_from_name(gv.ActuatorModePayload, mode)
        async with actuator_handler.update_status_transaction():
            await actuator_handler.turn_to(
                turn_to=validated_mode, level=level, countdown=countdown)

    def get_actuator_handler(
            self,
            actuator_group: str,
    ) -> ActuatorHandler:
        """Retrieve the actuator handler for a specific actuator group.

        :param actuator_group: The name of the actuator group (e.g., 'light').
        :return: The ActuatorHandler managing the specified group.
        """
        return self.actuator_hub.get_handler(actuator_group)

    async def terminate_actuator_hub(self) -> None:
        """Release all actuator handlers and PIDs.

        Called during ecosystem termination. All handlers must be inactive
        (their managing subroutines must have stopped).
        """
        # Terminate actuator handlers
        for actuator_group in [*self.actuator_hub.actuator_handlers.keys()]:
            await self.actuator_hub.unmount_handler(actuator_group)
        # Terminate PIDs
        for pid_group in [*self.actuator_hub.pids.keys()]:
            del self.actuator_hub.pids[pid_group]

    # Sensors
    @property
    def sensors_data(self) -> gv.SensorsData | EMPTY:
        if self.get_subroutine_status("sensors"):
            sensors_subroutine: Sensors = self.get_subroutine("sensors")
            return sensors_subroutine.sensors_data
        return EMPTY

    # Light
    async def _send_nycthemeral_info(self) -> None:
        try:
            await self.engine.event_handler.send_payload_if_connected(
                "nycthemeral_info", ecosystem_uids=[self.uid])
        except Exception as e:
            self.logger.error(
                f"Encountered an error while sending light data. "
                f"{format_error(e)}"
            )

    async def refresh_lighting_hours(self, send_info: bool = True) -> None:
        await self.config.refresh_lighting_hours()
        if send_info and self.engine.message_broker_started:
            await self._send_nycthemeral_info()

    async def set_lighting_method(
            self,
            value: gv.LightingMethod,
    ) -> None:
        await self.config.set_lighting_method(value)

    async def set_nycthemeral_cycle(
            self,
            **value: Unpack[gv.NycthemeralCycleConfigDict],
    ) -> None:
        await self.config.set_nycthemeral_cycle(**value)

    # Health
    @property
    def plants_health(self) -> gv.HealthData | EMPTY:
        if self.get_subroutine_status("health"):
            health_subroutine: Health = self.get_subroutine("health")
            return health_subroutine.plants_health
        return EMPTY

    health_data = plants_health

    # Climate
    @property
    def regulated_climate_parameters(self) -> set[gv.ClimateParameter]:
        if self.get_subroutine_status("climate"):
            climate_subroutine: Climate = self.get_subroutine("climate")
            return set(climate_subroutine.regulated_parameters)
        return set()

    # Picture
    @property
    def picture_arrays(self) -> list[SerializableImage] | EMPTY:
        if self.get_subroutine_status("pictures"):
            picture_subroutine: Pictures = self.get_subroutine("pictures")
            arrays = picture_subroutine.picture_arrays
            if arrays:
                return arrays
        return EMPTY
