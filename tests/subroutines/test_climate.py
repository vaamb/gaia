from typing import cast

import pytest

import gaia_validators as gv
from gaia_validators import EMPTY

from gaia import Ecosystem
from gaia.actuator_handler import Direction
from gaia.subroutines.sensors import Sensors
from gaia.subroutines.climate import Climate

from tests import data as test_data
from tests.utils import with_config


hardware_dict = {
    test_data.sensor_uid: test_data.sensor_info,  # DHT22 for temperature and humidity measures
    test_data.heater_uid: test_data.heater_info,
    test_data.humidifier_uid: test_data.humidifier_info,
    test_data.ws_dimmer_uid: test_data.ws_dimmer_info,  # dehumidifier
}


@pytest.mark.asyncio
@with_config(hardware=hardware_dict, climate=test_data.climate_cfg)
class TestClimateSubroutine:
    async def test_manageable(self, ecosystem: Ecosystem, climate_subroutine: Climate):
        # Save config
        climate_config = ecosystem.config.climate

        assert climate_subroutine.manageable

        # Make sure sensors subroutine is required
        await climate_subroutine.ecosystem.stop_subroutine("sensors")
        assert not climate_subroutine.manageable

        await climate_subroutine.ecosystem.start_subroutine("sensors")
        assert climate_subroutine.manageable

        # Make sure a climate parameter is needed
        ecosystem.config.environment["climate"] = {}
        assert not climate_subroutine.manageable

        climate_subroutine.ecosystem.config.set_climate_parameter(
            parameter="temperature", day=25, night=20, hysteresis=2)
        assert climate_subroutine.manageable

        # Make sure a regulator is needed
        climate_subroutine.ecosystem.config.delete_hardware(test_data.heater_uid)
        await ecosystem.refresh_hardware()
        assert not climate_subroutine.manageable

        # Restore config
        ecosystem.config.environment["climate"] = climate_config

    async def test_hardware_needed(self, climate_subroutine: Climate):
        uids = climate_subroutine.hardware.keys()
        assert uids == {
            test_data.heater_uid,
            test_data.humidifier_uid,
            test_data.ws_dimmer_uid,
        }

    async def test_expected_actuators(self, climate_subroutine: Climate):
        expected_actuators = climate_subroutine.compute_expected_actuators()
        assert expected_actuators == {
            # Default actuator
            ("temperature", "increase"): "heater",
            ("humidity", "decrease"): "dehumidifier",
            # Overridden actuator
            ("humidity", "increase"): "fogger",
        }

    async def test_non_actuator_in_actuator_group(
            self,
            ecosystem: Ecosystem,
            climate_subroutine: Climate,
    ):
        # A sensor in the "cooler" group does not make the group available
        ecosystem.config.update_hardware(test_data.sensor_uid, groups=["cooler"])
        await ecosystem.refresh_hardware()

        assert test_data.sensor_uid not in climate_subroutine.hardware
        assert ("temperature", "decrease") not in climate_subroutine.compute_expected_actuators()

    async def test_turn_actuator(self, climate_subroutine: Climate):
        valid_actuator_group: str = cast(str, gv.HardwareType.heater.name)
        invalid_actuator_group: str = cast(str, gv.HardwareType.cooler.name)

        with pytest.raises(RuntimeError, match=r"Climate subroutine is not started"):
            await climate_subroutine.turn_climate_actuator(valid_actuator_group, gv.ActuatorModePayload.on)

        climate_subroutine.enable()
        await climate_subroutine.start()
        handler = climate_subroutine.ecosystem.actuator_hub.get_handler(valid_actuator_group)
        async with handler.update_status_transaction(allow_inactive=True):
            await handler.acquire()

        await climate_subroutine.turn_climate_actuator(valid_actuator_group, gv.ActuatorModePayload.on)
        await climate_subroutine.turn_climate_actuator(valid_actuator_group, gv.ActuatorModePayload.off)
        await climate_subroutine.turn_climate_actuator(valid_actuator_group, gv.ActuatorModePayload.automatic)

        with pytest.raises(ValueError, match=r"Actuator group 'cooler' is not mounted."):
            await climate_subroutine.turn_climate_actuator(invalid_actuator_group, gv.ActuatorModePayload.on)

        with pytest.raises(ValueError, match=r"Actuator group 'cooler' is not mounted."):
            await climate_subroutine.turn_climate_actuator(invalid_actuator_group, gv.ActuatorModePayload.off)

        with pytest.raises(ValueError):
            await climate_subroutine.turn_climate_actuator(
                "WrongHardwareType", gv.ActuatorModePayload.automatic)

        with pytest.raises(ValueError):
            await climate_subroutine.turn_climate_actuator(valid_actuator_group, "WrongMode")

        async with handler.update_status_transaction(allow_inactive=True):
            await handler.release()

    async def test_pid_reset_on_mode_change(self, climate_subroutine: Climate):
        climate_subroutine.enable()
        await climate_subroutine.start()
        pid = climate_subroutine.pids["temperature"]

        # No mode change: the PID keeps its history
        pid.update_pid(pid.target - 10.0)
        last_output = pid.last_output
        assert last_output != 0.0
        climate_subroutine._reset_pids_on_mode_change()
        assert pid.last_output == last_output

        # The heater is driven manually: its PID history is dropped ...
        await climate_subroutine.turn_climate_actuator("heater", gv.ActuatorModePayload.on)
        climate_subroutine._reset_pids_on_mode_change()
        assert pid.last_output == 0.0

        # ... and again when it goes back to automatic
        pid.update_pid(pid.target - 10.0)
        assert pid.last_output != 0.0
        await climate_subroutine.turn_climate_actuator("heater", gv.ActuatorModePayload.automatic)
        climate_subroutine._reset_pids_on_mode_change()
        assert pid.last_output == 0.0

    async def test_stop_during_hold(self, climate_subroutine: Climate):
        climate_subroutine.enable()
        await climate_subroutine.start()
        handler = climate_subroutine.get_actuator_handler("heater")
        # Another subroutine holds the heater, on, while Climate wants it on too
        async with handler.update_status_transaction():
            await handler.acquire()
            await handler.set_automatic_target(True, 50.0)
            await handler.turn_to(gv.ActuatorModePayload.on)

        await climate_subroutine.stop()
        assert handler.active
        assert handler.status is True

        # Climate is gone: its last target should not be applied when the hold ends
        async with handler.update_status_transaction():
            await handler.turn_to(gv.ActuatorModePayload.automatic)
        assert handler.status is False

        async with handler.update_status_transaction():
            await handler.release()

    async def test_regulated_parameters(self, climate_subroutine: Climate):
        parameters = climate_subroutine.regulated_parameters
        assert parameters == []

        # Computing manageable updates the regulated parameters but when not started
        #  it should still return an empty list
        assert climate_subroutine.manageable
        parameters = climate_subroutine.regulated_parameters
        assert parameters == []

        climate_subroutine.enable()
        await climate_subroutine.start()
        parameters = climate_subroutine.regulated_parameters
        assert set(parameters) == {"temperature", "humidity"}  # depends on hardware available

    async def test_safe_stop_from_sensors(
            self,
            climate_subroutine: Climate,
            sensors_subroutine: Sensors,
    ):
        assert sensors_subroutine.enabled
        assert sensors_subroutine.started

        climate_subroutine.enable()
        await climate_subroutine.start()

        assert climate_subroutine.enabled
        assert climate_subroutine.started

        await sensors_subroutine.stop()

        assert climate_subroutine.enabled
        assert not climate_subroutine.started
        assert not climate_subroutine.manageable

    async def test_get_measure_for_parameter(self, climate_subroutine: Climate):
        measure = climate_subroutine._get_measure_for_parameter("temperature")
        assert measure == "temperature"

        measure = climate_subroutine._get_measure_for_parameter("humidity")
        assert measure == "absolute_humidity"

    async def test_update_pid_targets_its_own_parameter(
            self,
            climate_subroutine: Climate,
            monkeypatch: pytest.MonkeyPatch,
    ):
        config = climate_subroutine.config
        # `light` is not a regulated climate parameter, so it is not configured here.
        # `get_scaled_climate_target` silently falls back on its default config for it,
        #  meaning that a `_update_pid` looking up the wrong parameter would not raise
        #  but would feed the PIDs the default light targets and saturate them.
        assert not config.has_climate_parameter("light")
        default_light_target = config.get_scaled_climate_target("light")

        climate_subroutine.enable()
        await climate_subroutine.start()

        sensors_average = {"temperature": 25.0, "absolute_humidity": 10.0}
        parameters = (
            ("temperature", test_data.temperature_cfg),
            ("humidity", test_data.humidity_cfg),
        )

        for is_day, period in ((True, "day"), (False, "night")):
            monkeypatch.setattr(config, "is_day", lambda now=None, rv=is_day: rv)

            for parameter, climate_cfg in parameters:
                climate_subroutine._update_pid(parameter, sensors_average)

                pid = climate_subroutine.pids[parameter]
                assert pid.target == climate_cfg[period]
                assert pid.hysteresis == climate_cfg["hysteresis"]
                assert pid.target != getattr(default_light_target, period)

    async def test_refresh_follows_climate_config(
            self,
            ecosystem: Ecosystem,
            climate_subroutine: Climate,
            sensors_subroutine: Sensors,
            caplog: pytest.LogCaptureFixture,
    ):
        """PIDs and actuator handlers follow the parameters regulated at refresh."""
        config = ecosystem.config
        # Save config
        climate_config = {**config.climate}

        await sensors_subroutine.routine()
        climate_subroutine.enable()
        await climate_subroutine.start()
        assert set(climate_subroutine.pids) == {"temperature", "humidity"}

        # A parameter that is not regulated any more loses its PID and its handlers
        config.delete_climate_parameter("humidity")
        await climate_subroutine.refresh()

        assert set(climate_subroutine.pids) == {"temperature"}
        assert set(climate_subroutine._active_directions) == {
            ("temperature", "increase"),
        }

        # Swapping the regulated parameter in a single refresh: the new parameter
        #  gets its PID before its handlers are mounted, as mounting a handler
        #  resets its PID's directions
        config.delete_climate_parameter("temperature")
        config.set_climate_parameter("humidity", **test_data.humidity_cfg)
        await climate_subroutine.refresh()

        assert set(climate_subroutine.pids) == {"humidity"}
        assert set(climate_subroutine._active_directions) == {
            ("humidity", "decrease"),
            ("humidity", "increase"),
        }
        humidity_pid = climate_subroutine.pids["humidity"]
        assert humidity_pid.direction == Direction.increase | Direction.decrease

        # A newly regulated parameter is added next to the existing one
        config.set_climate_parameter("temperature", **test_data.temperature_cfg)
        await climate_subroutine.refresh()

        assert set(climate_subroutine.pids) == {"temperature", "humidity"}
        assert set(climate_subroutine._active_directions) == {
            ("temperature", "increase"),
            ("humidity", "decrease"),
            ("humidity", "increase"),
        }

        # The routine runs with what was mounted by the refreshes
        caplog.clear()
        await climate_subroutine.routine()
        assert "Encountered an error" not in caplog.text

        # Restore config
        config.environment["climate"] = climate_config

    async def test_routine(self, climate_subroutine: Climate, sensors_subroutine: Sensors):
        # Sensors data are required ...
        await sensors_subroutine.routine()
        assert sensors_subroutine.sensors_data is not EMPTY

        # Enable the subroutine
        climate_subroutine.enable()

        await climate_subroutine.start()

        assert set(climate_subroutine.regulated_parameters) == {
            "temperature", "humidity",
        }

        assert set(climate_subroutine._active_directions) == {
            ("temperature", "increase"),  # "heater"
            ("humidity", "decrease"),  # "dehumidifier"
            ("humidity", "increase"),  # "fogger"
        }

        assert set(climate_subroutine.pids) == {"temperature", "humidity"}
        actuator_handlers = [
            climate_subroutine.get_actuator_handler(actuator_group)
            for actuator_group in climate_subroutine._active_directions.values()
        ]
        assert all(handler.active for handler in actuator_handlers)

        await climate_subroutine.routine()

        await climate_subroutine.refresh()

        await climate_subroutine.stop()

        # Stopping should deactivate the actuator handlers it activated
        assert not climate_subroutine._active_directions
        assert not any(handler.active for handler in actuator_handlers)

        # Disable the subroutine
        climate_subroutine.disable()

    async def test_refresh_relinked_group(
            self,
            ecosystem: Ecosystem,
            climate_subroutine: Climate,
            sensors_subroutine: Sensors,
    ):
        config = ecosystem.config
        # Save config
        climate_config = {**config.climate}

        await sensors_subroutine.routine()
        climate_subroutine.enable()
        await climate_subroutine.start()
        assert climate_subroutine._active_directions[("temperature", "increase")] == "heater"
        heater_handler = climate_subroutine.get_actuator_handler("heater")
        assert heater_handler.active

        # Move the heater to a new group. The handler only exists once the
        #  hardware has been refreshed. Mount it before refreshing the subroutines
        config.update_hardware(test_data.heater_uid, groups=["warmer"])
        config.set_climate_parameter(
            "temperature",
            **{
                **test_data.temperature_cfg,
                "linked_actuator_group_decrease": None,
                "linked_actuator_group_increase": "warmer",
            },
        )
        await ecosystem.refresh()

        assert climate_subroutine._active_directions[("temperature", "increase")] == "warmer"
        warmer_handler = climate_subroutine.get_actuator_handler("warmer")
        assert warmer_handler.active
        # The previous group has no hardware anymore, its handler has been released
        #  by Climate and then unmounted by the hub
        assert not heater_handler.active
        assert "heater" not in ecosystem.actuator_hub.actuator_handlers

        # Delete "temperature". Stopping should not need its config
        config.delete_climate_parameter("temperature")
        await climate_subroutine.stop()

        assert not climate_subroutine._active_directions
        assert not warmer_handler.active

        climate_subroutine.disable()
        # Restore config
        config.environment["climate"] = climate_config
