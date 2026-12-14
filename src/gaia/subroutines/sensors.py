from __future__ import annotations

import asyncio
from asyncio import CancelledError, Task
from datetime import datetime, timezone
from math import floor
from statistics import mean
from time import monotonic
import typing as t
from typing import cast, Literal, Mapping, NamedTuple

from apscheduler.triggers.interval import IntervalTrigger

import gaia_validators as gv
from gaia_validators import EMPTY

from gaia.hardware import sensor_models
from gaia.hardware.abc import Sensor
from gaia.subroutines.template import SubroutineTemplate


if t.TYPE_CHECKING:  # pragma: no cover
    from gaia.subroutines.climate import Climate
    from gaia.subroutines.light import Light


SLOW_SENSOR_TIMEOUT = 5.0


class _SensorFuture(Task):
    hardware_uid: str


class AlarmLimits(NamedTuple):
    target: float
    hysteresis: float
    alarm: float


class Sensors(SubroutineTemplate[Sensor]):
    _hardware_choices: dict[str, type[Sensor]] = sensor_models

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        loop_period = float(self.ecosystem.engine.config.app_config.SENSORS_LOOP_PERIOD)
        self._loop_period: float = max(loop_period, 10.0)
        self._get_sensor_records_futures: list[_SensorFuture] = []
        self._slow_sensor_futures: set[_SensorFuture] = set()
        self._sensors_data: gv.SensorsData | EMPTY = EMPTY
        #self._data_lock = Lock()
        self._sending_data_task: Task | None = None
        self._climate_routine_counter: int = 0
        self._climate_routine_task: Task | None = None

    @property
    def _climate_routine_ratio(self) -> int:
        climate_subroutine: Climate = self.ecosystem.get_subroutine("climate")
        climate_loop_period: float = climate_subroutine._loop_period
        return floor(max(1.0, climate_loop_period / self._loop_period))

    async def _routine(self) -> None:
        start_time = monotonic()
        self.logger.debug("Starting sensors data update routine ...")
        try:
            await self.update_sensors_data()
        except Exception as e:
            self.logger.error(
                f"Encountered an error while updating sensors data. "
                f"ERROR msg: `{e.__class__.__name__}: {e}`."
            )
        finally:
            update_time = monotonic() - start_time
            self.logger.debug(f"Sensors data update finished in {update_time:.1f} s.")
        if self.ecosystem.engine.use_message_broker:
            try:
                await self.schedule_send_data()
            except Exception as e:
                self.logger.error(
                    f"Encountered an error while sending sensors data and warnings. "
                    f"ERROR msg: `{e.__class__.__name__}: {e}`."
                )
        loop_time = monotonic() - start_time
        if loop_time > self._loop_period:  # pragma: no cover
            self.logger.warning(
                f"Sensors data routine took {loop_time:.1f}. This either "
                f"indicates errors while data retrieval or the need to "
                f"adapt 'SENSOR_LOOP_PERIOD'."
            )
        if self.ecosystem.get_subroutine_status("climate"):
            await self.trigger_climate_routine()

    def _compute_if_manageable(self) -> bool:
        if self.ecosystem.get_hardware_with_capability("sensor"):
            return True
        else:
            self.logger.warning("No sensor detected.")
            return False

    async def _start(self) -> None:
        self.logger.info(
            f"Starting the sensors loop. It will run every "
            f"{self._loop_period:.1f} s.")
        self.ecosystem.engine.scheduler.add_job(
            func=self.routine,
            id=f"{self.ecosystem.uid}-sensors_routine",
            trigger=IntervalTrigger(
                seconds=self._loop_period,
                jitter=self._loop_period / 10,
            ),
        )
        self.logger.debug("Sensors loop successfully started.")

    async def _stop(self) -> None:
        self.logger.info("Stopping sensors loop.")
        if self.ecosystem.get_subroutine_status("climate"):
            await self.ecosystem.stop_subroutine("climate")
        self.ecosystem.engine.scheduler.remove_job(
            f"{self.ecosystem.uid}-sensors_routine")
        # Cancel any in-flight sensor reads so they don't outlive the subroutine
        futures = [*self._get_sensor_records_futures, *self._slow_sensor_futures]
        for future in futures:
            future.cancel()
        if futures:
            try:
                await asyncio.gather(*futures)
            except CancelledError:
                # Futures created via `anyio.run_sync()` raise `CancelledError`
                #  when a parent task is cancelled
                pass
        self._sending_data_task = None

    @property
    def hardware(self) -> Mapping[str, Sensor]:
        return self.ecosystem.get_hardware_with_capability("sensor")

    async def _refresh(self) -> None:
        # Refresh climate and light subroutines if they are running
        if self.ecosystem.get_subroutine_status("climate"):
            climate_subroutine: Climate = self.ecosystem.get_subroutine("climate")
            await climate_subroutine.refresh()
        if self.ecosystem.get_subroutine_status("light"):
            light_subroutine: Light = self.ecosystem.get_subroutine("light")
            light_subroutine.reset_light_sensors()

    """Routine specific methods"""
    @property
    def sensors_data(self) -> gv.SensorsData | EMPTY:
        #async with self._data_lock:
        return self._sensors_data

    @sensors_data.setter
    def sensors_data(self, data: gv.SensorsData | EMPTY) -> None:
        #async with self._data_lock:
        self._sensors_data = data

    async def _add_sensor_records(
            self,
            cache: gv.SensorsDataDict,
    ) -> gv.SensorsDataDict:
        slow_sensors: list[str] = [
            future.hardware_uid
            for future in self._slow_sensor_futures
        ]
        self._get_sensor_records_futures: list[_SensorFuture] = []
        for hardware in self.hardware.values():
            # Do not try to get data from sensors still trying to get their measures
            if hardware.uid in slow_sensors:
                continue
            future = asyncio.create_task(
                hardware.get_data(),
                name=f"{self.ecosystem.uid}-sensors-{hardware.uid}-get_data"
            )
            future = cast(_SensorFuture, future)
            future.hardware_uid = hardware.uid
            self._get_sensor_records_futures.append(future)
        # Try to get data from sensors that took too long during last loop
        self._get_sensor_records_futures.extend(self._slow_sensor_futures)
        # Wait for 5 (`SLOW_SENSOR_TIMEOUT`) secs for sensors to get data.
        #  This allows GPIO sensors to fail once
        done, pending = await asyncio.wait(
            self._get_sensor_records_futures, timeout=SLOW_SENSOR_TIMEOUT)
        new_slow_futures = pending - self._slow_sensor_futures
        # Log the sensors that took too long
        for future in new_slow_futures:
            self.logger.warning(
                f"Sensor with uid '{future.hardware_uid}' took too long to "
                f"fetch data. Will try to gather data during next routine.")
        self._slow_sensor_futures = pending
        # Gather the data
        for future in done:
            if future.exception() is not None:
                error = future.exception()
                self.logger.error(
                    f"Sensor with uid '{future.hardware_uid}' failed to fetch data. "
                    f"ERROR msg: `{error.__class__.__name__}: {error}`.")
                continue
            if future.cancelled():
                continue
            cache["records"].extend(
                gv.SensorRecord(
                    sensor_read.sensor_uid,
                    sensor_read.measure,
                    sensor_read.value
                )
                for sensor_read in future.result()
                if sensor_read.value is not None
            )
        return cache

    def _add_sensor_averages(self, cache: gv.SensorsDataDict) -> gv.SensorsDataDict:
        to_average: dict[str, list[float]] = {}
        for record in cache["records"]:
            try:
                to_average[record.measure].append(record.value)
            except KeyError:
                to_average[record.measure] = [record.value]
        average = [
            gv.MeasureAverage(
                measure=measure,
                value=round(mean(value), 2),
                timestamp=None,
            )
            for measure, value in to_average.items()
        ]
        cache["average"] = average
        return cache

    @staticmethod
    def _get_alarm(
            record: gv.SensorRecord,
            limits: AlarmLimits,
    ) -> gv.SensorAlarm | None:
        # Get the alarm direction and delta
        direction: gv.Position
        delta: float
        limit_low: float = limits.target - limits.hysteresis
        limit_high: float = limits.target + limits.hysteresis
        if record.value < limit_low:
            direction = gv.Position.under
            delta = limit_low - record.value
        elif record.value > limit_high:
            direction = gv.Position.above
            delta = record.value - limit_high
        else:
            return None
        # Get the alarm "strength"
        level: gv.WarningLevel
        if delta < limits.alarm:
            # The measure is over the hysteresis band but beneath the alarm
            level = gv.WarningLevel.low
        elif limits.alarm <= delta < limits.alarm + limits.hysteresis:
            level = gv.WarningLevel.high
        else:
            level = gv.WarningLevel.critical
        return gv.SensorAlarm(
            sensor_uid=record.sensor_uid,
            measure=record.measure,
            position=direction,
            delta=delta,
            level=level,
        )

    def _add_sensor_warnings(self, cache: gv.SensorsDataDict) -> gv.SensorsDataDict:
        # Get the target, the hysteresis and the alarm threshold
        pod: Literal["day", "night"] = "day" if self.config.is_day() else "night"
        alarm_limits: dict[str, AlarmLimits] = {}
        for parameter in self.config.climate:
            # Use `get_climate_config` so the `linked_measure` is patched
            cfg = self.config.get_climate_config(parameter)
            if cfg.alarm is None:
                continue
            # `gv.DEFAULT` is replaced when calling `EcosystemConfig.get_climate_config()`
            assert not isinstance(cfg.linked_measure, gv.DefaultValue)
            alarm_limits[cfg.linked_measure] = AlarmLimits(
                target=getattr(cfg, pod), hysteresis=cfg.hysteresis, alarm=cfg.alarm)
        # If no `alarm_limits`: stop
        if not alarm_limits:
            return cache

        sensor_warnings: list[gv.SensorAlarm] = []
        for record in cache["records"]:
            if record.measure not in alarm_limits:
                continue
            sensor_alarm = self._get_alarm(record, alarm_limits[record.measure])
            if sensor_alarm is not None:
                sensor_warnings.append(sensor_alarm)
        cache["alarms"] = sensor_warnings
        return cache

    async def update_sensors_data(self) -> None:
        """
        Loops through all the sensors and stores the value in self._data
        """
        if not self.started:
            raise RuntimeError(
                "Sensors subroutine has to be started to update the sensors data"
            )
        cache: gv.SensorsDataDict = {
            "timestamp": datetime.now(timezone.utc).replace(microsecond=0),
            "records": [],
            "average": [],
            "alarms": [],
        }
        cache = await self._add_sensor_records(cache)
        cache = self._add_sensor_averages(cache)
        alarms_flag = gv.ManagementFlags.alarms
        if (self.config.management_flag & alarms_flag) == alarms_flag:
            cache = self._add_sensor_warnings(cache)
        if len(cache["records"]) > 0:
            self.sensors_data = gv.SensorsData(**cache)
        else:
            self.sensors_data = EMPTY

    async def send_data(self) -> None:
        # Check if we use the message broker
        if not self.ecosystem.engine.use_message_broker:
            return

        await self.ecosystem.engine.event_handler.send_payload_if_connected(
            "sensors_data", ecosystem_uids=[self.ecosystem.uid])

    async def schedule_send_data(self) -> None:
        if not (
                self._sending_data_task is None
                or self._sending_data_task.done()
        ):
            self.logger.warning(
                "There is already a sensors data sending task running. It will "
                "be cancelled to start a new one."
            )
            self._sending_data_task.cancel()
        self._sending_data_task = asyncio.create_task(
            self.send_data(), name=f"{self.ecosystem.uid}-sensors-send_data")

    async def trigger_climate_routine(self) -> None:
        if self._climate_routine_counter % self._climate_routine_ratio == 0:
            self._climate_routine_counter = 0
            climate_subroutine: Climate = self.ecosystem.get_subroutine("climate")
            self._climate_routine_task = asyncio.create_task(
                climate_subroutine.routine(),
                name=f"{self.ecosystem.uid}-climate-routine",
            )
        self._climate_routine_counter += 1
