from __future__ import annotations

import asyncio
from asyncio import Future, Lock, Task, TimerHandle, CancelledError
from contextlib import asynccontextmanager
import enum
from datetime import datetime, timezone
from functools import partial
import inspect
import logging
import time
import typing
from typing import Any, cast, Callable, Coroutine, Type
from weakref import WeakValueDictionary

import gaia_validators as gv

from gaia.config import defaults
from gaia.config.defaults import PIDParameters
from gaia.hardware.abc import Actuator, DimmerMixin, SwitchMixin
from gaia.utils import format_error


if typing.TYPE_CHECKING:
    from gaia import Ecosystem
    from gaia.database.models import ActuatorBuffer, ActuatorRecord


# Delays (in seconds) between two attempts to bring the actuators state in sync
#  with their handler's
RETRY_DELAY_MIN: float = 5.0
RETRY_DELAY_MAX: float = 300.0


class Direction(enum.IntFlag):
    none = 0
    decrease = 1
    increase = 2
    both = decrease | increase


class HystericalPID:
    """A PID able to take hysteresis into account."""
    def __init__(
            self,
            actuator_hub: ActuatorHub,
            climate_parameter: gv.ClimateParameter,
            target: float = 0.0,
            hysteresis: float = 0.0,
            Kp: float = 1.0,
            Ki: float = 0.0,
            Kd: float = 0.0,
            minimum_output: float | None = None,
            maximum_output: float | None = None,
            integration_period: int = 10,
            used_regularly: bool = True,
    ) -> None:
        self.actuator_hub: ActuatorHub = actuator_hub
        self.climate_parameter: gv.ClimateParameter = climate_parameter
        self.target: float = target
        self.hysteresis: float = hysteresis
        self.Kp: float = Kp
        self.Ki: float = Ki
        self.Kd: float = Kd
        self.minimum_output: float | None = minimum_output
        self.maximum_output: float | None = maximum_output
        self._direction: Direction | None = None
        self._last_sampling_time: float | None = None
        self._last_error: float = 0.0
        self._integrator: list[float] = []
        self._integration_period: int = integration_period
        self._used_regularly: bool = used_regularly
        self._last_input: float | None = None
        self._last_output: float = 0.0

    def __repr__(self) -> str:  # pragma: no cover
        uid = self.actuator_hub.ecosystem.uid
        return f"{self.__class__.__name__}({uid}, parameter={self.climate_parameter})"

    @staticmethod
    def clamp(
            value: float,
            lower_limit: float | None,
            higher_limit: float | None,
    ) -> float:
        if lower_limit is not None:
            value = max(value, lower_limit)
        if higher_limit is not None:
            value = min(value, higher_limit)
        return value

    @property
    def direction(self) -> Direction:
        """The directions on which the actuators can influence"""
        if self._direction is not None:
            return self._direction
        direction: Direction = Direction.none
        climate_to_group = self.actuator_hub.ecosystem.config.climate_direction_to_group
        for direction_name in ("increase", "decrease"):
            try:
                actuator_group = climate_to_group[(self.climate_parameter, direction_name)]
            except KeyError:
                continue
            if actuator_group in self.actuator_hub.config.get_actuator_groups():
                direction = direction | Direction[direction_name]
        self._direction = direction
        return direction

    def reset_direction(self) -> None:
        self._direction = None

    @property
    def last_output(self) -> float:
        return self._last_output

    def update_pid(self, current_value: float | None) -> float:
        if current_value is None:
            # Set output to 0 and refresh the old sampling time
            sampling_time = self._last_sampling_time
            output = 0.0

        else:
            # Compute output
            sampling_time = time.monotonic()
            output = None
            if self.hysteresis:
                output = self._hysteresis_internal(current_value)
            if output is None:
                output = self._pid_internal(current_value, sampling_time)

        # Update the internal state
        self._last_sampling_time = sampling_time
        self._last_input = current_value
        self._last_output = output

        # Debug
        if self.actuator_hub.logger.level <= logging.DEBUG:
            if output > 0.0 and not self.direction & Direction.increase:
                self.actuator_hub.logger.debug(
                    f"PID output for {self.climate_parameter} is > 0 but no "
                    f"actuator able to increase {self.climate_parameter} "
                    f"has been detected. {self.climate_parameter.capitalize()} "
                    f"may remain under the targeted value."
                )
            if output < 0.0 and not self.direction & Direction.decrease:
                self.actuator_hub.logger.debug(
                    f"PID output for {self.climate_parameter} is < 0 but no "
                    f"actuator able to decrease {self.climate_parameter} "
                    f"has been detected. {self.climate_parameter.capitalize()} "
                    f"may remain above the targeted value."
                )
        return output

    def _hysteresis_internal(self, current_value: float) -> float | None:
        target_low: float
        target_high: float

        if self.last_output > 0.0:
            target_low = self.target
            target_high = self.target + self.hysteresis
        elif self.last_output < 0.0:
            target_low = self.target - self.hysteresis
            target_high = self.target
        else:
            target_low = self.target - self.hysteresis
            target_high = self.target + self.hysteresis

        if target_low <= current_value <= target_high:
            self._reset_errors()
            return 0.0
        return None  # Out of targeted range, need PID

    def _pid_internal(self, current_value: float, sampling_time: float) -> float:
        if self._last_sampling_time is None or self._used_regularly:
            delta_time = 1
        else:
            delta_time = sampling_time - self._last_sampling_time

        error = self.target - current_value
        delta_error = error - self._last_error
        self._last_error = error

        # Integral-related computation
        self._integrator.append(error * delta_time)
        if len(self._integrator) > self._integration_period:
            self._integrator = self._integrator[-self._integration_period:]
        integral = sum(self._integrator)
        # Derivative-related computation
        derivative = delta_error / delta_time
        # Compute output
        output = (error * self.Kp) + (integral * self.Ki) + (derivative * self.Kd)
        return self.clamp(output, self.minimum_output, self.maximum_output)

    def _reset_errors(self) -> None:
        self._integrator = []
        self._last_error = 0.0

    def reset(self) -> None:
        self._last_input = None
        self._last_sampling_time = None
        self._last_output = 0.0
        self._reset_errors()
        self.reset_direction()


class Timer:
    __slots__ = (
        "_countdown",
        "_future",
        "_handle",
        "_start_time",
        "_task",
    )

    def __init__(self, callback: Callable, countdown: float) -> None:
        self._start_time: float = time.monotonic()
        self._countdown: float = 0.0
        self._future: Future = Future()
        self._task: Task = asyncio.create_task(self._job(callback))
        self._handle: TimerHandle | None = None
        self.modify_countdown(countdown)

    @property
    def done(self) -> bool:
        return self._task.done()

    @property
    def cancelled(self) -> bool:
        return self._task.cancelled()

    async def _job(self, callback: Callable) -> None:
        await self._future
        if inspect.iscoroutinefunction(callback):
            await callback()
        else:
            callback()
        self._handle = None

    def cancel(self) -> None:
        self._task.cancel()
        if self._handle is not None:
            self._handle.cancel()
        self._future.cancel()

    def time_left(self) -> float | None:
        if self.done or self.cancelled:
            return None
        return max(self._start_time + self._countdown - time.monotonic(), 0.0)

    def modify_countdown(self, countdown_delta: float) -> None:
        if self.done:
            raise RuntimeError("The task has already been completed")
        if self.cancelled:
            raise CancelledError("The task has been canceled")
        self._countdown += countdown_delta
        loop = asyncio.get_running_loop()
        if self._handle:
            self._handle.cancel()
        time_left = self.time_left()
        if time_left is None or time_left <= 0.0:
            time_left = 0.0
        self._handle = loop.call_later(time_left, self._future.set_result, None)


class ActuatorHandler:
    __slots__ = (
        "__weakref__",
        "_ref_count",
        "_actuators",
        "_any_status_change",
        "_automatic_level",
        "_automatic_status",
        "_level",
        "_level_synced",
        "_mode",
        "_retry_delay",
        "_retry_timer",
        "_sending_data_task",
        "_status",
        "_status_synced",
        "_timer",
        "_update_lock",
        "_updating",
        "actuator_hub",
        "ecosystem",
        "group",
        "logger",
    )

    def __init__(
            self,
            actuator_hub: ActuatorHub,
            actuator_group: str,
    ) -> None:
        self.actuator_hub: ActuatorHub = actuator_hub
        self.ecosystem = self.actuator_hub.ecosystem
        # Actuators info
        if actuator_group not in self.ecosystem.config.get_actuator_groups():
            raise ValueError(
                f"Actuator group '{actuator_group}' has no valid actuator "
                f"linked to it."
            )
        self.group: str = actuator_group
        # Logger
        eco_name = self.ecosystem.name.replace(" ", "_")
        self.logger = logging.getLogger(
            f"gaia.engine.{eco_name}.actuators.{self.group}")
        # Internal state
        self._ref_count: int = 0
        self._status: bool = False
        self._level: float = 0.0
        # What the Climate and Light subroutine request, applied in automatic mode
        self._automatic_status: bool = False
        self._automatic_level: float = 0.0
        self._mode: gv.ActuatorMode = gv.ActuatorMode.automatic
        # Linked actuators and tasks
        self._timer: Timer | None = None
        self._actuators: list[Actuator] | None = None
        # State update management
        self._update_lock: Lock = Lock()
        self._updating: bool = False
        self._any_status_change: bool = False
        self._sending_data_task: Task | None = None
        # Actuators sync management
        self._status_synced: bool = True  # Whet
        self._level_synced: bool = True
        self._retry_timer: Timer | None = None
        self._retry_delay: float = RETRY_DELAY_MIN

    def __repr__(self) -> str:  # pragma: no cover
        uid = self.actuator_hub.ecosystem.uid
        return f"ActuatorHandler({uid}, actuator_group={self.group})"

    def get_linked_actuators(self) -> list[Actuator]:
        if self._actuators is None:
            self._actuators = [*self.ecosystem.get_actuators(self.group).values()]
        return self._actuators

    def reset_cached_actuators(self) -> None:
        # Keep the pending retry: nothing else would retry a manual command
        self._actuators = None

    def as_dict(self) -> gv.ActuatorStateDict:
        return {
            "active": self.active,
            "status": self._status,
            "level": self._level,
            "mode": self._mode,
        }

    def as_record(self, timestamp: datetime) -> gv.ActuatorStateRecord:
        return gv.ActuatorStateRecord(
            type=gv.HardwareType.actuator,
            group=self.group,
            active=self.active,
            mode=self.mode,
            status=self.status,
            level=self._level,
            timestamp=timestamp,
        )

    @property
    def active(self) -> bool:
        return self._ref_count > 0

    async def acquire(self) -> None:
        self._check_update_status_transaction()
        self._check_actuator_available()
        if self._ref_count == 0:
            self._any_status_change = True
        self._ref_count += 1

    async def release(self) -> None:
        self._check_update_status_transaction()
        if self._ref_count == 0:
            raise RuntimeError(
                "Cannot release an actuator handler more times than it has been "
                "acquired."
            )
        if self._ref_count == 1:
            await self._fail_safe()
            # The handler is about to become inactive, notify the change
            self._any_status_change = True
        # Only release once the actuators are safe, so a failure can be retried
        self._ref_count -= 1

    async def _fail_safe(self) -> None:
        self.reset_timer()
        self._mode = gv.ActuatorMode.automatic
        self._automatic_status = False
        self._automatic_level = 0.0
        self._status = False
        self._level = 0.0
        # Run them concurrently: a remote device that doesn't answer takes several
        #  seconds to time out and should not delay the others
        results = await asyncio.gather(*(
            self._fail_safe_actuator(actuator)
            for actuator in self.get_linked_actuators()
            # Leave alone the ones still managed by another group
            if not self.actuator_hub.is_actuator_linked(actuator, ignore=self)
        ))
        all_safe = all(results)
        self._status_synced = all_safe
        self._level_synced = all_safe
        if all_safe:
            self._cancel_retry()
        else:
            self._schedule_retry()

    async def _fail_safe_actuator(self, actuator: Actuator) -> bool:
        try:
            return await actuator.fail_safe()
        except Exception as e:
            self.logger.error(
                f"Encountered an error while putting {actuator.name} "
                f"({actuator.uid}) in a safe state. {format_error(e)}."
            )
            return False

    def _check_actuator_available(self) -> None:
        if not self.ecosystem.get_actuators(self.group):
            raise RuntimeError(
                f"No actuator '{self.group}' available."
            )

    def _check_active(self) -> None:
        if self._ref_count == 0:
            raise RuntimeError("This actuator is not active.")

    @asynccontextmanager
    async def update_status_transaction(self, allow_inactive: bool = False):
        """A context manager that logs and sends state changes should there be any.

        :param allow_inactive: Whether the context can be used while nothing holds
                               the handler, for example to acquire it.
        """
        async with self._update_lock:
            try:
                self._updating = True
                self._any_status_change = False
                if not allow_inactive:
                    self._check_active()
                yield
            except Exception as e:
                self.logger.error(
                    f"Encountered an error while updating status transaction. "
                    f"{format_error(e)}."
                )
                raise
            finally:
                if self._any_status_change:
                    updated_data = self.as_record(datetime.now(timezone.utc))
                    await self.log_actuator_state(updated_data)
                    await self.schedule_send_actuator_state(updated_data)
                if self._timer is not None:
                    if self._timer.time_left() is None:
                        self.reset_timer()
                self._updating = False

    def _check_update_status_transaction(self) -> None:
        if not self._updating:
            raise RuntimeError(
                "This method should be used in a 'update_status' `async with` block."
            )

    @property
    def mode(self) -> gv.ActuatorMode:
        return self._mode

    async def set_mode(self, value: gv.ActuatorMode) -> None:
        self._check_update_status_transaction()
        validated_value = gv.safe_enum_from_name(gv.ActuatorMode, value)
        if self._mode == validated_value:
            # No need to update
            return
        self._mode = validated_value
        self._any_status_change = True
        self.logger.debug(
            f"{self.group.capitalize()} has been set to "
            f"'{self.mode.name}' mode.")
        if validated_value is gv.ActuatorMode.automatic:
            # Apply the latest automatic target
            await self._apply_automatic_target()

    @staticmethod
    async def _send_commands(
            commands: list[tuple[Actuator, Coroutine[Any, Any, bool]]],
    ) -> list[str]:
        """Send a command to several actuators concurrently, so the ones that are
        slow to answer don't delay the others. Return the actuators that failed."""
        results = await asyncio.gather(
            *(command for _, command in commands), return_exceptions=True)
        # Only raise once all the commands are done
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return [
            f"{actuator.name} ({actuator.uid})"
            for (actuator, _), success in zip(commands, results)
            if not success
        ]

    @property
    def status(self) -> bool:
        return self._status

    async def set_status(self, value: bool) -> bool:
        self._check_update_status_transaction()
        status_change = self._status != value
        if not status_change and self._status_synced:
            # No need to update
            return True
        success = await self._set_status(value)
        if status_change:
            self._any_status_change = True
        return success

    async def _set_status(self, value: bool) -> bool:
        actuators_linked = self.get_linked_actuators()
        # Without any actuator, there is nothing to turn off
        if value and not actuators_linked:
            raise RuntimeError(
                f"{self.group.capitalize()} handler cannot be turned on as it "
                f"has no actuator linked to it."
            )
        self._status = value
        self._status_synced = False
        failed = await self._send_commands([
            (actuator, actuator.turn_on() if value else actuator.turn_off())
            for actuator in actuators_linked
            if isinstance(actuator, SwitchMixin)
        ])
        if failed:
            self.logger.warning(
                f"Could not set all status to '{value}'. The following actuators "
                f"failed: {', '.join(failed)}")
            self._schedule_retry()
            return False
        self._status_synced = True
        if self.synced:
            self._cancel_retry()
        self.logger.debug(
            f"{self.group.capitalize()} has been turned "
            f"{'on' if self.status else 'off'}.")
        return True

    async def turn_on(self) -> None:
        await self.set_status(True)

    async def turn_off(self) -> None:
        await self.set_status(False)

    @property
    def level(self) -> float:
        return self._level

    async def set_level(self, pwm_level: float) -> bool:
        self._check_update_status_transaction()
        level_change = self._level != pwm_level
        if not level_change and self._level_synced:
            # No need to update
            return True
        success = await self._set_level(pwm_level)
        #if level_change:
        #    self._any_status_change = True
        return success

    async def _set_level(self, pwm_level: float) -> bool:
        self._level = pwm_level
        self._level_synced = False
        failed = await self._send_commands([
            (actuator, actuator.set_pwm_level(pwm_level))
            for actuator in self.get_linked_actuators()
            if isinstance(actuator, DimmerMixin)
        ])
        if failed:
            self.logger.warning(
                f"Could not set all the PWM level to '{pwm_level}'. The following actuators "
                f"failed: {', '.join(failed)}")
            self._schedule_retry()
            return False
        self._level_synced = True
        if self.synced:
            self._cancel_retry()
        self.logger.debug(
            f"{self.group.capitalize()}'s PWM level has been set to {pwm_level}%.")
        return True

    async def set_automatic_target(self, status: bool, level: float) -> None:
        """Set the status and level wanted by the Climate and Light subroutines.

        In automatic mode, they are applied right away. In manual mode, they are
        stored and will be applied when the handler will goes back to automatic
        mode.
        """
        self._check_update_status_transaction()
        self._automatic_status = status
        self._automatic_level = level
        if self._mode is gv.ActuatorMode.automatic:
            await self._apply_automatic_target()

    async def _apply_automatic_target(self) -> None:
        await self.set_status(self._automatic_status)
        await self.set_level(self._automatic_level)

    @property
    def synced(self) -> bool:
        return self._status_synced and self._level_synced

    def _schedule_retry(self) -> None:
        if self._retry_timer is not None:
            # A retry is already pending, it will use the latest status and level
            return
        self.logger.info(
            f"Retrying to update {self.group} actuators in {self._retry_delay} "
            f"seconds.")
        self._retry_timer = Timer(self._retry_sync, self._retry_delay)
        # Use an exponential backoff
        self._retry_delay = min(self._retry_delay * 2, RETRY_DELAY_MAX)

    def _cancel_retry(self) -> None:
        if self._retry_timer is not None:
            self._retry_timer.cancel()
        self._retry_timer = None
        # Reset the retry delay
        self._retry_delay = RETRY_DELAY_MIN

    async def resync(self) -> None:
        """Apply the current status and level again. To be called after linked
        actuators have been (re)mounted, as they start turned off."""
        self._cancel_retry()
        async with self._update_lock:
            self._status_synced = False
            self._level_synced = False
        await self._retry_sync()

    async def _retry_sync(self) -> None:
        # Detach the timer
        self._retry_timer = None
        if not self.get_linked_actuators():
            # No hardware to act on, stop here
            return
        try:
            # No need to use `update_status_transaction()`as the status did not
            #  change
            async with self._update_lock:
                if not self.active:
                    await self._fail_safe()
                else:
                    if not self._status_synced:
                        await self._set_status(self._status)
                    if not self._level_synced:
                        await self._set_level(self._level)
        except Exception as e:
            self.logger.error(
                f"Encountered an error while retrying to update {self.group} "
                f"actuators. {format_error(e)}."
            )
            self._schedule_retry()
        else:
            if self.synced:
                self.logger.info(
                    f"All {self.group.capitalize()} actuators are synced to the "
                    f"expected status.")

    @property
    def countdown(self) -> float | None:
        if self._timer is None:
            return None
        return self._timer.time_left()

    def reset_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None

    def increase_countdown(self, delta_time: float) -> None:
        if self._timer is None:
            raise AttributeError("No timer set, you cannot increase the countdown.")
        self.logger.info(f"Increasing timer by {delta_time} seconds.")
        self._timer.modify_countdown(delta_time)

    def decrease_countdown(self, delta_time: float) -> None:
        if self._timer is None:
            raise AttributeError("No timer set, you cannot decrease the countdown.")
        self.logger.info(f"Decreasing timer by {delta_time} seconds.")
        self._timer.modify_countdown(-delta_time)

    async def _turn_to(
            self,
            turn_to: gv.ActuatorModePayload,
            level: float = 100.0,
    ) -> None:
        if turn_to == gv.ActuatorModePayload.automatic:
            # Applies the automatic target
            await self.set_mode(gv.ActuatorMode.automatic)
        elif turn_to == gv.ActuatorModePayload.on:
            await self.set_mode(gv.ActuatorMode.manual)
            await self.set_status(True)
            await self.set_level(level)
        elif turn_to == gv.ActuatorModePayload.off:
            await self.set_mode(gv.ActuatorMode.manual)
            await self.set_status(False)
            await self.set_level(0.0)
        else:
            raise TypeError("`turn_to` is not a valid `gv.ActuatorModePayload`")
        if self._any_status_change:
            self.logger.info(
                f"{self.group.capitalize()} has been turned to "
                f"'{turn_to.name}'.")

    async def _transactional_turn_to(
            self,
            turn_to: gv.ActuatorModePayload,
            level: float = 100,
    ) -> None:
        async with self.update_status_transaction():
            await self._turn_to(turn_to, level)

    async def turn_to(
            self,
            turn_to: gv.ActuatorModePayload,
            level: float = 100,
            countdown: float | None = None,
    ) -> None:
        self._check_update_status_transaction()
        turn_to: gv.ActuatorModePayload = gv.safe_enum_from_name(
            gv.ActuatorModePayload, turn_to)
        if self._timer is not None:
            self.logger.warning(
                f"{self.group.capitalize()}'s timer already set, resetting "
                f"it for {turn_to.name}."
            )
            self.reset_timer()
        if countdown:
            self.logger.info(
                f"{self.group.capitalize()} will be turned to "
                f"'{turn_to.name}' in {countdown} seconds.")
            callback = partial(self._transactional_turn_to, turn_to, level)
            self._timer = Timer(callback, countdown)
        else:
            await self._turn_to(turn_to, level)

    async def _log_actuator_state(
            self,
            data: gv.ActuatorStateRecord,
            db_model: Type[ActuatorRecord] | Type[ActuatorBuffer],
    ) -> None:
        async with self.ecosystem.engine.db.scoped_session() as session:
            session.add(
                db_model(
                    ecosystem_uid=self.ecosystem.uid,
                    type=gv.HardwareType.actuator,
                    group=data.group,
                    timestamp=data.timestamp,
                    active=data.active,
                    mode=data.mode,
                    status=data.status,
                    level=data.level,
                )
            )
            await session.commit()

    async def log_actuator_state(
            self,
            data: gv.ActuatorStateRecord | None = None,
    ) -> None:
        if not self.ecosystem.engine.use_db:
            return
        if data is None:
            data = self.as_record(datetime.now(timezone.utc))
        from gaia.database.models import ActuatorRecord

        await self._log_actuator_state(data, ActuatorRecord)

    async def send_actuator_state(
            self,
            data: gv.ActuatorStateRecord | None = None,
    ) -> None:
        # Check if we use the message broker
        if not self.ecosystem.engine.use_message_broker:
            return
        # Get the actuator data if needed
        if data is None:
            data = self.as_record(datetime.now(timezone.utc))
        # Check whether we can send the actuator data
        sent: bool = False
        try:
            # Can be cancelled if it takes too long
            if self.ecosystem.event_handler.is_connected():
                payload = gv.ActuatorsDataPayload(
                    uid=self.ecosystem.uid,
                    data=[data],
                ).model_dump()
                sent = await self.ecosystem.engine.event_handler.emit(
                    "actuators_data",
                    data=[payload],
                )
        # If the data wasn't sent, and the db is enabled, save the data in the db buffer
        finally:
            if not sent and self.ecosystem.engine.use_db:
                from gaia.database.models import ActuatorBuffer

                await self._log_actuator_state(data, ActuatorBuffer)

    async def schedule_send_actuator_state(
            self,
            data: gv.ActuatorStateRecord | None = None,
    ) -> None:
        if not (
                self._sending_data_task is None
                or self._sending_data_task.done()
        ):
            self.logger.warning(
                "There is already an actuator state sending task running. It "
                "will be cancelled to start a new one."
            )
            self._sending_data_task.cancel()
        task_name = f"{self.ecosystem.uid}-{self.group}_actuator-send_data"
        self._sending_data_task = asyncio.create_task(
            self.send_actuator_state(data), name=task_name)


class ActuatorHub:
    def __init__(self, ecosystem: "Ecosystem") -> None:
        self.ecosystem: Ecosystem = ecosystem
        self.config = ecosystem.config
        self.logger = logging.getLogger(
            f"gaia.engine.{ecosystem.name.replace(' ', '_')}.actuators")
        self._pids: WeakValueDictionary[gv.ClimateParameter, HystericalPID] = \
            WeakValueDictionary()
        self._actuator_handlers: dict[str, ActuatorHandler] = {}

    @property
    def actuator_handlers(self) -> dict[str, ActuatorHandler]:
        return self._actuator_handlers

    @property
    def pids(self) -> WeakValueDictionary[gv.ClimateParameter, HystericalPID]:
        return self._pids

    def get_pid(
            self,
            climate_parameter: gv.ClimateParameter,
    ) -> HystericalPID:
        try:
            return self._pids[climate_parameter]
        except KeyError:
            # TODO: add a way to inject PID parameters from the config
            pid_params = defaults.pid_values.get(climate_parameter) or PIDParameters(5.0, 0.5, 0.1)
            pid = HystericalPID(
                self,
                climate_parameter,
                Kp=pid_params.Kp,
                Ki=pid_params.Ki,
                Kd=pid_params.Kd,
                minimum_output=-100.0,
                maximum_output=100.0,
            )
            # Attach the PID to the actuator hub PIDs store
            self._pids[climate_parameter] = pid
            # The PID is attached to the PIDs store during its init
            return pid

    async def mount_handler(self, actuator_group: str) -> ActuatorHandler:
        actuator_handler = ActuatorHandler(self, actuator_group)
        # Attach the handler to the actuator hub handlers store
        self._actuator_handlers[actuator_group] = actuator_handler
        # The handler is attached to the handlers store during its init
        return actuator_handler

    async def unmount_handler(self, actuator_group: str) -> None:
        actuator_handler = self._actuator_handlers[actuator_group]
        updated_data = actuator_handler.as_record(datetime.now(timezone.utc))
        actuator_handler.reset_timer()
        if actuator_handler._retry_timer is not None:
            actuator_handler._retry_timer.cancel()
        await actuator_handler.log_actuator_state(updated_data)
        await actuator_handler.schedule_send_actuator_state(updated_data)
        del self._actuator_handlers[actuator_group], actuator_handler

    async def mount_needed_handlers(self) -> None:
        """Mount the handlers of the actuator groups not already mounted.

        Call it after the hardware are refreshed and before the subroutines
        are, so they can find the handlers of new groups.
        """
        needed = self.ecosystem.get_actuator_groups_needed()
        for actuator_group in needed - self.actuator_handlers.keys():
            await self.mount_handler(actuator_group)
        for actuator_handler in self.actuator_handlers.values():
            actuator_handler.reset_cached_actuators()

    async def unmount_unneeded_handlers(self) -> None:
        """Unmount the handlers of the actuator groups that are gone.

        Call it after the subroutines are refreshed, so they have released
        the handlers they don't use anymore.
        """
        needed = self.ecosystem.get_actuator_groups_needed()
        for actuator_group in self.actuator_handlers.keys() - needed:
            if self.actuator_handlers[actuator_group].active:
                self.logger.error(
                    f"Actuator group '{actuator_group}' has no hardware anymore "
                    f"but is still used by a subroutine, its handler is kept.")
                continue
            await self.unmount_handler(actuator_group)

    def get_handler(
            self,
            actuator_group: str | gv.HardwareType,
    ) -> ActuatorHandler:
        if isinstance(actuator_group, gv.HardwareType):
            assert actuator_group & gv.HardwareType.actuator
            actuator_group = cast(str, actuator_group.name)
        # The handlers mounted are the source of truth, not the config: a
        #  subroutine must be able to release a group removed from the config
        return self._actuator_handlers[actuator_group]

    def as_dict(self) -> dict[str, gv.ActuatorStateDict]:
        return {
            actuator_group: handler.as_dict()
            for actuator_group, handler in self.actuator_handlers.items()
        }

    def as_records(self) -> list[gv.ActuatorStateRecord]:
        now = datetime.now(timezone.utc)
        return [handler.as_record(now) for handler in self.actuator_handlers.values()]

    def is_actuator_linked(
            self,
            actuator: Actuator,
            ignore: ActuatorHandler | None = None,
    ) -> bool:
        for group, handler in self._actuator_handlers.items():
            if handler is ignore:
                continue
            if group in actuator.groups and handler.active:
                return True
        return False
