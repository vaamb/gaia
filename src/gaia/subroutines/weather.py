from typing import Any, Callable, Coroutine, Mapping, NamedTuple

from apscheduler.triggers.cron import CronTrigger

import gaia_validators as gv

from gaia.actuator_handler import ActuatorHandler, Timer
from gaia.hardware.abc import Actuator
from gaia.subroutines.template import SubroutineTemplate


class PreEventState(NamedTuple):
    status: bool
    level: float
    mode: gv.ActuatorMode


class Weather(SubroutineTemplate[Actuator]):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Routine parameters
        self._active_parameters: dict[gv.WeatherParameter, str] = {}
        self._jobs: set[gv.WeatherParameter] = set()
        # Timers of the running events, and states to restore
        self._timers: dict[str, Timer] = {}
        self._pre_event_states: dict[str, PreEventState] = {}

    async def _routine(self) -> None:
        # Weather uses multiple cron-scheduled jobs rather than a single routine
        raise ValueError

    def _compute_if_manageable(self) -> bool:
        if not self.compute_expected_actuators():
            self.logger.warning(
                "No parameters that could be regulated were found. Disabling "
                "Weather subroutine.")
            return False
        return True

    async def _start(self) -> None:
        self.logger.info(
            "Starting the weather subroutine. Its actions frequency are "
            "determined in the config file")
        expected_parameters = self.compute_expected_actuators().keys()
        for weather_parameter in expected_parameters:
            # Mount actuator handler
            await self._activate_actuator_handler(weather_parameter)
            # Add job
            await self._add_job(weather_parameter)

    async def _stop(self) -> None:
        # Close all jobs
        for weather_parameter in [*self._jobs]:
            await self._remove_job(weather_parameter)
        # Deactivate activated actuator handlers, ending the running events
        for weather_parameter in [*self._active_parameters]:
            await self._inactivate_actuator_handler(weather_parameter)

    @property
    def hardware(self) -> Mapping[str, Actuator]:
        return {
            uid: actuator
            for actuator_group in {*self.compute_expected_actuators().values()}
            for uid, actuator in self.ecosystem.get_actuators(actuator_group).items()
        }

    async def _refresh(self) -> None:
        # Remove all jobs to make sure they will be updated if they changed.
        #  Running events will get restored from their current state, unless
        #  their actuator handler is deactivated
        for weather_parameter in [*self._jobs]:
            await self._remove_job(weather_parameter)
        # Activate and deactivate actuator handlers if required
        expected = self.compute_expected_actuators()
        for weather_parameter, actuator_group in [*self._active_parameters.items()]:
            # Deactivate the parameters removed and the ones linked to another group
            if expected.get(weather_parameter) != actuator_group:
                await self._inactivate_actuator_handler(weather_parameter)
        for weather_parameter in expected.keys() - self._active_parameters.keys():
            await self._activate_actuator_handler(weather_parameter)
        # Reset actuator handlers
        for actuator_group in self._active_parameters.values():
            actuator_handler = self.get_actuator_handler(actuator_group)
            actuator_handler.reset_cached_actuators()
        # Add back jobs
        for weather_parameter in expected:
            await self._add_job(weather_parameter)

    """Routine specific methods"""
    def compute_expected_actuators(self) -> dict[gv.WeatherParameter, str]:
        """Return the actuator groups that should be mounted for the weather events

        The keys are the weather events and the values are the associated actuator
        groups"""
        rv: dict[gv.WeatherParameter, str] = {}
        weather_to_group = self.config.weather_direction_to_group
        for weather_event in self.config.weather:
            actuator_group = weather_to_group.get(weather_event)
            if actuator_group is None:
                self.logger.debug(
                    f"Weather parameter '{weather_event}' has no linked "
                    f"actuator, it will not be managed.")
                continue
            # Make sure the actuator group is available
            if self.ecosystem.get_actuators(actuator_group):
                rv[weather_event] = actuator_group
        return rv

    async def _activate_actuator_handler(self, weather_parameter: gv.WeatherParameter) -> None:
        if weather_parameter in self._active_parameters:
            raise ValueError(
                f"Actuator handler for weather parameter '{weather_parameter}' "
                f"is already mounted"
            )
        actuator_group = self.get_actuator_group_for_parameter(weather_parameter)
        actuator_handler = self.get_actuator_handler(actuator_group)
        async with actuator_handler.update_status_transaction(activation=True):
            await actuator_handler.activate()
        actuator_handler.reset_cached_actuators()
        self._active_parameters[weather_parameter] = actuator_group

    async def _inactivate_actuator_handler(self, weather_parameter: gv.WeatherParameter) -> None:
        if weather_parameter not in self._active_parameters:
            raise ValueError(
                f"Actuator handler for weather parameter '{weather_parameter}' is "
                f"not activated"
            )
        # Use the group activated, the config may have changed since then
        actuator_group = self._active_parameters[weather_parameter]
        actuator_handler = self.get_actuator_handler(actuator_group)
        async with actuator_handler.update_status_transaction(activation=True):
            # Nothing will end a running event once the handler is deactivated
            pre_event_state = self._pop_event(weather_parameter)
            if (
                    pre_event_state is not None
                    and pre_event_state.mode is gv.ActuatorMode.manual
                    and actuator_handler.get_linked_actuators()
            ):
                await self._restore_state(actuator_handler, pre_event_state)
            elif (
                    pre_event_state is not None
                    or actuator_handler.mode is gv.ActuatorMode.automatic
            ):
                await actuator_handler.reset()
            await actuator_handler.deactivate()
        del self._active_parameters[weather_parameter]

    def _pop_event(self, job_name: str, cancel: bool = True) -> PreEventState | None:
        """Cancel a running event and return the state it should restore, if any"""
        timer = self._timers.pop(job_name, None)
        if timer is not None and cancel:
            timer.cancel()
        return self._pre_event_states.pop(job_name, None)

    @staticmethod
    async def _restore_state(
            actuator_handler: ActuatorHandler,
            state: PreEventState,
    ) -> None:
        if state.mode is gv.ActuatorMode.automatic:
            # Going back to automatic mode will apply the latest automatic
            #  target requested by climate subroutine
            await actuator_handler.set_mode(state.mode)
        else:
            await actuator_handler.set_status(state.status)
            await actuator_handler.set_level(state.level)
            await actuator_handler.set_mode(state.mode)

    def _create_job_func(
            self,
            job_name: str,
            actuator_handler: ActuatorHandler,
            duration: float,
            level: float,
    ) -> Callable[[], Coroutine[Any, Any, None]]:
        async def end_event() -> None:
            async with actuator_handler.update_status_transaction():
                # Don't cancel the event, it would cancel the timer running this
                #  very function
                state = self._pop_event(job_name, cancel=False)
                assert state is not None
                self.logger.debug(
                    f"Job for `{job_name}` weather event is over. Restoring actuator "
                    f"handler to {state.status} {state.level} {state.mode}")
                await self._restore_state(actuator_handler, state)

        async def wrapper() -> None:
            self.logger.debug(
                f"Activating job for `{job_name}` weather event. Turning actuator "
                f"handler to {level}")

            async with actuator_handler.update_status_transaction():
                # If the previous event is still running, extend it and keep the
                #  state it has to restore
                previous_timer = self._timers.pop(job_name, None)
                if previous_timer is not None:
                    previous_timer.cancel()
                if job_name not in self._pre_event_states:
                    self._pre_event_states[job_name] = PreEventState(
                        status=actuator_handler.status,
                        level=actuator_handler.level,
                        mode=actuator_handler.mode,
                    )
                await actuator_handler.set_status(True)
                await actuator_handler.set_level(level)
                await actuator_handler.set_mode(gv.ActuatorMode.manual)
                self._timers[job_name] = Timer(end_event, duration)

        return wrapper

    async def _add_job(self, weather_parameter: gv.WeatherParameter) ->  None:
        if weather_parameter in self._jobs:
            raise ValueError(
                f"Job for weather parameter '{weather_parameter}' already exists"
            )
        weather_cfg = self.ecosystem.config.get_weather_config(weather_parameter)
        # Raises a `KeyError` if the actuator handler is not activated
        actuator_group = self._active_parameters[weather_parameter]
        actuator_handler = self.get_actuator_handler(actuator_group)
        # Add the job
        self.logger.debug(f"Creating job for `{weather_parameter}` weather event")
        self.ecosystem.engine.scheduler.add_job(
            func=self._create_job_func(
                weather_parameter, actuator_handler, weather_cfg.duration, weather_cfg.level),
            id=f"{self.ecosystem.uid}-weather_routine-{weather_parameter}",
            name=f"Weather job for {weather_parameter}",
            trigger=CronTrigger.from_crontab(weather_cfg.pattern),
        )
        self._jobs.add(weather_parameter)

    async def _remove_job(self, weather_parameter: gv.WeatherParameter) -> None:
        if weather_parameter not in self._jobs:
            raise ValueError(
                f"Job for weather parameter {weather_parameter} does not exist"
            )
        # Remove the job
        identifier = f"{self.ecosystem.uid}-weather_routine-{weather_parameter}"
        self.ecosystem.engine.scheduler.remove_job(identifier)
        self._jobs.remove(weather_parameter)

    def get_actuator_handler(self, actuator_group: str) -> ActuatorHandler:
        return self.ecosystem.actuator_hub.get_handler(actuator_group)

    def get_actuator_group_for_parameter(self, weather_parameter: gv.WeatherParameter) -> str:
        # Raises `UndefinedParameter` if the weather parameter is not configured
        weather_cfg = self.config.get_weather_config(weather_parameter)
        weather_to_group = self.config.weather_direction_to_group
        try:
            return weather_to_group[weather_cfg.parameter]
        except KeyError:
            raise ValueError(
                f"Weather parameter '{weather_parameter}' has no linked actuator."
            )
