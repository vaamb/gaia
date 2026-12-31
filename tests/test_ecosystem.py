import asyncio
from unittest.mock import patch

import pytest

import gaia_validators as gv

from gaia import Ecosystem, EcosystemConfig, Engine
from gaia.exceptions import HardwareNotFound, SubroutineNotFound
from gaia.hardware import hardware_models
from gaia.hardware.abc import _MetaHardware
from gaia.hardware.camera import PiCamera

from tests import data as test_data
from tests.utils import with_hardware


hardware_dict = {
    test_data.sensor_uid: test_data.sensor_info,
    test_data.light_uid: test_data.light_info,
    test_data.heater_uid: test_data.heater_info,
}


@pytest.mark.asyncio
@with_hardware(hardware_dict)
class TestEcosystem:
    async def test_properties(
            self,
            ecosystem: Ecosystem,
            ecosystem_config: EcosystemConfig,
            engine: Engine,
    ):
        assert ecosystem.uid == test_data.ecosystem_uid
        assert ecosystem.name == test_data.ecosystem_name
        assert ecosystem.started is False
        assert ecosystem.config.__dict__ is ecosystem_config.__dict__
        assert ecosystem.engine.__dict__ is engine.__dict__
        assert ecosystem.subroutines_started == set()

    async def test_states(self, ecosystem: Ecosystem, caplog: pytest.LogCaptureFixture):
        assert not ecosystem.started

        await ecosystem.start()
        assert ecosystem.started
        assert "Ecosystem successfully started" in caplog.text
        with pytest.raises(RuntimeError, match=r"Ecosystem .* is already running"):
            await ecosystem.start()

        await ecosystem.stop()
        assert not ecosystem.started
        assert "Ecosystem successfully stopped" in caplog.text
        with pytest.raises(
            RuntimeError, match=r"Cannot stop an ecosystem that hasn't started"):
            await ecosystem.stop()

        # Test that starting an ecosystem that was stopped doesn't crash
        await ecosystem.start()

    async def test_subroutine_management(self, ecosystem: Ecosystem):
        # Simply dispatches work to subroutine, methods are tested there

        await ecosystem.enable_subroutine("light")
        await ecosystem.start_subroutine("light")
        assert ecosystem.get_subroutine_status("light")
        assert ecosystem.subroutines_started == {"light"}
        await ecosystem.refresh_subroutines()
        await ecosystem.stop_subroutine("light")
        assert ecosystem.subroutines_started == set()
        await ecosystem.disable_subroutine("light")

        with pytest.raises(SubroutineNotFound, match=r"is not valid."):
            await ecosystem.enable_subroutine("WrongSubroutine")

    async def test_refresh_subroutines_stops_all_when_none_needed(self, ecosystem: Ecosystem):
        await ecosystem.enable_subroutine("light")
        await ecosystem.refresh_subroutines()
        assert ecosystem.subroutines_started == {"light"}

        # Disabling the last enabled subroutine should stop it on the next refresh
        await ecosystem.disable_subroutine("light")
        await ecosystem.refresh_subroutines()
        assert ecosystem.subroutines_started == set()

    async def test_hardware(self, ecosystem: Ecosystem, caplog: pytest.LogCaptureFixture):
        # This test requires empty hardware
        for hardware_uid in [*ecosystem.hardware.keys()]:
            await ecosystem.remove_hardware(hardware_uid)

        await ecosystem.add_hardware(test_data.hardware_uid)
        assert f"Hardware {test_data.hardware_info['name']} has been set up." in caplog.text

        with pytest.raises(ValueError, match=r"Hardware .* is already mounted."):
            await ecosystem.add_hardware(test_data.hardware_uid)

        await ecosystem.remove_hardware(test_data.hardware_uid)
        assert f"Hardware {test_data.hardware_info['name']} has been dismounted." in caplog.text

        with pytest.raises(HardwareNotFound, match=f"Hardware '{test_data.hardware_uid}' not found."):
            await ecosystem.remove_hardware(test_data.hardware_uid)

    async def test_refresh_hardware(self, ecosystem: Ecosystem):
        hardware_needed: set[str] = set(hardware_dict.keys())

        assert {*ecosystem.hardware.keys()} == hardware_needed

        # Make sure refresh_hardware adds the hardware needed ...
        await ecosystem.remove_hardware(test_data.sensor_uid)
        # The only reference to this hardware should be gone and hence be collected
        assert test_data.sensor_uid not in _MetaHardware.instances
        # ... removes the unneeded hardware ...
        ecosystem.config.delete_hardware(test_data.heater_uid)
        assert {*ecosystem.hardware.keys()} != hardware_needed
        # ... refresh the hardware whose config has changed
        ecosystem.config.hardware_dict[test_data.light_uid]["level"] = gv.HardwareLevel.plants
        light_cfg = ecosystem.config.hardware_dict[test_data.light_uid]
        outdated_cfg = ecosystem.hardware[test_data.light_uid].dict_repr()
        assert gv.to_anonymous(outdated_cfg, "uid") != light_cfg
        await ecosystem.refresh_hardware()

        # "A0oZpCJ50D0ajfJs" was removed from the config
        assert {*ecosystem.hardware.keys()} == hardware_needed - {"A0oZpCJ50D0ajfJs"}

        uptodate_cfg = ecosystem.hardware[test_data.light_uid].dict_repr()
        assert gv.to_anonymous(uptodate_cfg, "uid") == light_cfg

        # Refreshing a second time should not raise an exception
        await ecosystem.refresh_hardware()

    async def test_refresh_hardware_applies_group_state(self, ecosystem: Ecosystem):
        """Actuators start turned off, so the ones (re)mounted by a refresh need
        to be turned to the state of their group."""
        new_uid = "newLightUid00000"
        handler = ecosystem.get_actuator_handler("light")
        async with handler.update_status_transaction(allow_inactive=True):
            await handler.acquire()
            await handler.turn_to(gv.ActuatorModePayload.on, level=42.0)

        # Update an actuator and add another one to the same group
        hardware_cfg = ecosystem.config.hardware_dict
        hardware_cfg[test_data.light_uid]["name"] = "Renamed light"
        hardware_cfg[new_uid] = {
            **hardware_cfg[test_data.light_uid], "name": "New", "address": "GPIO_26"}
        await ecosystem.refresh_hardware()

        assert ecosystem.hardware[test_data.light_uid].name == "Renamed light"
        for uid in (test_data.light_uid, new_uid):
            assert await ecosystem.hardware[uid].get_status() is True
            assert await ecosystem.hardware[uid].get_pwm_level() == 42.0
        # The state of the group itself did not change
        assert handler.status is True
        assert handler.mode is gv.ActuatorMode.manual

        # Actuators of a group turned off are not turned on
        assert await ecosystem.hardware[test_data.heater_uid].get_status() is False

        async with handler.update_status_transaction(allow_inactive=True):
            await handler.release()

    async def test_refresh_hardware_resiliency(
            self,
            ecosystem: Ecosystem,
            monkeypatch: pytest.MonkeyPatch,
    ):
        # Fake camera that raises during init
        class CrashingCamera(PiCamera):
            def __init__(self, *args, **kwargs):
                raise RuntimeError()

        # `setitem` registers the fake model and reverts it once the test is done,
        #  even if an assertion below fails, so the global `hardware_models` registry
        #  isn't polluted for the other tests.
        monkeypatch.setitem(hardware_models, "CrashingCamera", CrashingCamera)

        crashing_uid = "crashing_uid"
        ecosystem.config.hardware_dict[crashing_uid] = {
            "name": "crashing_device",
            "active": True,
            "address": "PICAMERA",
            "type": gv.HardwareType.camera,
            "level": gv.HardwareLevel.environment,
            "model": "CrashingCamera",
        }

        # Make sure the crashing hardware is needed but not mounted yet
        assert crashing_uid in ecosystem.get_hardware_needed()
        assert crashing_uid not in ecosystem.hardware
        # Remove a healthy hardware
        await ecosystem.remove_hardware(test_data.sensor_uid)
        assert test_data.sensor_uid not in ecosystem.hardware
        # This shouldn't raise
        await ecosystem.refresh_hardware()
        # The crashing hardware has been flagged as failing ...
        assert crashing_uid not in ecosystem.get_hardware_needed()
        assert crashing_uid in ecosystem._failing_hardware
        assert crashing_uid not in ecosystem.hardware
        # ... while the other (healthy) hardware has been mounted
        assert test_data.sensor_uid in ecosystem.hardware

    @pytest.mark.parametrize("action", ["start", "stop", "refresh"])
    async def test_failing_subroutine_logs_traceback(
            self,
            ecosystem: Ecosystem,
            caplog: pytest.LogCaptureFixture,
            action: str,
    ):
        method = getattr(ecosystem, f"{action}_subroutine")
        with patch(
                f"gaia.subroutines.light.Light.{action}",
                side_effect=RuntimeError("Oops")):
            # The error should be swallowed, but remain traceable
            await method("light")
        assert "ERROR msg: `RuntimeError: Oops`" in caplog.text
        assert "Traceback (most recent call last)" in caplog.text

    async def test_hardware_ecosystem_restart(self, ecosystem: Ecosystem):
        await ecosystem.start()
        hardware = set(ecosystem.hardware)
        assert hardware

        await ecosystem.stop()
        assert ecosystem.hardware == {}
        assert not ecosystem.virtual_self.status

        await ecosystem.start()
        assert set(ecosystem.hardware) == hardware
        assert not ecosystem._failing_hardware

        await ecosystem.refresh_hardware()
        assert set(ecosystem.hardware) == hardware

    async def test_deactivate_hardware(self, ecosystem: Ecosystem):
        old_cfg = ecosystem.hardware[test_data.light_uid].dict_repr()
        assert old_cfg["active"] is True

        ecosystem.config.hardware_dict[test_data.light_uid]["active"] = False
        await ecosystem.refresh_hardware()

        assert test_data.light_uid not in ecosystem.hardware

    async def test_get_actuators(self, ecosystem: Ecosystem):
        assert ecosystem.get_actuators("light").keys() == {test_data.light_uid}
        assert ecosystem.get_actuators("cooler") == {}

        # A sensor in the "light" group is not one of its actuators
        ecosystem.config.update_hardware(test_data.sensor_uid, groups=["light"])
        await ecosystem.refresh_hardware()

        assert "light" in ecosystem.hardware[test_data.sensor_uid].groups
        assert ecosystem.get_actuators("light").keys() == {test_data.light_uid}

    async def test_actuators_data(self, ecosystem: Ecosystem):
        actuator_states = ecosystem.actuator_hub.as_dict()
        assert actuator_states
        assert len(actuator_states) == len(ecosystem.get_actuator_groups_needed())
        for actuator in actuator_states.values():
            # No subroutine is activated, handlers should just be initialized
            assert not actuator["active"]
            assert actuator["mode"] is gv.ActuatorMode.automatic
            assert not actuator["status"]
            assert actuator["level"] == 0

    async def test_turn_actuator(self, ecosystem: Ecosystem):
        with pytest.raises(RuntimeError, match=r"This actuator is not active."):
            await ecosystem.turn_actuator("light", gv.ActuatorModePayload.automatic)

        # All subroutines are disabled by default in testing config
        await ecosystem.enable_subroutine("light")
        await ecosystem.start_subroutine("light")

        actuator_handler = ecosystem.actuator_hub.get_handler("light")

        await ecosystem.turn_actuator("light", gv.ActuatorModePayload.on)
        assert actuator_handler.mode is gv.ActuatorMode.manual
        assert actuator_handler.status
        assert actuator_handler.level == 100.0

        await ecosystem.turn_actuator("light", gv.ActuatorModePayload.off)
        assert not actuator_handler.status

        await ecosystem.turn_actuator("light", gv.ActuatorModePayload.automatic)
        assert actuator_handler.mode is gv.ActuatorMode.automatic

        await ecosystem.turn_actuator("light", gv.ActuatorModePayload.on, countdown=0.05)
        assert actuator_handler.mode is gv.ActuatorMode.automatic
        await asyncio.sleep(0.1)
        assert actuator_handler.status
        assert actuator_handler.mode is gv.ActuatorMode.manual

        await ecosystem.turn_actuator("light", gv.ActuatorModePayload.on, level=75.0)
        assert actuator_handler.level == 75.0

        await ecosystem.turn_actuator("light", gv.ActuatorModePayload.automatic)

        with pytest.raises(ValueError):
            await ecosystem.turn_actuator(gv.HardwareType.light, "WrongMode")

        await ecosystem.stop_subroutine("light")


#@with_hardware({test_data.light_uid: test_data.light_info})
#class TestEcosystemActuators:
#    def test_actuators_data(self, ecosystem: Ecosystem):
#        actuator_states = ecosystem.actuator_hub.as_dict()
#        assert len(actuator_states) == len(ecosystem.actuator_hub.actuator_handlers)
#        for actuator in actuator_states.values():
#            assert not actuator["active"]
#            assert not actuator["status"]
#            assert actuator["mode"] is gv.ActuatorMode.automatic
