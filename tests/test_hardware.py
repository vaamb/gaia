from asyncio import all_tasks, create_task, Future, sleep, wait_for

import math
from typing import cast, Type
from uuid import uuid4

import pytest
from websockets import ServerConnection
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedError

import gaia_validators as gv

from gaia import Engine
from gaia.exceptions import DeviceError, HardwareNotFound
from gaia.hardware import get_hardware_specs, hardware_models
from gaia.hardware.multiplexers import Multiplexer, TCA9548A
from gaia.hardware.abc import (
    _MetaHardware, Address, CameraMixin, DimmerMixin, gpioAddressMixin, GPIOAddress,
    Hardware, I2CAddress, i2cAddressMixin, InvalidAddressError, Measure, OneWireAddress,
    OneWireAddressMixin, PiCameraAddress, PiCameraAddressMixin, PlantLevelMixin,
    SensorMixin, SensorRead, SwitchMixin, Unit, WebSocketAddress, WebSocketAddressMixin,
    WebSocketHardwareManager, WebSocketMessage)
from gaia.hardware.actuators.websocket import WebSocketDimmer, WebSocketSwitch
from gaia.hardware.sensors.websocket import WebSocketSensor
from gaia.hardware.sensors.virtual import virtualDHT22
from gaia.utils import create_uid
from gaia.virtual import VirtualEcosystem

from .data import (
    ecosystem_uid, i2c_sensor_ens160_uid, i2c_sensor_veml7700_uid, IO_dict,
    sensor_uid, ws_dimmer_uid, ws_sensor_uid, ws_switch_uid)
from .utils import yield_control


WEBSOCKET_URL: str = "ws://gaia-device:gaia@127.0.0.1:19171"


def _get_hardware_config(hardware_cls: Type[Hardware]) -> gv.HardwareConfigDict:
    base_cfg: gv.HardwareConfigDict = {
        "uid": create_uid(16),
        "name": "VirtualTestHardware",
        "address": None,
        "model": None,
        "type": None,
        "level": None,
        "measures": [],
        "plants": [],
        "multiplexer_model": None,
    }

    # Setup address
    if issubclass(hardware_cls, gpioAddressMixin):
        base_cfg["address"] = "GPIO_12"
    elif issubclass(hardware_cls, i2cAddressMixin):
        base_cfg["address"] = "I2C_default"
    elif issubclass(hardware_cls, OneWireAddressMixin):
        base_cfg["address"] = "onewire_default"
    elif issubclass(hardware_cls, PiCameraAddressMixin):
        base_cfg["address"] = "picamera"
    elif issubclass(hardware_cls, WebSocketAddressMixin):
        base_cfg["address"] = "websocket_127.0.0.1"
    else:
        raise ValueError("Unknown hardware address")

    # Setup model
    base_cfg["model"] = hardware_cls.__name__

    # Setup type
    if issubclass(hardware_cls, SensorMixin):
        base_cfg["type"] = gv.HardwareType.sensor
    elif issubclass(hardware_cls, CameraMixin):
        base_cfg["type"] = gv.HardwareType.camera
    elif issubclass(hardware_cls, (DimmerMixin, SwitchMixin)):
        base_cfg["type"] = gv.HardwareType.light
    else:
        raise ValueError("Unknown hardware type")

    # Setup measures
    if issubclass(hardware_cls, SensorMixin):
        if hardware_cls.measures_available is not Ellipsis:
            base_cfg["measures"] = [
                measure.name
                for measure in hardware_cls.measures_available.keys()
            ]
        else:
            base_cfg["measures"] = ["temperature|°C", "humidity|%"]
    # Setup plants
    if issubclass(hardware_cls, PlantLevelMixin):
        base_cfg["level"] = gv.HardwareLevel.plants
        base_cfg["plants"] = ["VirtualTestPlant"]
    else:
        base_cfg["level"] = gv.HardwareLevel.environment

    return base_cfg


class TestAddress:
    def test_gpio_address(self):
        addr = Address.from_str("GPIO_12")
        assert isinstance(addr, GPIOAddress)
        assert addr.main == 12
        assert repr(addr) == "GPIO_12"

    def test_i2c_address_simple(self):
        addr = Address.from_str("I2C_0x10")
        assert isinstance(addr, I2CAddress)
        assert addr.main == 0x10
        assert not addr.is_multiplexed

    def test_i2c_address_multiplexed(self):
        addr = Address.from_str("I2C_0x70#1@0x10")
        assert isinstance(addr, I2CAddress)
        assert addr.main == 0x10
        assert addr.multiplexer_address == 0x70
        assert addr.multiplexer_channel == 1
        assert addr.is_multiplexed

    def test_i2c_address_default(self):
        addr = Address.from_str("I2C_default")
        assert isinstance(addr, I2CAddress)
        assert addr.main == 0

    def test_onewire_address_default(self):
        addr = Address.from_str("ONEWIRE_default")
        assert isinstance(addr, OneWireAddress)
        assert addr.main is None

    def test_onewire_address_with_id(self):
        addr = Address.from_str("ONEWIRE_d1b4570a6461")
        assert isinstance(addr, OneWireAddress)
        assert addr.main == "d1b4570a6461"

    def test_websocket_address_no_ip(self):
        addr = Address.from_str("WEBSOCKET")
        assert isinstance(addr, WebSocketAddress)
        assert addr.main is None
        assert repr(addr) == "WEBSOCKET"

    def test_websocket_address_with_ip(self):
        addr = Address.from_str("WEBSOCKET_127.0.0.1")
        assert isinstance(addr, WebSocketAddress)
        assert addr.main == "127.0.0.1"

    def test_picamera_address(self):
        addr = Address.from_str("PICAMERA")
        assert isinstance(addr, PiCameraAddress)
        assert repr(addr) == "PICAMERA"

    def test_invalid_gpio_pin_number(self):
        with pytest.raises(InvalidAddressError):
            Address.from_str("GPIO_not_a_number")

    def test_invalid_websocket_ip(self):
        with pytest.raises(InvalidAddressError):
            Address.from_str("WEBSOCKET_not_an_ip")

    def test_unknown_address_type(self):
        with pytest.raises(InvalidAddressError):
            Address.from_str("UNKNOWN_123")

    def test_address_repr_roundtrip(self):
        valid_strings = [
            "GPIO_12",
            "I2C_0x10",
            "I2C_0x70#1@0x10",
            "WEBSOCKET",
            "WEBSOCKET_127.0.0.1",
        ]
        for s in valid_strings:
            assert repr(Address.from_str(s)) == s


@pytest.mark.asyncio
async def test_hardware_registry():
    hardware_cfg = gv.HardwareConfig(**{"uid": sensor_uid, **IO_dict[sensor_uid]})
    hardware = await Hardware.initialize(hardware_cfg, ecosystem_uid)
    assert hardware.uid in _MetaHardware.instances


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hardware_cls",
    hardware_models.values(),
    ids=hardware_models.keys(),
)
async def test_hardware_methods(hardware_cls: Type[Hardware], virtual_ecosystem: VirtualEcosystem):
    # Create required config
    hardware_cfg = _get_hardware_config(hardware_cls)

    # Make sure the hardware can be initialized
    hardware = await Hardware.initialize(gv.HardwareConfig(**hardware_cfg), ecosystem_uid)
    # Make sure the hardware has the required attributes and methods
    if isinstance(hardware, gpioAddressMixin):
        assert hardware.pin
    if isinstance(hardware, i2cAddressMixin):
        assert hardware._get_i2c() is not None
    if isinstance(hardware, WebSocketAddressMixin):
        await hardware.register()
    if isinstance(hardware, PlantLevelMixin):
        assert len(hardware.plants) > 0
    if isinstance(hardware, SensorMixin):
        assert isinstance(await hardware.get_data(), list)
    if isinstance(hardware, CameraMixin):
        assert hardware.camera_dir
        assert await hardware.get_image((42, 21))
    if isinstance(hardware, DimmerMixin):
        assert isinstance(await hardware.set_pwm_level(100), bool)
    if isinstance(hardware, SwitchMixin):
        assert isinstance(await hardware.turn_on(), bool)
        assert isinstance(await hardware.turn_off(), bool)
    if isinstance(hardware, WebSocketAddressMixin):
        await hardware.unregister()
    # Perform clean-up
    await hardware.terminate()


@pytest.mark.asyncio
async def test_virtual_sensor(virtual_ecosystem: VirtualEcosystem):
    hardware_cfg = gv.HardwareConfig(**{"uid": f"extra_{sensor_uid}", **IO_dict[sensor_uid]})
    hardware_cfg.model = f"virtual{hardware_cfg.model}"
    sensor = cast(virtualDHT22, await Hardware.initialize(hardware_cfg, ecosystem_uid))
    measures = sensor.measures
    sensor._measures = {Measure.temperature: Unit.celsius_degree}

    # Virtual ecosystem measure is cached for 5 seconds and virtualized sensors
    # will use this value. However, non-virtualized sensors will output random
    # values that will eventually be out of range of the virtual ecosystem.
    try:
        for _ in range(5):
            record = await sensor.get_data()
            temperature_sensor = record[0].value
            virtual_ecosystem.measure()
            temperature_virtual = virtual_ecosystem.temperature
            assert math.isclose(temperature_sensor, temperature_virtual, rel_tol=0.05)
    finally:
        sensor._measures = measures


@pytest.mark.asyncio
async def test_i2c_address_injection(virtual_ecosystem: VirtualEcosystem):
    for hardware_uid in (i2c_sensor_ens160_uid, i2c_sensor_veml7700_uid):
        hardware_cfg = gv.HardwareConfig(**{"uid": f"extra_{hardware_uid}", **IO_dict[hardware_uid]})
        hardware = await Hardware.initialize(hardware_cfg, ecosystem_uid)
        assert hardware.address.main not in ("default", "def", 0x0)
        assert hardware.address.multiplexer_address != 0x0


def test_hardware_specs():
    specs = {
        name: get_hardware_specs(hardware)
        for name, hardware in hardware_models.items()
        if not name.startswith("virtual")
    }

    # Capabilities are gathered along the MRO, so composite mixins report all
    #  of them, including the ones from intermediate mixins
    assert specs["gpioDimmable"] == {
        "interface": "GPIO",
        "capabilities": ["actuator", "dimmer", "switch"],
    }
    assert specs["DS18B20"]["interface"] == "OneWire"
    assert specs["PiCamera"]["capabilities"] == ["camera"]


class TestMultiplexer:
    @pytest.fixture(autouse=True)
    def _reset_requirements_cache(self):
        # The requirement check result is cached on the class. Reset it after
        #  each test so a forced error does not leak into other tests.
        yield
        TCA9548A._requirements_error = ...

    def test_get_model_subclass(self):
        assert Multiplexer.get_model_subclass("TCA9548A") is TCA9548A
        with pytest.raises(HardwareNotFound):
            Multiplexer.get_model_subclass("NotAMultiplexer")

    @pytest.mark.asyncio
    async def test_check_requirements_met(self, monkeypatch):
        # Off-Raspberry Pi the compatibility device is always importable, so the
        #  check must succeed and cache a `None` (no error).
        monkeypatch.setattr(TCA9548A, "_requirements_error", ...)
        await TCA9548A.check_requirements()
        assert TCA9548A._requirements_error is None

    @pytest.mark.asyncio
    async def test_check_requirements_caches_and_raises(self, monkeypatch):
        error = RuntimeError("library missing")

        async def failing_check(cls):
            return error

        monkeypatch.setattr(TCA9548A, "_requirements_error", ...)
        monkeypatch.setattr(
            TCA9548A, "_on_check_requirements", classmethod(failing_check))

        with pytest.raises(RuntimeError, match="library missing"):
            await TCA9548A.check_requirements()
        # The error is cached so the underlying check is not repeated
        assert TCA9548A._requirements_error is error

    @pytest.mark.asyncio
    async def test_initialize_propagates_multiplexer_requirement_error(
            self, virtual_ecosystem: VirtualEcosystem, monkeypatch):
        # Regression: a failed multiplexer requirement must surface when a
        #  multiplexed hardware is initialized. This proves the check is wired
        #  into `Hardware.initialize` and that the multiplexer is resolved
        #  through the multiplexer registry (not the hardware one).
        error = RuntimeError("multiplexer library missing")

        async def failing_check(cls):
            return error

        # Reset the cache here (not in a fixture): the `virtual_ecosystem`
        #  fixture spins up the engine config, which already ran — and cached —
        #  the real requirement check during its setup.
        monkeypatch.setattr(TCA9548A, "_requirements_error", ...)
        monkeypatch.setattr(
            TCA9548A, "_on_check_requirements", classmethod(failing_check))

        hardware_cfg = gv.HardwareConfig(
            **{"uid": f"mux_{i2c_sensor_ens160_uid}", **IO_dict[i2c_sensor_ens160_uid]})
        with pytest.raises(RuntimeError, match="multiplexer library missing"):
            await Hardware.initialize(hardware_cfg, ecosystem_uid)


@pytest.mark.asyncio
class TestWebsocketHardware:
    @pytest.fixture(autouse=True)
    def short_fail_safe_timeout(self, monkeypatch: pytest.MonkeyPatch):
        # Most simulated devices don't answer the "off" sent by `terminate()`
        monkeypatch.setattr(
            "gaia.hardware.actuators.websocket.FAIL_SAFE_TIMEOUT", 0.1)

    async def _connect_device(self, hardware: WebSocketAddressMixin):
        """Connect a simulated device to the WebSocket manager."""
        websocket = await connect(WEBSOCKET_URL)
        await websocket.send(hardware.uid)
        await yield_control()  # Allow for WebSocketHardwareManager background loop to spin
        return websocket

    async def test_manager(
            self,
            websocket_manager: WebSocketHardwareManager,
            caplog: pytest.LogCaptureFixture,
    ):
        # Make sure the manager start and can handle connections
        await websocket_manager.start()
        websocket = await connect(WEBSOCKET_URL)
        await websocket.send("test")
        await yield_control()  # Allow for WebSocketHardwareManager background loop to spin
        assert "Device test is trying to connect" in caplog.text

        # Stop manager
        await websocket_manager.stop()
        # Make sure the connection is closed ...
        with pytest.raises(ConnectionClosed):
            await websocket.send("test")
        # ... and that it can't be reconnected
        await sleep(0.1)  # Allow for the connection to be closed
        with pytest.raises(ConnectionRefusedError):
            await connect(WEBSOCKET_URL)

        # Make sure the manager can handle new connections once restarted
        await websocket_manager.start()
        await connect(WEBSOCKET_URL)

        # And that it can be stopped again
        await websocket_manager.stop()

    async def test_manager_errors(self, websocket_manager: WebSocketHardwareManager):
        # Stop before start
        with pytest.raises(RuntimeError, match="not currently running"):
            await websocket_manager.stop()

        # Start twice
        await websocket_manager.start()
        with pytest.raises(RuntimeError, match="already running"):
            await websocket_manager.start()

    async def test_unregistered_device_rejected(
            self,
            websocket_manager: WebSocketHardwareManager,
            caplog: pytest.LogCaptureFixture,
    ):
        await websocket_manager.start()

        websocket = await connect(WEBSOCKET_URL)
        await websocket.send("unknown_uid")
        await yield_control()

        assert "is trying to connect but is not registered" in caplog.text

        with pytest.raises(ConnectionClosed):
            await websocket.recv()

    async def test_wrong_ip_device_rejected(
            self,
            websocket_manager: WebSocketHardwareManager,
            caplog: pytest.LogCaptureFixture,
    ):
        fake_uid = "fake_uid_wrong_ip"
        await websocket_manager.register_hardware(fake_uid, "192.168.1.1")
        await websocket_manager.start()

        websocket = await connect(WEBSOCKET_URL)
        await websocket.send(fake_uid)
        await yield_control()

        assert "is trying to connect from an unexpected" in caplog.text

        with pytest.raises(ConnectionClosed):
            await websocket.recv()


    async def test_hardware(self, caplog: pytest.LogCaptureFixture):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        # Test device connection
        websocket = await self._connect_device(hardware)
        assert f"Device {hardware.uid} connected" in caplog.text

        # Test ´_send_msg_and_forget()´
        msg = "Test msg"
        await hardware._send_msg_and_forget(msg)
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        assert response.uuid is None
        assert response.data == msg

        # Test ´_send_msg_and_wait()´
        # Send message from Gaia to device
        task = create_task(hardware._send_msg_and_wait(msg))
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        assert response.uuid is not None
        assert response.data == msg
        # Get response, from device to Gaia
        payload = WebSocketMessage(uuid=response.uuid, data=msg * 2).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        response = await task
        assert response == msg * 2

        # Test ´_send_msg_and_wait()´ timeout
        with pytest.raises(TimeoutError):
            await hardware._send_msg_and_wait(msg, timeout=0.1)

        await hardware.terminate()

    async def test_hardware_connected_property(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        assert not hardware.connected

        websocket = await self._connect_device(hardware)
        assert hardware.connected

        await websocket.close()
        await yield_control()
        assert not hardware.connected

        await hardware.terminate()

    async def test_reconnection_is_picked_up(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        websocket = await self._connect_device(hardware)
        await websocket.close()
        await yield_control()

        # The listening loop must pick up the new connection right away, without
        #  waiting for a polling period
        websocket = await self._connect_device(hardware)
        task = create_task(hardware._send_msg_and_wait("ping", timeout=0.1))
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        await websocket.send(
            WebSocketMessage(uuid=response.uuid, data="pong").model_dump_json())
        assert await task == "pong"

        await hardware.terminate()

    async def test_reconnection_replaces_previous_connection(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        # The device reconnects before its previous connection was detected as
        #  closed, e.g. after a reboot
        old_websocket = await self._connect_device(hardware)
        websocket = await self._connect_device(hardware)

        # The previous connection is closed, without dropping the new one
        await wait_for(old_websocket.wait_closed(), timeout=1)
        await yield_control()
        assert hardware.connected

        # And responses are read from the new connection
        task = create_task(hardware._send_msg_and_wait("ping", timeout=0.1))
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        await websocket.send(
            WebSocketMessage(uuid=response.uuid, data="pong").model_dump_json())
        assert await task == "pong"

        await hardware.terminate()

    async def test_terminate_leaves_no_pending_task(self):
        tasks_before = all_tasks()
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        await self._connect_device(hardware)

        await hardware.terminate()
        await yield_control()

        assert all_tasks() <= tasks_before

    async def test_terminate_turns_off_before_disconnecting(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        websocket = await self._connect_device(hardware)

        task = create_task(hardware.terminate())
        message = WebSocketMessage.model_validate_json(await websocket.recv())
        assert message.data == {"action": "turn_actuator", "data": "off"}
        await websocket.send(WebSocketMessage(
            uuid=message.uuid,
            data={"status": gv.Result.success, "data": True},
        ).model_dump_json())
        message = WebSocketMessage.model_validate_json(await websocket.recv())
        assert message.data == "disconnecting"
        await task

    @pytest.mark.parametrize("uid", [ws_switch_uid, ws_dimmer_uid])
    async def test_fail_safe_does_not_wait_for_silent_device(
            self,
            uid: str,
            caplog: pytest.LogCaptureFixture,
    ):
        hardware_cfg = gv.HardwareConfig(**{"uid": uid, **IO_dict[uid]})
        hardware = cast(
            WebSocketSwitch | WebSocketDimmer,
            await Hardware.initialize(hardware_cfg, ecosystem_uid))
        # The device is connected but never answers
        await self._connect_device(hardware)

        assert await wait_for(hardware.fail_safe(), timeout=2) is False
        assert "did not confirm its fail-safe state" in caplog.text
        # The request timed out is not left pending
        assert not hardware._requests

        await hardware.terminate()

    async def test_switch(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        # Connect the device
        websocket = await self._connect_device(hardware)

        # Turn on
        task = create_task(hardware.turn_on())
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        assert response.data == {"action": "turn_actuator", "data": "on"}

        payload = WebSocketMessage(
            uuid=response.uuid,
            data={
                "status": gv.Result.success,
                "data": True,
            }
        ).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        response = await task
        assert response

        # Turn off
        task = create_task(hardware.turn_off())
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        assert response.data == {"action": "turn_actuator", "data": "off"}

        payload = WebSocketMessage(
            uuid=response.uuid,
            data={
                "status": gv.Result.success,
                "data": True
            }
        ).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        response = await task
        assert response

        await hardware.terminate()

    async def test_switch_failure(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        websocket = await self._connect_device(hardware)

        task = create_task(hardware.turn_on())
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)

        payload = WebSocketMessage(
            uuid=response.uuid,
            data={
                "status": gv.Result.failure,
                "message": "An error occurred",
            },
        ).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        result = await task
        assert result is False

        await hardware.terminate()

    async def test_dimmer(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_dimmer_uid, **IO_dict[ws_dimmer_uid]})
        hardware = cast(WebSocketDimmer, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        # Connect the device
        websocket = await self._connect_device(hardware)

        # Set PWM level
        task = create_task(hardware.set_pwm_level(42))
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        assert response.data == {"action": "set_level", "data": 42}

        payload = WebSocketMessage(
            uuid=response.uuid,
            data={
                "status": gv.Result.success,
                "data": True,
            }
        ).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        response = await task
        assert response

        await hardware.terminate()

    async def test_dimmer_failure(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_dimmer_uid, **IO_dict[ws_dimmer_uid]})
        hardware = cast(WebSocketDimmer, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        websocket = await self._connect_device(hardware)

        task = create_task(hardware.set_pwm_level(42))
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)

        payload = WebSocketMessage(
            uuid=response.uuid,
            data={
                "status": gv.Result.failure,
                "message": "An error occurred",
            },
        ).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        result = await task
        assert result is False

        await hardware.terminate()

    async def test_sensor(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_sensor_uid, **IO_dict[ws_sensor_uid]})
        hardware = cast(WebSocketSensor, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        # Connect the device
        websocket = await self._connect_device(hardware)

        task = create_task(hardware.get_data())
        await yield_control()
        raw_response = await websocket.recv()
        response = WebSocketMessage.model_validate_json(raw_response)
        assert response.data == {"action": "send_data"}

        data = [SensorRead("not_an_uid", "def_a_measure", 42)]
        payload = WebSocketMessage(
            uuid=response.uuid,
            data={
                "status": gv.Result.success,
                "data": data,
            }
        ).model_dump_json()
        await websocket.send(payload)
        await yield_control()
        response = await task
        assert response == data

        await hardware.terminate()

    @staticmethod
    async def _drop_connection(hardware: WebSocketAddressMixin) -> None:
        # Drop the TCP link without a closing handshake, and keep the connection
        #  registered as if Gaia had not noticed yet
        connection = hardware.websocket_manager.get_connection(hardware.uid)
        assert connection is not None
        connection.transport.abort()
        await wait_for(connection.wait_closed(), timeout=1)
        await yield_control()  # Let the manager forget the connection first
        hardware.websocket_manager.device_connections[hardware.uid] = connection
        with pytest.raises(ConnectionClosedError):
            await connection.send("anything")

    async def test_listening_loop_is_resilient(
            self,
            caplog: pytest.LogCaptureFixture,
    ):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        websocket = await self._connect_device(hardware)

        # A message without uuid shouldn't crash ...
        await websocket.send(WebSocketMessage(uuid=None, data="hi").model_dump_json())
        await yield_control()  # allow the listening loop to ... listen
        assert "Received a message without uuid: hi" in caplog.text

        # ... so is response to a request that is already done but not cleaned up yet
        uuid = uuid4()
        future = Future()
        future.set_result("first response")
        connection = hardware.websocket_manager.get_connection(hardware.uid)
        hardware._requests[uuid] = (connection, future)
        await websocket.send(WebSocketMessage(uuid=uuid, data="again").model_dump_json())
        await yield_control()  # allow the listening loop to ... listen
        msg = f"Received an unexpected response to request {uuid}: again"
        assert msg in caplog.text

        # A new request is still honored
        task = create_task(hardware._send_msg_and_wait("ping", timeout=1))
        response = WebSocketMessage.model_validate_json(await websocket.recv())
        await websocket.send(
            WebSocketMessage(uuid=response.uuid, data="pong").model_dump_json())
        assert await task == "pong"

        await hardware.terminate()

    @pytest.mark.parametrize(["uid", "method", "args"], [
        (ws_switch_uid, "turn_on", ()),
        (ws_switch_uid, "turn_off", ()),
        (ws_dimmer_uid, "set_pwm_level", (42,)),
    ])
    async def test_actuator_actions_after_abrupt_close(
            self,
            uid: str,
            method: str,
            args: tuple,
    ):
        hardware_cfg = gv.HardwareConfig(**{"uid": uid, **IO_dict[uid]})
        hardware = await Hardware.initialize(hardware_cfg, ecosystem_uid)
        await self._connect_device(hardware)
        await self._drop_connection(hardware)

        assert await getattr(hardware, method)(*args) is False

        await hardware.terminate()

    async def test_failed_send_leaves_no_request(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        await self._connect_device(hardware)
        await self._drop_connection(hardware)

        with pytest.raises(ConnectionClosedError):
            await hardware._send_msg_and_wait("ping", timeout=0.1)
        assert not hardware._requests

        await hardware.terminate()

    async def test_unregister_after_abrupt_close(self):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        manager = hardware.websocket_manager
        await self._connect_device(hardware)
        await self._drop_connection(hardware)

        await hardware.unregister()

        assert hardware._task is None
        assert manager.registered_hardware == 0
        assert not manager.is_running

        await hardware.terminate()

    async def test_connection_drop_fails_pending_request(
            self,
            caplog: pytest.LogCaptureFixture,
    ):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        hardware = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        websocket = await self._connect_device(hardware)

        task = create_task(hardware.turn_on())
        await websocket.recv()
        # A request sent on another connection must be left alone
        other_request = Future()
        hardware._requests[uuid4()] = (cast(ServerConnection, object()), other_request)
        websocket.transport.abort()

        # Use a timeout way less than the request timeout
        assert await wait_for(task, timeout=1) is False
        assert "closed before it responded" in caplog.text
        assert not other_request.done()

        await hardware.terminate()

        # Nothing keeps the hardware alive, or it could not be initialized again
        del hardware
        assert ws_switch_uid not in _MetaHardware.instances

    async def test_unreachable_actuator_state_is_unknown(
            self,
            caplog: pytest.LogCaptureFixture,
    ):
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        switch = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_dimmer_uid, **IO_dict[ws_dimmer_uid]})
        dimmer = cast(WebSocketDimmer, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        # The devices never connected
        with pytest.raises(DeviceError, match="Could not connect"):
            await switch.get_status()
        assert "Failed to get status. Could not connect" in caplog.text
        with pytest.raises(DeviceError, match="Could not connect"):
            await dimmer.get_pwm_level()
        assert "Failed to get PWM level. Could not connect" in caplog.text

        await switch.terminate()
        await dimmer.terminate()

    @pytest.mark.parametrize("data", ["not a dict", None, {"status": "success"}])
    async def test_invalid_response(self, data, monkeypatch: pytest.MonkeyPatch):
        async def respond(*args, **kwargs):
            return data

        monkeypatch.setattr(WebSocketAddressMixin, "_send_msg_and_wait", respond)

        hardware_cfg = gv.HardwareConfig(**{"uid": ws_switch_uid, **IO_dict[ws_switch_uid]})
        switch = cast(WebSocketSwitch, await Hardware.initialize(hardware_cfg, ecosystem_uid))
        hardware_cfg = gv.HardwareConfig(**{"uid": ws_sensor_uid, **IO_dict[ws_sensor_uid]})
        sensor = cast(WebSocketSensor, await Hardware.initialize(hardware_cfg, ecosystem_uid))

        assert await switch.turn_on() is False
        with pytest.raises(DeviceError):
            await switch.get_status()
        assert await sensor.get_data() == []

        await switch.terminate()
        await sensor.terminate()


@pytest.mark.asyncio
async def test_cleanup(engine: Engine):
    assert not _MetaHardware.instances
