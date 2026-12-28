from asyncio import sleep
from copy import deepcopy
from math import isclose
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import random
import re

import pytest

import gaia_validators as gv
from gaia_validators.utils import get_sun_times

from gaia.config import ConfigType, EcosystemConfig, EngineConfig
from gaia.config.helpers import dump_json, dump_yaml, load_json, load_yaml, to_dt
from gaia.config.models import ConfigValidationError
from gaia.exceptions import HardwareNotFound, PlantNotFound, UndefinedParameter
from gaia.subroutines import subroutine_names
from gaia.utils import get_yaml

import tests.data as test_data
from tests.utils import with_config


hardware_dict = {
    test_data.sensor_uid: test_data.sensor_info,
    test_data.humidifier_uid: test_data.humidifier_info,
    test_data.ws_dimmer_uid: test_data.ws_dimmer_info,
}


# ---------------------------------------------------------------------------
#   Test the config files dump
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("dump, load", [(dump_json, load_json), (dump_yaml, load_yaml)])
class TestDumpFile:
    old = {"old": "config"}
    new = {"new": "config", "values": [1, 2, 3]}

    async def test_create(self, tmp_path: Path, dump, load):
        path = tmp_path / "config"
        await dump(self.new, path)
        assert await load(path) == self.new
        assert [*tmp_path.iterdir()] == [path]  # No temporary file left

    async def test_replace(self, tmp_path: Path, dump, load):
        path = tmp_path / "config"
        await dump(self.old, path)
        path.chmod(0o600)
        await dump(self.new, path)
        assert await load(path) == self.new
        assert path.stat().st_mode & 0o777 == 0o600
        assert [*tmp_path.iterdir()] == [path]

    async def test_replace_symlink_target(self, tmp_path: Path, dump, load):
        target = tmp_path / "target"
        await dump(self.old, target)
        link = tmp_path / "link"
        link.symlink_to(target)
        await dump(self.new, link)
        assert link.is_symlink()
        assert await load(target) == self.new

    async def test_failure_serialization(self, tmp_path: Path, dump, load):
        path = tmp_path / "config"
        await dump(self.old, path)
        with pytest.raises(Exception):
            await dump({"valid": 1, "invalid": object()}, path)
        assert await load(path) == self.old
        assert [*tmp_path.iterdir()] == [path]
        # A failed dump used to make all the following yaml ones write an empty file
        await dump(self.new, path)
        assert await load(path) == self.new

    async def test_failure_write(
            self,
            tmp_path: Path,
            monkeypatch: pytest.MonkeyPatch,
            dump,
            load,
    ):
        def full_disk(_fd: int) -> None:
            raise OSError("No space left on device")

        path = tmp_path / "config"
        await dump(self.old, path)
        monkeypatch.setattr(os, "fsync", full_disk)
        with pytest.raises(OSError, match="No space left"):
            await dump(self.new, path)
        assert await load(path) == self.old
        assert [*tmp_path.iterdir()] == [path]


# ---------------------------------------------------------------------------
#   Test EngineConfig
# ---------------------------------------------------------------------------
class TestEngineConfig:
    def test_singleton(self, engine_config: EngineConfig):
        assert engine_config is EngineConfig()

    def test_initialization(self, engine_config: EngineConfig):
        for cfg_type in ConfigType:
            cfg_path = engine_config.get_file_path(cfg_type)
            assert cfg_path.exists()
            assert cfg_path.is_file()

    def test_ecosystem_config_creation_update_deletion(self, engine_config: EngineConfig):
        engine_config.create_ecosystem("Already fading away")
        engine_config.update_ecosystem_base_info("Already fading away", status=True)
        engine_config.delete_ecosystem("Already fading away")
        with pytest.raises(ValueError):
            engine_config.delete_ecosystem("Already fading away")

    @pytest.mark.asyncio
    @with_config(climate=test_data.climate_cfg, weather=test_data.weather_cfg)
    async def test_save_and_load(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
    ):
        ecosystems_cfg = engine_config.ecosystems_config
        private_config = engine_config.private_config
        for cfg_type in ConfigType:
            await engine_config.save(cfg_type)
            await engine_config.load(cfg_type)
        assert engine_config.ecosystems_config == ecosystems_cfg
        assert engine_config.private_config == private_config

    @pytest.mark.asyncio
    @with_config(climate={"wind": test_data.wind_cfg}, weather={"rain": test_data.rain_cfg})
    async def test_save_default_actuator_groups(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
    ):
        ecosystem_config.climate["wind"]["linked_actuator_group_increase"] = None
        ecosystem_config.weather["rain"]["linked_actuator_group"] = gv.DEFAULT
        await engine_config.save(ConfigType.ecosystems)

        # `gv.DEFAULT` is left out of the file, while `None` (no actuator) is
        #  written, so the two can't be confused once read back
        with open(engine_config.get_file_path(ConfigType.ecosystems)) as file:
            raw = get_yaml().load(file)
        environment = raw[test_data.ecosystem_uid]["environment"]
        wind = environment["climate"]["wind"]
        assert "linked_actuator_group_decrease" not in wind
        assert wind["linked_actuator_group_increase"] is None
        assert "linked_actuator_group" not in environment["weather"]["rain"]

        await engine_config.load(ConfigType.ecosystems)
        environment = engine_config.ecosystems_config_dict[test_data.ecosystem_uid]["environment"]
        wind = environment["climate"]["wind"]
        assert wind["linked_actuator_group_decrease"] is gv.DEFAULT
        assert wind["linked_actuator_group_increase"] is None
        assert environment["weather"]["rain"]["linked_actuator_group"] is gv.DEFAULT

    @pytest.mark.asyncio
    async def test_load_legacy_actuator_groups(self, engine_config: EngineConfig):
        ecosystem_info = deepcopy(test_data.get_ecosystem_info(
            climate_dict={
                "temperature": test_data.temperature_cfg,
                "wind": test_data.wind_cfg,
            },
            weather_dict={"rain": test_data.rain_cfg},
        ))
        environment = ecosystem_info[test_data.ecosystem_uid]["environment"]
        # Climate used a `linked_actuators` couple ...
        temperature = environment["climate"]["temperature"]
        del temperature["linked_actuator_group_decrease"]
        del temperature["linked_actuator_group_increase"]
        temperature["linked_actuators"] = {"increase": "heater", "decrease": None}
        # ... and weather a `linked_actuator`, where `None` meant "the default group"
        environment["weather"]["rain"]["linked_actuator"] = None
        del environment["weather"]["rain"]["linked_actuator_group"]
        # A `gv.DEFAULT` left in a dict dumped as is is written as a token
        assert environment["climate"]["wind"]["linked_actuator_group_increase"] is gv.DEFAULT
        with open(engine_config.get_file_path(ConfigType.ecosystems), "w") as file:
            get_yaml().dump(ecosystem_info, file)
        with open(engine_config.get_file_path(ConfigType.ecosystems)) as file:
            assert "linked_actuator_group_increase: <DEFAULT>" in file.read()

        await engine_config.load(ConfigType.ecosystems)

        # Legacy keys are flattened ...
        environment = engine_config.ecosystems_config_dict[test_data.ecosystem_uid]["environment"]
        temperature = environment["climate"]["temperature"]
        assert "linked_actuators" not in temperature
        assert temperature["linked_actuator_group_decrease"] is None
        assert temperature["linked_actuator_group_increase"] == "heater"
        rain = environment["weather"]["rain"]
        assert "linked_actuator" not in rain
        assert rain["linked_actuator_group"] is gv.DEFAULT
        # ... and the token is read back as `gv.DEFAULT`
        assert environment["climate"]["wind"]["linked_actuator_group_increase"] is gv.DEFAULT

    def test_refresh_suntimes(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
            caplog: pytest.LogCaptureFixture,
    ):
        assert engine_config.home_sun_times is None
        ecosystem_config.nycthemeral_cycle["lighting"] = gv.LightMethod.elongate
        engine_config.home_coordinates = (0, 0)
        engine_config.refresh_sun_times()
        assert "have been refreshed" in caplog.text
        assert engine_config.home_sun_times is not None

    def test_status(self, engine_config: EngineConfig, ecosystem_config: EcosystemConfig):
        assert engine_config.ecosystems_name == [test_data.ecosystem_name]
        assert engine_config.get_ecosystems_expected_to_run() == set()
        ecosystem_config.status = True
        assert engine_config.get_ecosystems_expected_to_run() == {ecosystem_config.uid}

    def test_get_IDs(self, engine_config: EngineConfig, ecosystem_config: EcosystemConfig):
        assert engine_config.get_IDs(test_data.ecosystem_name).uid == ecosystem_config.uid
        assert engine_config.get_IDs(test_data.ecosystem_name).name == ecosystem_config.name
        with pytest.raises(ValueError):
            engine_config.get_IDs("not in config")

    def test_home(self, engine_config: EngineConfig):
        with pytest.raises(UndefinedParameter):
            engine_config.home_coordinates
        engine_config.home_coordinates = (4, 2)
        assert engine_config.home_coordinates.latitude == 4.0
        assert engine_config.home_coordinates.longitude == 2.0

    def test_place_management(self, engine_config: EngineConfig):
        # get_place returns None for unknown place
        assert engine_config.get_place("nowhere") is None

        # set_place creates a new entry
        engine_config.set_place("lab", (10.0, 20.0))
        coords = engine_config.get_place("lab")
        assert coords is not None
        assert coords.latitude == 10.0
        assert coords.longitude == 20.0

        # update_place changes values
        engine_config.update_place("lab", (11.0, 21.0))
        assert engine_config.get_place("lab").latitude == 11.0

        # update_place raises UndefinedParameter for unknown place
        with pytest.raises(UndefinedParameter):
            engine_config.update_place("unknown", (0.0, 0.0))

        # delete_place removes the entry
        engine_config.delete_place("lab")
        assert engine_config.get_place("lab") is None


@pytest.mark.asyncio
class TestWatchdog:
    async def test_config_files_watchdog(
            self,
            engine_config: EngineConfig,
            caplog: pytest.LogCaptureFixture,
    ):
        yaml = get_yaml()

        # Start watchdog and make sure it can only be started once
        engine_config.watchdog.start()
        assert "Starting the configuration files watchdog" in caplog.text
        with pytest.raises(RuntimeError):
            engine_config.watchdog.start()

        # Test watchdog for ecosystems cfg
        engine_config.create_ecosystem("Already fading away")
        with open(engine_config.gaia_dir / ConfigType.ecosystems.value, "w") as cfg:
            yaml.dump(engine_config.ecosystems_config_dict, cfg)
        await sleep(0.15)  # Allow to check at least once if files changed. Rem: watcher period set to 0.10 sec
        assert "Change in ecosystems configuration file detected" in caplog.text

        # Test watchdog for private cfg
        engine_config.set_place(place="Nowhere", coordinates=(0.0, 0.0))
        with open(engine_config.gaia_dir / ConfigType.private.value, "w") as cfg:
            yaml.dump(engine_config.private_config, cfg)
        await sleep(0.15)  # Allow to check at least once if files changed. Rem: watcher period set to 0.10 sec
        assert "Change in private configuration file detected" in caplog.text

        # Stop watchdog and make sure it can only be stopped once
        engine_config.watchdog.stop()
        assert "Stopping the configuration files watchdog" in caplog.text
        with pytest.raises(RuntimeError):
            engine_config.watchdog.stop()

        # Restore config files
        ecosystem_info = test_data.get_ecosystem_info()
        with open(engine_config.gaia_dir / ConfigType.ecosystems.value, "w") as cfg:
            yaml.dump(ecosystem_info, cfg)
        with open(engine_config.gaia_dir / ConfigType.private.value, "w") as cfg:
            yaml.dump({}, cfg)


# ---------------------------------------------------------------------------
#   Test EcosystemConfig
# ---------------------------------------------------------------------------
class TestEcosystemConfigGeneral:
    def test_singleton(self, ecosystem_config: EcosystemConfig):
        assert ecosystem_config is EcosystemConfig(test_data.ecosystem_name)

    def test_dict(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
    ):
        assert ecosystem_config.general.__dict__ is engine_config.__dict__
        assert (
            ecosystem_config._config_dict
            is engine_config.ecosystems_config_dict[ecosystem_config.uid]
        )

    def test_name(self, ecosystem_config: EcosystemConfig):
        assert ecosystem_config.name == test_data.ecosystem_name
        ecosystem_config.name = "name"
        assert ecosystem_config.name == "name"

    def test_status(self, ecosystem_config: EcosystemConfig):
        assert ecosystem_config.status is False
        ecosystem_config.status = True
        assert ecosystem_config.status is True

    def test_managed_subroutines(self, ecosystem_config: EcosystemConfig):
        assert not ecosystem_config.get_subroutines_enabled()

        for management in gv.ManagementFlags:
            ecosystem_config.set_management(management, True)
            assert ecosystem_config.get_management(management)

        managed_subroutines = ecosystem_config.get_subroutines_enabled()
        managed_subroutines.sort()
        subroutines_list = subroutine_names.copy()
        subroutines_list.sort()
        assert managed_subroutines == subroutines_list


@pytest.mark.asyncio
class TestEcosystemConfigGeneralEnvironment:
    async def test_chaos(
            self,
            ecosystem_config: EcosystemConfig,
            caplog: pytest.LogCaptureFixture,
    ):
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        today = today.astimezone()

        assert ecosystem_config.chaos_config == gv.ChaosConfig()

        with pytest.raises(ValueError):
            ecosystem_config.set_chaos_config(wrong="value")

        intensity = 0.2
        max_intensity = intensity + 1
        duration = 2
        parameters = {"frequency": 1, "duration": duration, "intensity": intensity}
        ecosystem_config.set_chaos_config(**parameters)
        assert ecosystem_config.chaos_config == gv.ChaosConfig(**parameters)

        # By default, the newly created cfg has empty chaos time window
        chaos_time_window = ecosystem_config.chaos_time_window
        assert chaos_time_window["beginning"] is None
        assert chaos_time_window["end"] is None
        assert ecosystem_config.get_chaos_factor() == 1.0

        # Update the time window. It will automatically update as the frequency is 1
        chaos_memory = ecosystem_config.general.get_chaos_memory(ecosystem_config.uid)
        chaos_memory["last_update"] = date(2000, 1, 1)  # Allow to update
        await ecosystem_config.update_chaos_time_window()
        chaos_time_window = ecosystem_config.chaos_time_window
        assert chaos_time_window["beginning"] == today
        assert chaos_time_window["end"] == today + timedelta(days=duration, seconds=-1)

        await ecosystem_config.update_chaos_time_window()

        assert "Chaos time window is already up to date." in caplog.text

        chaos_factor = ecosystem_config.get_chaos_factor(today + timedelta(days=1))
        # chaos_factor should be at its maximum
        assert isclose(chaos_factor, max_intensity, abs_tol=0.01)

    async def test_chaos_daily_update(
            self,
            ecosystem_config: EcosystemConfig,
            monkeypatch: pytest.MonkeyPatch,
    ):
        # The daily update must refresh `last_update` even when it leaves the
        #  time window unchanged, otherwise the time window is seen as outdated
        uid = ecosystem_config.uid

        async def update_from_yesterday() -> gv.TimeWindow:
            chaos_memory = ecosystem_config.general.get_chaos_memory(uid)
            chaos_memory["last_update"] = date.today() - timedelta(days=1)
            await ecosystem_config.update_chaos_time_window()
            chaos_memory = ecosystem_config.general.get_chaos_memory(uid)
            assert chaos_memory["last_update"] == date.today()
            # Would raise `OutdatedData` if `last_update` was not refreshed
            return ecosystem_config.chaos_parameters.time_window

        # No chaos configured
        assert ecosystem_config.chaos_config.frequency == 0
        time_window = await update_from_yesterday()
        assert time_window.beginning is None

        # Chaos configured, but the dice roll fails
        ecosystem_config.set_chaos_config(frequency=10, duration=2, intensity=0.2)
        monkeypatch.setattr(random, "randint", lambda a, b: 2)
        time_window = await update_from_yesterday()
        assert time_window.beginning is None

        # The dice roll succeeds and a chaos time window starts ...
        monkeypatch.setattr(random, "randint", lambda a, b: 1)
        time_window = await update_from_yesterday()
        assert time_window.beginning is not None
        # ... and is kept unchanged the next day
        assert await update_from_yesterday() == time_window

    async def test_light_method(self, ecosystem_config: EcosystemConfig):
        # By default, the computed lighting method should be "fixed"
        assert ecosystem_config._compute_lighting_method() == gv.LightingMethod.fixed
        assert ecosystem_config.lighting_method is test_data.lighting_method

        # Lighting method cannot be set to elongate without home coordinates
        with pytest.raises(ValueError, match="coordinates of 'home' are not provided"):
            await ecosystem_config.set_lighting_method(gv.LightMethod.elongate)

        ecosystem_config.general.set_place("home", (0, 0))
        # Lighting method shouldn't change just by providing home coordinates
        assert ecosystem_config._compute_lighting_method() == gv.LightingMethod.fixed

        await ecosystem_config.set_lighting_method(gv.LightMethod.elongate)
        assert ecosystem_config._compute_lighting_method() == gv.LightingMethod.elongate

        # When the home place is not available anymore, we should fall back to "fixed"
        ecosystem_config.general.delete_place("home")
        assert ecosystem_config._compute_lighting_method() == gv.LightingMethod.fixed

        # Going back to the fixed method should always work
        await ecosystem_config.set_lighting_method(gv.LightMethod.fixed)
        assert ecosystem_config._compute_lighting_method() == gv.LightingMethod.fixed

    async def test_nycthemeral_span_method(self, ecosystem_config: EcosystemConfig):
        assert ecosystem_config.nycthemeral_span_hours == gv.NycthemeralSpanConfig()

        # By default, the computed span method should be "fixed"
        assert ecosystem_config._compute_nycthemeral_span_method() == gv.NycthemeralSpanMethod.fixed

        # Span method cannot be set to mimic without a valid target ...
        with pytest.raises(
                ConfigValidationError,
                match="no target is specified in the ecosystems configuration file"
        ):
            await ecosystem_config.set_nycthemeral_span_method(gv.NycthemeralSpanMethod.mimic)

        # ... and valid targets need to be set
        with pytest.raises(ValueError, match="The place targeted must first be set"):
            await ecosystem_config.set_nycthemeral_span_target("a_real_place")

        ecosystem_config.general.set_place("a_real_place", (42.618, 21.1415))
        await ecosystem_config.set_nycthemeral_span_target("a_real_place")

        # Span method shouldn't change just by providing a target with valid coordinates
        assert ecosystem_config._compute_nycthemeral_span_method() == gv.NycthemeralSpanMethod.fixed

        await ecosystem_config.set_nycthemeral_span_method(gv.NycthemeralSpanMethod.mimic)
        assert ecosystem_config._compute_nycthemeral_span_method() == gv.NycthemeralSpanMethod.mimic

        # When the targeted place is not available anymore, we should fall back to "fixed"
        ecosystem_config.general.delete_place("a_real_place")
        assert ecosystem_config._compute_nycthemeral_span_method() == gv.NycthemeralSpanMethod.fixed

        # Going back to the fixed method should always work
        await ecosystem_config.set_nycthemeral_span_method(gv.NycthemeralSpanMethod.fixed)
        assert ecosystem_config._compute_nycthemeral_span_method() == gv.NycthemeralSpanMethod.fixed

    @pytest.mark.parametrize("with_home", [True, False], ids=["home", "no_home"])
    async def test_nycthemeral_span_mimics_day_length(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
            with_home: bool,
    ):
        # Whatever the time zone the tests are run in, the sun rises in the
        #  evening and sets in the morning, local time, in one of these places
        antipodes = {"Sydney": (-33.9, 151.2), "Honolulu": (21.3, -157.9)}
        if with_home:
            # A "home" close to the meridian of the time zone the tests run in
            engine_config.home_coordinates = (50.85, engine_config.local_longitude + 5.0)

        for place, coordinates in antipodes.items():
            engine_config.set_place(place, coordinates)
            await ecosystem_config.set_nycthemeral_span_target(place)
            await ecosystem_config.set_nycthemeral_span_method(gv.NycthemeralSpanMethod.mimic)
            span = ecosystem_config.nycthemeral_span_hours

            # The day is brought to local hours ...
            assert span.day < time(12) < span.night
            # ... and lasts as long as the one of the place mimicked (the sun does
            #  not rise at the same instant in both, hence the tolerance)
            sun_times = get_sun_times(gv.Coordinates(*coordinates))
            day_length = (to_dt(sun_times.sunset) - to_dt(sun_times.sunrise)) % timedelta(days=1)
            assert abs((to_dt(span.night) - to_dt(span.day)) - day_length) < timedelta(minutes=5)

    @pytest.mark.parametrize("latitude", [80.0, 70.0], ids=["no_twilight", "civil_twilight"])
    async def test_lighting_during_polar_night(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
            monkeypatch: pytest.MonkeyPatch,
            latitude: float,
    ):
        # Compute the sun times as if we were at the winter solstice
        class WinterSolstice(date):
            @classmethod
            def today(cls):
                return cls(2018, 12, 21)

        monkeypatch.setattr("gaia.config.engine_config.date", WinterSolstice)
        monkeypatch.setattr(
            "gaia.config.engine_config.get_sun_times",
            lambda coordinates: get_sun_times(coordinates, WinterSolstice.today()),
        )
        # A "home" on the meridian of the time zone the tests run in
        coordinates = gv.Coordinates(latitude, engine_config.local_longitude)
        engine_config.home_coordinates = coordinates
        engine_config.set_place("a_real_place", coordinates)
        assert get_sun_times(coordinates, WinterSolstice.today()).sunrise is None

        # The sun never rises: the lights should be on for the whole day wanted
        await ecosystem_config.set_nycthemeral_span_hours({"day": "8h00", "night": "20h00"})
        await ecosystem_config.set_lighting_method(gv.LightingMethod.elongate)
        assert ecosystem_config.lighting_method == gv.LightingMethod.elongate
        for hour in range(24):
            assert ecosystem_config.is_lighting_needed(time(hour, 30)) is (8 <= hour < 20)

        # A place mimicked during its polar night has no day
        await ecosystem_config.set_nycthemeral_span_target("a_real_place")
        await ecosystem_config.set_nycthemeral_span_method(gv.NycthemeralSpanMethod.mimic)
        for hour in range(24):
            assert not ecosystem_config.is_day(time(hour))

    async def test_sun_times_follow_coordinates(self, engine_config: EngineConfig):
        engine_config.home_coordinates = (50.85, 4.35)
        engine_config.set_place("a_real_place", (-33.9, 151.2))
        first = engine_config.get_sun_times("a_real_place")

        # Moving the place to another latitude changes its day length
        engine_config.update_place("a_real_place", (21.3, 151.2))
        second = engine_config.get_sun_times("a_real_place")
        assert second["sunrise"] != first["sunrise"]

        # Moving "home" shifts the local solar noon
        engine_config.home_coordinates = (50.85, 21.0)
        third = engine_config.get_sun_times("a_real_place")
        assert third["solar_noon"] != second["solar_noon"]

        assert engine_config.get_sun_times("not_a_place") is None

    async def test_nycthemeral_span_hours(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(ValueError, match="Invalid time parameters provided"):
            await ecosystem_config.set_nycthemeral_span_hours({"wrong": "value"})

        await ecosystem_config.set_nycthemeral_span_hours({"day": "4h21", "night": "22h00"})
        assert ecosystem_config.nycthemeral_span_hours.day == time(4, 21)
        assert ecosystem_config.nycthemeral_span_hours.night == time(22, 00)

    async def test_nycthemeral_setters_without_refresh(
            self,
            engine_config: EngineConfig,
            ecosystem_config: EcosystemConfig,
    ):
        # `refresh=False` only postpones the computation, the values cached
        #  before the change should not be returned
        engine_config.home_coordinates = (0, 0)
        engine_config.set_place("a_real_place", (42, 0))
        await ecosystem_config.set_nycthemeral_span_target("a_real_place")
        assert ecosystem_config.nycthemeral_span_hours.day == time(8, 00)
        assert ecosystem_config.nycthemeral_span_method == gv.NycthemeralSpanMethod.fixed
        assert ecosystem_config.lighting_method == gv.LightingMethod.fixed

        await ecosystem_config.set_nycthemeral_span_hours(
            {"day": "4h21", "night": "22h00"}, refresh=False)
        assert ecosystem_config.nycthemeral_span_hours.day == time(4, 21)
        assert ecosystem_config.lighting_hours.morning_start == time(4, 21)

        await ecosystem_config.set_lighting_method(
            gv.LightingMethod.elongate, refresh=False)
        assert ecosystem_config.lighting_method == gv.LightingMethod.elongate

        await ecosystem_config.set_nycthemeral_span_method(
            gv.NycthemeralSpanMethod.mimic, refresh=False)
        assert ecosystem_config.nycthemeral_span_method == gv.NycthemeralSpanMethod.mimic

    async def test_nycthemeral_cycle(self, ecosystem_config: EcosystemConfig):
        await ecosystem_config.set_nycthemeral_cycle(
            span="fixed", lighting="fixed", target=None, day="8h42", night="21h00")
        assert ecosystem_config.nycthemeral_span_method == gv.NycthemeralSpanMethod.fixed
        assert ecosystem_config.lighting_method == gv.LightMethod.fixed
        assert ecosystem_config.nycthemeral_span_target is None
        assert ecosystem_config.nycthemeral_span_hours.day == time(8, 42)
        assert ecosystem_config.nycthemeral_span_hours.night == time(21, 00)

    async def test_nycthemeral_cycle_is_all_or_nothing(
            self,
            ecosystem_config: EcosystemConfig,
    ):
        before = ecosystem_config.nycthemeral_cycle.copy()
        lighting_hours_before = ecosystem_config.lighting_hours

        # "day" and "night" are valid, but "elongate" is refused as "home" has
        #  no coordinates: none of the new values should be kept
        with pytest.raises(ValueError):
            await ecosystem_config.set_nycthemeral_cycle(
                span="fixed", lighting="elongate", target=None, day="5h00", night="23h00")

        assert ecosystem_config.nycthemeral_cycle == before
        assert ecosystem_config.lighting_hours == lighting_hours_before

    async def test_day(self, ecosystem_config: EcosystemConfig):
        ecosystem_config._nycthemeral_span_method = gv.NycthemeralSpanMethod.fixed
        ecosystem_config._nycthemeral_span_hours = gv.NycthemeralSpanConfig(
            day=time(9, 00),
            night=time(17, 42)
        )

        assert not ecosystem_config.is_day(time(8, 45))
        assert ecosystem_config.is_day(time(9, 00))
        assert ecosystem_config.is_day(time(12, 00))
        assert not ecosystem_config.is_day(time(17, 42))
        assert not ecosystem_config.is_day(time(21, 15))

    async def test_lighting_needed(self, ecosystem_config: EcosystemConfig):
        lighting_hours = gv.LightingHours(
            morning_start=time(8),
            morning_end=time(10),
            evening_start=time(18),
            evening_end=time(20),
        )

        now = time(6)
        ecosystem_config._lighting_hours = lighting_hours
        ecosystem_config._lighting_method = gv.LightMethod.elongate
        assert not ecosystem_config.is_lighting_needed(now)
        ecosystem_config._lighting_method = gv.LightMethod.fixed
        assert not ecosystem_config.is_lighting_needed(now)

        now = time(9)
        ecosystem_config._lighting_hours = lighting_hours
        ecosystem_config._lighting_method = gv.LightMethod.elongate
        assert ecosystem_config.is_lighting_needed(now)
        ecosystem_config._lighting_method = gv.LightMethod.fixed
        assert ecosystem_config.is_lighting_needed(now)

        now = time(11)
        ecosystem_config._lighting_hours = lighting_hours
        ecosystem_config._lighting_method = gv.LightMethod.elongate
        assert not ecosystem_config.is_lighting_needed(now)
        ecosystem_config._lighting_method = gv.LightMethod.fixed
        assert ecosystem_config.is_lighting_needed(now)

        now = time(21)
        ecosystem_config._lighting_hours = lighting_hours
        ecosystem_config._lighting_method = gv.LightMethod.elongate
        assert not ecosystem_config.is_lighting_needed(now)
        ecosystem_config._lighting_method = gv.LightMethod.fixed
        assert not ecosystem_config.is_lighting_needed(now)


# Climate parameters need a sensor measuring them
@with_config(hardware=hardware_dict, climate=test_data.climate_cfg)
class TestEcosystemConfigActuators:
    def test_actuator_couples(self, ecosystem_config: EcosystemConfig):
        actuators_mapping = ecosystem_config.climate_direction_to_group

        # Test with a parameter that has an actuator override
        assert actuators_mapping[("humidity", "increase")] == "fogger"
        assert actuators_mapping[("humidity", "decrease")] == "dehumidifier"

        # Test with a parameter that uses default actuators
        assert actuators_mapping[("wind", "increase")] == "fan"
        assert actuators_mapping.get(("wind", "decrease")) is None

    def test_actuator_couples_disabled_direction(self, ecosystem_config: EcosystemConfig):
        # A direction set to `None` has no actuator, it doesn't fall back to the
        #  default one
        ecosystem_config.update_climate_parameter(
            "temperature",
            linked_actuator_group_decrease=None,
            linked_actuator_group_increase="heater",
        )

        actuators_mapping = ecosystem_config.climate_direction_to_group
        assert actuators_mapping[("temperature", "increase")] == "heater"
        assert ("temperature", "decrease") not in actuators_mapping
        assert "cooler" not in ecosystem_config.get_actuator_groups()

    def test_actuator_couples_unconfigured_parameter(self, ecosystem_config: EcosystemConfig):
        # A parameter that is not configured has no actuator group ...
        ecosystem_config.delete_climate_parameter("temperature")

        actuators_mapping = ecosystem_config.climate_direction_to_group
        assert ("temperature", "increase") not in actuators_mapping
        assert "heater" not in ecosystem_config.climate_direction_to_group.values()
        # ... so its default groups are free to serve another parameter ...
        ecosystem_config.update_climate_parameter(
            "humidity",
            linked_actuator_group_decrease="cooler",
            linked_actuator_group_increase="fogger",
        )
        assert ecosystem_config.climate_direction_to_group[("humidity", "decrease")] == \
               "cooler"
        assert "cooler" in ecosystem_config.climate_direction_to_group.values()
        # ... except for light, for which one is always provided so the `Light`
        #  subroutine can work natively
        assert not ecosystem_config.has_climate_parameter("light")
        assert actuators_mapping[("light", "increase")] == "light"

    def test_check_climate_actuators(self, ecosystem_config: EcosystemConfig):
        climate = ecosystem_config.climate
        check = EcosystemConfig.check_climate_actuators_conflict
        temperature_cfg = deepcopy(climate["temperature"])

        # A parameter doesn't conflict with its own current config
        check("temperature", temperature_cfg, climate)

        # A group serving another role is refused, and that role is named
        temperature_cfg["linked_actuator_group_increase"] = "fogger"
        with pytest.raises(
                ConfigValidationError,
                match=r"'temperature' \(increase\) cannot be linked to actuator group "
                      r"'fogger', which already serves 'humidity' \(increase\)",
        ):
            check("temperature", temperature_cfg, climate)

        # Both directions of a parameter can't share a group, reported once
        temperature_cfg["linked_actuator_group_decrease"] = "heater"
        temperature_cfg["linked_actuator_group_increase"] = "heater"
        with pytest.raises(ConfigValidationError) as exc_info:
            check("temperature", temperature_cfg, climate)
        assert str(exc_info.value).count("cannot be linked") == 1
        assert "already serves 'temperature' (decrease)" in str(exc_info.value)

        # `light` always has a group, even when it is not configured ...
        temperature_cfg["linked_actuator_group_increase"] = "light"
        with pytest.raises(ConfigValidationError, match=r"already serves 'light' \(increase\)"):
            check("temperature", temperature_cfg, climate)

        # ... which configuring `light` replaces rather than conflicts with
        assert "light" not in climate
        light_cfg: gv.AnonymousClimateConfigDict = {
            **test_data.temperature_cfg,
            "linked_actuator_group_decrease": None,
            "linked_actuator_group_increase": "light",
        }
        check("light", light_cfg, climate)

    def test_check_hardware_groups(self, ecosystem_config: EcosystemConfig):
        climate = ecosystem_config.climate
        check = EcosystemConfig.check_hardware_groups_conflict
        uid = test_data.humidifier_uid
        hardware_cfg = deepcopy(ecosystem_config.hardware_dict[uid])

        # 'rainer' only has a weather role, so it can share a hardware with
        #  'fogger'
        check(uid, hardware_cfg, climate)

        # Two groups with a climate role can't share a hardware
        hardware_cfg["groups"] = ["fogger", "heater"]
        with pytest.raises(
                ConfigValidationError,
                match=rf"Hardware 'VirtualHumidifier' \({uid}\) belongs to more than "
                      r"one actuator group with a climate role: 'fogger' \('humidity' "
                      r"\(increase\)\) and 'heater' \('temperature' \(increase\)\)",
        ):
            check(uid, hardware_cfg, climate)

    def test_set_climate_parameter_climate_role(self, ecosystem_config: EcosystemConfig):
        climate_before = deepcopy(ecosystem_config.climate)

        # Conflict through the actuator group ...
        with pytest.raises(ConfigValidationError, match=r"already serves 'humidity'"):
            ecosystem_config.update_climate_parameter(
                "temperature",
                linked_actuator_group_decrease="cooler",
                linked_actuator_group_increase="fogger",
            )

        # ... or through another group of the same hardware: 'VirtualHumidifier'
        #  is both a 'fogger' and a 'rainer'
        with pytest.raises(ConfigValidationError, match=r"Hardware 'VirtualHumidifier'"):
            ecosystem_config.update_climate_parameter(
                "temperature",
                linked_actuator_group_decrease="rainer",
                linked_actuator_group_increase="heater",
            )

        # A refused parameter is not stored
        assert ecosystem_config.climate == climate_before

        # Only the hardware in the parameter's groups is checked: an existing
        #  conflict elsewhere doesn't block it
        ecosystem_config.hardware_dict[test_data.humidifier_uid]["groups"] = \
            ["fogger", "dehumidifier"]
        ecosystem_config.update_climate_parameter(
            "temperature",
            linked_actuator_group_decrease="cooler",
            linked_actuator_group_increase="heater",
        )

    def test_hardware_climate_role(self, ecosystem_config: EcosystemConfig):
        hardware_before = deepcopy(ecosystem_config.hardware_dict)

        with pytest.raises(ConfigValidationError, match=r"Hardware 'NewHeater'"):
            ecosystem_config.create_new_hardware(**{
                **test_data.heater_info,
                "name": "NewHeater",
                "address": "GPIO_11",  # Use a free address
                "groups": ["heater", "cooler"],
            })

        with pytest.raises(ConfigValidationError, match=r"Hardware 'VirtualHumidifier'"):
            ecosystem_config.update_hardware(
                test_data.humidifier_uid, groups=["fogger", "dehumidifier"])

        # A refused hardware is not stored
        assert ecosystem_config.hardware_dict == hardware_before

    def test_actuator_groups(self, ecosystem_config: EcosystemConfig):
        valid_actuator_groups = ecosystem_config.get_actuator_groups()

        assert valid_actuator_groups == {
            # Overridden
            "fogger", "rainer",
            # Default
            "dehumidifier",
            # The remaining defaults don't have an actuator using them:
            # "heater", "cooler", "dehumidifier", "light", "fan",
        }


# Climate parameters need a sensor measuring them
@with_config(
    hardware=hardware_dict,
    climate={
        "temperature": test_data.temperature_cfg,
        "humidity": test_data.humidity_cfg,
    },
)
class TestEcosystemConfigClimate:
    def test_get_climate_parameter(self, ecosystem_config: EcosystemConfig):
        # A full config dict is directly wrapped by `gv.ClimateConfig`
        cfg = ecosystem_config.get_climate_config("humidity")
        assert cfg == gv.ClimateConfig(parameter="humidity", **test_data.humidity_cfg)

        # Asking the config of an unknown parameter raises
        with pytest.raises(UndefinedParameter):
            ecosystem_config.get_climate_config("light")

        # Config "linked_actuator_group_{increase,decrease}" set to `gv.DEFAULT`
        # inject a default one if available ...
        ecosystem_config.set_climate_parameter("wind", **test_data.wind_cfg)
        cfg = ecosystem_config.get_climate_config("wind")
        assert cfg.linked_actuator_group_increase == "fan"

        # ... or `None` if no default is available
        assert cfg.linked_actuator_group_decrease is None

    def test_set_climate_parameter(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(ValueError):
            ecosystem_config.set_climate_parameter("light", wrong="value")

        param_cfg = {
            "day": 250000,
            "night": 0,
            "hysteresis": 10000,
        }
        ecosystem_config.set_climate_parameter("light", **param_cfg)

        # The default linked actuators and measure are injected when `gv.DEFAULT` is given
        result = ecosystem_config.get_climate_config("light")
        assert result == gv.ClimateConfig(
            parameter="light",
            linked_actuator_group_decrease=None,
            linked_actuator_group_increase="light",
            linked_measure="light",
            **param_cfg,
        )

        # Explicit linked actuators are kept as is, `None` directions included
        ecosystem_config.set_climate_parameter(
            "light",
            linked_actuator_group_decrease=None,
            linked_actuator_group_increase="led",
            linked_measure="UV",
            **param_cfg,
        )
        result = ecosystem_config.get_climate_config("light")
        assert result.linked_actuator_group_decrease is None
        assert result.linked_actuator_group_increase == "led"
        assert result.linked_measure == "UV"

    def test_check_climate_parameter(self, ecosystem_config: EcosystemConfig):
        hardware_cfg = ecosystem_config.hardware_dict
        climate_cfg: gv.AnonymousClimateConfigDict = deepcopy(test_data.temperature_cfg)
        check = EcosystemConfig.check_climate_has_sensor

        # A sensor of the ecosystem measures the parameter
        check("temperature", climate_cfg, hardware_cfg)

        # `light` is managed by the `Light` subroutine, which can work without a sensor
        check("light", climate_cfg, hardware_cfg)
        check("light", climate_cfg, {})

        # Without sensor, nothing can be regulated ...
        error_msg = r"Climate parameter 'temperature' needs sensor measure 'temperature'.*"
        with pytest.raises(ConfigValidationError, match=error_msg):
            check("temperature", climate_cfg, {})

        # ... and a sensor without configured measures uses the default ones from its model
        sensor_cfg: gv.AnonymousHardwareConfigDict = deepcopy(hardware_cfg[test_data.sensor_uid])
        sensor_cfg["measures"] = []
        check("temperature", climate_cfg, {test_data.sensor_uid: sensor_cfg})

        # A non-default parameter is usable if it provides a sensed "linked_measure"
        check("air_temperature", {**climate_cfg, "linked_measure": "temperature"}, hardware_cfg)

        error_msg = r"Climate parameter 'water_ph' needs sensor measure 'ph'.*"
        with pytest.raises(ConfigValidationError, match=error_msg):
            check("water_ph", {**climate_cfg, "linked_measure": "ph"}, hardware_cfg)

        # A typo is not sensed by any sensor, and gets a hint
        with pytest.raises(ConfigValidationError, match=r".*Did you mean 'temperature'\?"):
            check("temprature", climate_cfg, hardware_cfg)

    def test_check_climate_measure_conflict(self, ecosystem_config: EcosystemConfig):
        # 'temperature' is regulated on its own name, 'humidity' on 'absolute_humidity'
        climate = ecosystem_config.climate
        check = EcosystemConfig.check_climate_measure_conflict
        climate_cfg: gv.AnonymousClimateConfigDict = deepcopy(test_data.temperature_cfg)

        # Different measures don't conflict, and a parameter doesn't conflict
        #  with its own previous config
        check("air_temperature", {**climate_cfg, "linked_measure": "air_temp"}, climate)
        check("humidity", deepcopy(test_data.humidity_cfg), climate)

        # Two PIDs would fight over the same measure
        error_msg = (
            r"Climate parameter 'air_temperature' is regulated on measure "
            r"'temperature', as 'temperature'\. A measure can only regulate one "
            r"climate parameter\.$"
        )
        with pytest.raises(ConfigValidationError, match=error_msg):
            check("air_temperature", {**climate_cfg, "linked_measure": "temperature"}, climate)

        # `gv.DEFAULT` falls back on the parameter name, on both sides
        with pytest.raises(ConfigValidationError, match=r"'absolute_humidity', as 'humidity'"):
            check("absolute_humidity", climate_cfg, climate)

    def test_set_climate_parameter_measure_conflict(self, ecosystem_config: EcosystemConfig):
        param_cfg = {**test_data.temperature_cfg, "linked_measure": "absolute_humidity"}
        with pytest.raises(ConfigValidationError, match=r"'absolute_humidity', as 'humidity'"):
            ecosystem_config.set_climate_parameter("air_temperature", **param_cfg)
        assert "air_temperature" not in ecosystem_config.climate

    def test_check_climate_has_actuator(self, ecosystem_config: EcosystemConfig):
        # The ecosystem has a sensor and a humidifier, in the 'fogger' and
        #  'rainer' groups
        hardware_cfg = ecosystem_config.hardware_dict
        check = EcosystemConfig.check_climate_has_actuator

        # The fogger is there but not the dehumidifier: humidity can still be
        #  regulated in one direction
        check("humidity", deepcopy(test_data.humidity_cfg), hardware_cfg)

        # No hardware in any of its groups: nothing can act on it
        climate_cfg: gv.AnonymousClimateConfigDict = deepcopy(test_data.temperature_cfg)
        error_msg = (
            r"Climate parameter 'temperature' has no actuator: no hardware "
            r"belongs to 'heater' and 'cooler'\.$"
        )
        with pytest.raises(ConfigValidationError, match=error_msg):
            check("temperature", climate_cfg, hardware_cfg)

        # A parameter without default actuator groups must link one
        error_msg = r"Climate parameter 'ph' is not linked to any actuator group\."
        with pytest.raises(ConfigValidationError, match=error_msg):
            check("ph", climate_cfg, hardware_cfg)

        # A typo in a group name gets a hint
        with pytest.raises(ConfigValidationError, match=r"Did you mean 'fogger'\?"):
            check(
                "humidity",
                {
                    **climate_cfg,
                    "linked_actuator_group_decrease": None,
                    "linked_actuator_group_increase": "foger",
                },
                hardware_cfg,
            )

    def test_set_climate_parameter_unusable(
            self,
            ecosystem_config: EcosystemConfig,
            caplog: pytest.LogCaptureFixture,
    ):
        # A parameter that can't be regulated yet is stored, so the missing
        #  sensors and actuators can be added afterward ...
        ecosystem_config.set_climate_parameter(
            "temprature", day=25.0, night=20.0, hysteresis=1.0)
        assert ecosystem_config.has_climate_parameter("temprature")

        # ... but the user is warned, with a hint in case of a typo
        assert "needs sensor measure 'temprature'" in caplog.text
        assert "Did you mean 'temperature'?" in caplog.text
        assert "'temprature' is not linked to any actuator group" in caplog.text

    def test_update_climate_parameter(self, ecosystem_config: EcosystemConfig):
        # Partial update: only day changes, rest stays the same
        ecosystem_config.update_climate_parameter("temperature", day=50.0)
        updated = ecosystem_config.get_climate_config("temperature")
        assert updated.day == 50.0
        assert updated.night == test_data.temperature_cfg["night"]

        with pytest.raises(UndefinedParameter):
            ecosystem_config.update_climate_parameter("light", **test_data.temperature_cfg)

    def test_delete_climate_parameter(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.delete_climate_parameter("temperature")

        with pytest.raises(UndefinedParameter):
            ecosystem_config.get_climate_config("temperature")

        with pytest.raises(UndefinedParameter):
            ecosystem_config.delete_climate_parameter("temperature")

    def test_target(self, ecosystem_config: EcosystemConfig):
        scaled_target = ecosystem_config.get_scaled_climate_target("temperature")
        assert scaled_target.day == test_data.temperature_cfg["day"]
        assert scaled_target.night == test_data.temperature_cfg["night"]
        assert scaled_target.hysteresis == test_data.temperature_cfg["hysteresis"]

        with pytest.raises(UndefinedParameter):
            ecosystem_config.get_scaled_climate_target("wind")


@with_config(weather={"rain": test_data.rain_cfg})
class TestEcosystemConfigWeather:
    def test_get_weather_parameter(self, ecosystem_config: EcosystemConfig):
        # A full config dict is directly wrapped by `gv.WeatherConfig`
        cfg = ecosystem_config.get_weather_config("rain")
        assert cfg == gv.WeatherConfig(parameter="rain", **test_data.rain_cfg)

        # Asking the config of an unknown parameter raises
        with pytest.raises(UndefinedParameter):
            ecosystem_config.get_weather_config("fog")

        # Config "linked_actuator_group" set to `gv.DEFAULT` inject a default one
        # if available ...
        ecosystem_config.weather["rain"]["linked_actuator_group"] = gv.DEFAULT
        cfg = ecosystem_config.get_weather_config("rain")
        assert cfg.linked_actuator_group == "rainer"

        # ... or `None` if no default is available
        ecosystem_config.weather["unknown"] = ecosystem_config.weather["rain"]
        cfg = ecosystem_config.get_weather_config("unknown")
        assert cfg.linked_actuator_group is None

    def test_set_weather_parameter(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(ValueError):
            ecosystem_config.set_weather_parameter("fog", wrong="value")

        param_cfg = {
            "pattern": "0 6 * * *",
            "duration": 60,
            "level": 50.0,
            "linked_actuator_group": "fogger",
        }
        ecosystem_config.set_weather_parameter("fog", **param_cfg)

        result = ecosystem_config.get_weather_config("fog")
        assert result == gv.WeatherConfig(parameter="fog", **param_cfg)

    def test_set_weather_parameter_default_linked_actuator(
            self,
            ecosystem_config: EcosystemConfig,
    ):
        param_cfg = {"pattern": "0 6 * * *", "duration": 60, "level": 50.0}

        # Without a linked actuator, `gv.DEFAULT` is used in the config ...
        ecosystem_config.set_weather_parameter("fog", **param_cfg)
        assert ecosystem_config.weather["fog"]["linked_actuator_group"] == gv.DEFAULT

        # ... a given one is kept ...
        ecosystem_config.update_weather_parameter("fog", linked_actuator_group="mister")
        assert ecosystem_config.weather["fog"]["linked_actuator_group"] == "mister"

        # ... even if it's None ...
        ecosystem_config.set_weather_parameter("wind_gust", linked_actuator_group=None, **param_cfg)
        assert ecosystem_config.weather["wind_gust"]["linked_actuator_group"] is None

    def test_update_weather_parameter(self, ecosystem_config: EcosystemConfig):
        # Partial update: only duration changes, rest stays the same
        ecosystem_config.update_weather_parameter("rain", duration=60)
        updated = ecosystem_config.get_weather_config("rain")
        assert updated.duration == 60
        assert updated.level == test_data.rain_cfg["level"]

        with pytest.raises(UndefinedParameter):
            ecosystem_config.update_weather_parameter("fog", **test_data.rain_cfg)

    def test_delete_weather_parameter(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.delete_weather_parameter("rain")

        with pytest.raises(UndefinedParameter):
            ecosystem_config.get_weather_config("rain")

        with pytest.raises(UndefinedParameter):
            ecosystem_config.delete_weather_parameter("rain")

    def test_get_weather_actuators(self, ecosystem_config: EcosystemConfig):
        weather_to_group = ecosystem_config.weather_direction_to_group
        assert weather_to_group.get("rain") == "rainer"

    def test_get_weather_actuators_only_configured(
            self,
            ecosystem_config: EcosystemConfig,
    ):
        # Only the configured weather parameters have an actuator group: the
        #  default groups of "fog" and "wind_gust" are not in use
        assert ecosystem_config.weather_direction_to_group == {
            "rain": "rainer",
        }

        ecosystem_config.set_weather_parameter("fog", **test_data.rain_cfg)
        assert ecosystem_config.weather_direction_to_group == {
            "rain": "rainer",
            "fog": "rainer",
        }

        # A config using default flag falls back on the default group
        ecosystem_config.weather["fog"]["linked_actuator_group"] = gv.DEFAULT
        weather_to_group = ecosystem_config.weather_direction_to_group
        assert weather_to_group["fog"] == "fogger"

        # A parameter without linked actuator nor default group has no actuator group
        ecosystem_config.set_weather_parameter(
            "storm", **{**test_data.rain_cfg, "linked_actuator_group": None})
        assert "storm" not in ecosystem_config.weather_direction_to_group

    def test_check_weather_actuator_conflict(self, ecosystem_config: EcosystemConfig):
        # 'rain' uses the 'rainer' group
        weather = ecosystem_config.weather
        check = EcosystemConfig.check_weather_actuator_conflict
        fog_cfg: gv.AnonymousWeatherConfigDict = {
            **test_data.rain_cfg, "linked_actuator_group": "fogger"}

        # Different groups don't conflict, and a parameter doesn't conflict
        #  with its own previous config
        check("fog", fog_cfg, weather)
        check("rain", test_data.rain_cfg, weather)

        # Sharing a group could make two events fight over it
        error_msg = r"Weather parameter 'fog' uses actuator group 'rainer', as 'rain'\.$"
        with pytest.raises(ConfigValidationError, match=error_msg):
            check("fog", {**fog_cfg, "linked_actuator_group": "rainer"}, weather)

        # A config that has not been normalized falls back on the default group
        with pytest.raises(ConfigValidationError, match=r"'fogger', as 'mist'"):
            check("fog", {**fog_cfg, "linked_actuator_group": gv.DEFAULT}, {"mist": fog_cfg})
        with pytest.raises(ConfigValidationError, match=r"'fogger', as 'fog'"):
            check("mist", fog_cfg, {"fog": {**fog_cfg, "linked_actuator_group": gv.DEFAULT}})

        # A parameter without actuator group can't conflict
        check("storm", {**fog_cfg, "linked_actuator_group": None}, {"mist": fog_cfg})

    def test_set_weather_parameter_shared_actuator(
            self,
            ecosystem_config: EcosystemConfig,
            caplog: pytest.LogCaptureFixture,
    ):
        # Sharing an actuator group is allowed, but the user is warned to
        #  avoid overlapping events
        ecosystem_config.set_weather_parameter("fog", **test_data.rain_cfg)
        assert ecosystem_config.weather["fog"]["linked_actuator_group"] == "rainer"
        assert "'fog' uses actuator group 'rainer', as 'rain'" in caplog.text
        assert "Make sure their events don't overlap." in caplog.text

        ecosystem_config.delete_weather_parameter("fog")
        assert "fog" not in ecosystem_config.weather_direction_to_group


@with_config(
    hardware=hardware_dict,
    climate=test_data.climate_cfg,
    weather={"rain": test_data.rain_cfg},
)
class TestEcosystemConfigHardware:
    def test_normalize_config_dict(self, ecosystem_config: EcosystemConfig):
        raw_dict = deepcopy(ecosystem_config._config_dict)
        raw_dict["hardware"][test_data.humidifier_uid]["address"] = "BOARD_7"
        raw_dict["hardware"][test_data.i2c_sensor_veml7700_uid] = \
            deepcopy(test_data.i2c_sensor_veml7700_info)  # Uses "I2C_default"
        expected_keys = set(raw_dict)
        expected_hardware_keys = set(raw_dict["hardware"][test_data.humidifier_uid])

        normalized = EcosystemConfig.normalize_config_dict(raw_dict)

        # Addresses are written in their canonical form
        hardware = normalized["hardware"]
        assert hardware[test_data.humidifier_uid]["address"] == "GPIO_4"
        assert hardware[test_data.i2c_sensor_veml7700_uid]["address"] == "I2C_0x10"
        # Nothing is added to the ecosystem dict nor to the hardware dicts
        assert set(normalized) == expected_keys
        assert set(hardware[test_data.humidifier_uid]) == expected_hardware_keys

    def test_normalize_config_dict_fail(self, ecosystem_config: EcosystemConfig):
        invalid_dict = deepcopy(ecosystem_config._config_dict)
        invalid_dict["hardware"][test_data.sensor_uid]["model"] = "Invalid"
        invalid_dict["hardware"][test_data.humidifier_uid]["address"] = "GPIO_Invalid"

        # Each invalid hardware gets its own error message
        with pytest.raises(ConfigValidationError) as exc_info:
            EcosystemConfig.normalize_config_dict(invalid_dict)
        errors = exc_info.value.args
        assert len(errors) == 2
        assert re.search(r"hardware 'VirtualGPIOSensor'.*model is not supported", errors[0])
        assert "hardware 'VirtualHumidifier'" in errors[1]

    def test_check_config_logic(self, ecosystem_config: EcosystemConfig):
        places_dict = ecosystem_config.general.private_config["places"]
        valid_dict = deepcopy(ecosystem_config._config_dict)
        issues = EcosystemConfig.check_config_logic(valid_dict, places_dict)
        assert issues.errors == []
        # No hardware is in the 'heater' and 'cooler' groups, no sensor
        #  measures "wind" and no hardware is in its 'fan' group: the
        #  parameters are kept but reported
        assert issues.warnings == [
            "Climate parameter 'temperature' has no actuator: no hardware belongs "
            "to 'heater' and 'cooler'. It will not be regulated.",
            "Climate parameter 'wind' needs sensor measure 'wind' but it cannot be "
            "found. It will not be regulated.",
            "Climate parameter 'wind' has no actuator: no hardware belongs to "
            "'fan'. It will not be regulated.",
        ]

        # Each invalid hardware is reported, the others are still checked
        invalid_dict = deepcopy(valid_dict)
        sensor_address = invalid_dict["hardware"][test_data.sensor_uid]["address"]
        invalid_dict["hardware"][test_data.humidifier_uid]["address"] = sensor_address
        issues = EcosystemConfig.check_config_logic(invalid_dict, places_dict)
        assert len(issues.errors) == 1
        assert re.search(r"Hardware 'VirtualHumidifier'.*already used", issues.errors[0])

        # Climate roles are checked too. 'fogger' would increase both humidity
        #  and temperature
        invalid_dict = deepcopy(valid_dict)
        temperature = invalid_dict["environment"]["climate"]["temperature"]
        temperature["linked_actuator_group_decrease"] = "cooler"
        temperature["linked_actuator_group_increase"] = "fogger"
        issues = EcosystemConfig.check_config_logic(invalid_dict, places_dict)
        assert len(issues.errors) == 1
        assert re.search(r"Actuator group 'fogger' is linked .*and.*", issues.errors[0])

        # ... on the hardware side too
        invalid_dict = deepcopy(valid_dict)
        invalid_dict["hardware"][test_data.humidifier_uid]["groups"] = ["fogger", "heater"]
        issues = EcosystemConfig.check_config_logic(invalid_dict, places_dict)
        assert len(issues.errors) == 1
        assert re.search(r"Hardware 'VirtualHumidifier' .* belongs .*fogger.*heater", issues.errors[0])

        # ... and so are measures, once per conflict
        invalid_dict = deepcopy(valid_dict)
        invalid_dict["environment"]["climate"]["wind"]["linked_measure"] = "temperature"
        issues = EcosystemConfig.check_config_logic(invalid_dict, places_dict)
        assert issues.errors == [
            "Climate parameter 'wind' is regulated on measure 'temperature', as "
            "'temperature'. A measure can only regulate one climate parameter."
        ]

        # Weather parameters sharing an actuator group are only reported, once
        #  per conflict
        shared_dict = deepcopy(valid_dict)
        shared_dict["environment"]["weather"]["fog"] = deepcopy(test_data.rain_cfg)
        issues = EcosystemConfig.check_config_logic(shared_dict, places_dict)
        assert issues.errors == []
        assert issues.warnings[-1] == (
            "Weather parameter 'fog' uses actuator group 'rainer', as 'rain'. "
            "Make sure their events don't overlap."
        )
        assert len(issues.warnings) == 4

    def test_check_config_logic_default_actuators(self, ecosystem_config: EcosystemConfig):
        places_dict = ecosystem_config.general.private_config["places"]
        config_dict = EcosystemConfig.normalize_config_dict(
            deepcopy(ecosystem_config._config_dict))
        climate = config_dict["environment"]["climate"]

        # Using 'fan' as a cooler conflicts with the default actuators of wind ...
        climate["temperature"]["linked_actuator_group_decrease"] = "fan"
        issues = EcosystemConfig.check_config_logic(config_dict, places_dict)
        assert len(issues.errors) == 1
        assert re.search(
            r"Actuator group 'fan' is linked to .*temperature.*wind", issues.errors[0])

        # ... which can be unlinked now that they are part of the config
        climate["wind"]["linked_actuator_group_increase"] = None
        issues = EcosystemConfig.check_config_logic(config_dict, places_dict)
        assert issues.errors == []

    def test_create_fail_address(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(ValueError, match=r"Address .* already used"):
            ecosystem_config.create_new_hardware(**test_data.sensor_info)

    def test_create_fail_model(self, ecosystem_config: EcosystemConfig):
        invalid_hardware_info = {
            **test_data.sensor_info,
            "address": "GPIO_11",  # Use a free address
            "model": "Invalid",
        }
        with pytest.raises(ValueError, match="This hardware model is not supported"):
            ecosystem_config.create_new_hardware(**invalid_hardware_info)

    def test_create_fail_type(self, ecosystem_config: EcosystemConfig):
        invalid_hardware_info = {
            **test_data.sensor_info,
            "address": "GPIO_7",  # Use a free address
            "type": "Invalid",
        }
        error_msg = "VALUE ERROR at parameter 'type', input 'Invalid' is not valid"
        with pytest.raises(ValueError, match=error_msg):
            ecosystem_config.create_new_hardware(**invalid_hardware_info)

    def test_create_fail_level(self, ecosystem_config: EcosystemConfig):
        invalid_hardware_info = {
            **test_data.sensor_info,
            "address": "GPIO_7",  # Use a free address
            "level": "Invalid",
        }
        error_msg = "VALUE ERROR at parameter 'level', input 'Invalid' is not valid"
        with pytest.raises(ValueError, match=error_msg):
            ecosystem_config.create_new_hardware(**invalid_hardware_info)

    def test_create_success(self, ecosystem_config: EcosystemConfig):
        valid_hardware_info = {
            **test_data.humidifier_info,
            "model": "gpioSwitch",
            "address": "GPIO_11",  # Use a free address
        }
        ecosystem_config.create_new_hardware(**valid_hardware_info)

    def test_update_fail_not_found(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(HardwareNotFound):
            ecosystem_config.update_hardware("invalid_uid", address="GPIO_7")

    def test_update_fail_address(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(ValueError, match=r"Address .* already used"):
            hardware_address = test_data.sensor_info["address"]
            ecosystem_config.update_hardware(test_data.humidifier_uid, address=hardware_address)

    def test_update_fail_model(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(ValueError, match="This hardware model is not supported"):
            ecosystem_config.update_hardware(test_data.humidifier_uid, model="Invalid")

    def test_update_fail_type(self, ecosystem_config: EcosystemConfig):
        error_msg = "VALUE ERROR at parameter 'type', input 'Invalid' is not valid"
        with pytest.raises(ValueError, match=error_msg):
            ecosystem_config.update_hardware(test_data.humidifier_uid, type="Invalid")

    def test_update_fail_level(self, ecosystem_config: EcosystemConfig):
        error_msg = "VALUE ERROR at parameter 'level', input 'Invalid' is not valid"
        with pytest.raises(ValueError, match=error_msg):
            ecosystem_config.update_hardware(test_data.humidifier_uid, level="Invalid")

    def test_update_success(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.update_hardware(test_data.humidifier_uid, model="gpioSwitch", address="BOARD_37")

    def test_delete_fail_not_found(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(HardwareNotFound):
            ecosystem_config.delete_hardware("invalid_uid")

    def test_hardware_delete_success(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.delete_hardware(test_data.sensor_uid)


class TestEcosystemConfigPlants:
    def test_create_plant_success(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.create_new_plant(**test_data.plant_info)
        uid = ecosystem_config.get_plant_uid(test_data.plant_info["name"])
        cfg = ecosystem_config.get_plant_config(uid)
        assert cfg.name == test_data.plant_info["name"]
        assert cfg.species == test_data.plant_info["species"]

    def test_get_plant_uid_not_found(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(PlantNotFound):
            ecosystem_config.get_plant_uid("nonexistent")

    def test_update_plant_success(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.create_new_plant(**test_data.plant_info)
        uid = ecosystem_config.get_plant_uid(test_data.plant_info["name"])
        ecosystem_config.update_plant(uid, species="updated_species")
        assert ecosystem_config.get_plant_config(uid).species == "updated_species"

    def test_update_plant_not_found(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(PlantNotFound):
            ecosystem_config.update_plant("invalid_uid", species="x")

    def test_delete_plant_success(self, ecosystem_config: EcosystemConfig):
        ecosystem_config.create_new_plant(**test_data.plant_info)
        uid = ecosystem_config.get_plant_uid(test_data.plant_info["name"])
        ecosystem_config.delete_plant(uid)
        with pytest.raises(PlantNotFound):
            ecosystem_config.get_plant_config(uid)

    def test_delete_plant_not_found(self, ecosystem_config: EcosystemConfig):
        with pytest.raises(PlantNotFound):
            ecosystem_config.delete_plant("invalid_uid")
