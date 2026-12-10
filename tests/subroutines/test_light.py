import pytest

import gaia_validators as gv

from gaia import Ecosystem
from gaia.subroutines import Light, Sensors

from tests import data as test_data
from tests.utils import with_hardware


light_dict = {
    test_data.i2c_sensor_veml7700_uid: test_data.i2c_sensor_veml7700_info,
    test_data.light_uid: test_data.light_info,
}


@pytest.mark.asyncio
@with_hardware(light_dict)
class TestLightSubroutine:
    async def test_manageable(self, ecosystem: Ecosystem, light_subroutine: Light):
        assert light_subroutine.manageable

        ecosystem.config.delete_hardware(test_data.light_uid)
        await ecosystem.refresh_hardware()

        assert not light_subroutine.manageable

    async def test_hardware_needed(self, light_subroutine: Light):
        uids = light_subroutine.hardware.keys()
        assert uids == {test_data.light_uid}

    async def test_actuator_group_unlinked(self, ecosystem: Ecosystem, light_subroutine: Light):
        # The subroutine cannot run without an actuator group: the config
        #  keeps the default one when the lights are unlinked
        ecosystem.config.set_climate_parameter(
            "light",
            day=250_000,
            night=0,
            hysteresis=10_000,
            linked_actuator_group_decrease=None,
            linked_actuator_group_increase=None,
        )

        assert light_subroutine.hardware.keys() == {test_data.light_uid}
        assert "light" in ecosystem.config.get_actuator_groups()

    async def test_turn_light(self, light_subroutine: Light):
        with pytest.raises(RuntimeError, match=r"Light subroutine is not started"):
            await light_subroutine.turn_light(gv.ActuatorModePayload.on)

        light_subroutine.enable()
        await light_subroutine.start()
        await light_subroutine.turn_light(gv.ActuatorModePayload.on)
        await light_subroutine.turn_light(gv.ActuatorModePayload.off)
        await light_subroutine.turn_light(gv.ActuatorModePayload.automatic)

        with pytest.raises(ValueError):
            await light_subroutine.turn_light("WrongMode")

    @pytest.mark.parametrize("lighting_needed", [True, False], ids=["lights_on", "lights_off"])
    async def test_routine(
            self,
            sensors_subroutine: Sensors,
            light_subroutine: Light,
            monkeypatch: pytest.MonkeyPatch,
            lighting_needed: bool,
    ):
        monkeypatch.setattr(
            sensors_subroutine.ecosystem.config, "is_lighting_needed",
            lambda now=None, rv=lighting_needed: rv,
        )
        
        # Sensors subroutine is required for full routine
        sensors_subroutine.enable()
        await sensors_subroutine.start()

        # Enable the subroutines
        light_subroutine.enable()

        # Test start, routine, refresh and stop
        await light_subroutine.start()

        assert light_subroutine._actuator_group == "light"
        actuator_handler = light_subroutine.actuator_handler
        assert actuator_handler.active
        assert len(light_subroutine.light_sensors) > 0

        await light_subroutine.routine()

        await light_subroutine.refresh()

        await light_subroutine.stop()

        # Stopping should deactivate the actuator handler it activated
        assert light_subroutine._actuator_group is None
        assert not actuator_handler.active

        # Disable the subroutine
        light_subroutine.disable()

    @pytest.mark.parametrize("lighting_needed", [True, False], ids=["lights_on", "lights_off"])
    async def test_refresh_relinked_group(
            self,
            ecosystem: Ecosystem,
            light_subroutine: Light,
            monkeypatch: pytest.MonkeyPatch,
            lighting_needed: bool,
    ):
        monkeypatch.setattr(
            ecosystem.config, "is_lighting_needed",
            lambda now=None, rv=lighting_needed: rv,
        )
        light_subroutine.enable()
        await light_subroutine.start()
        light_handler = light_subroutine.actuator_handler
        assert light_handler.active
        await light_subroutine.routine()
        assert light_handler.status is lighting_needed

        # Move the lights to a new group: its handler only exists once the
        #  hardware is refreshed, so the ecosystem must mount it before
        #  refreshing the subroutines
        ecosystem.config.update_hardware(test_data.light_uid, groups=["grow_light"])
        ecosystem.config.set_climate_parameter(
            "light", day=250_000, night=0, hysteresis=10_000,
            linked_actuators={"increase": "grow_light", "decrease": None},
        )
        await ecosystem.refresh()

        assert light_subroutine._actuator_group == "grow_light"
        assert light_subroutine.actuator_handler.active
        # The previous group has no hardware anymore: its handler is released
        #  by Light, even if it was on, then unmounted by the hub
        assert not light_handler.active
        assert light_handler.status is False
        assert "light" not in ecosystem.actuator_hub.actuator_handlers

        await light_subroutine.stop()
        light_subroutine.disable()
