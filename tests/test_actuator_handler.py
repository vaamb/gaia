from __future__ import annotations

from asyncio import sleep
import math

import pytest

import gaia_validators as gv

from gaia import Ecosystem
from gaia.actuator_handler import ActuatorHandler, Timer
from gaia.events import Events
from gaia.hardware.abc import DimmableSwitchMixin

import tests.data as test_data
from tests.utils import with_config, with_hardware, yield_control


hardware_dict = {
    test_data.light_uid: test_data.light_info,
}


@pytest.mark.asyncio
class TestTimer:
    async def test_timer(self):
        x = False

        async def set_to_true():
            nonlocal x
            x = True

        countdown = 0.05
        timer = Timer(set_to_true, countdown)
        assert math.isclose(timer.time_left(), countdown, abs_tol=0.01)

        await sleep(countdown + 0.1)
        assert x is True


@pytest.mark.asyncio
@with_hardware(hardware_dict)
class TestActuatorHandler:
    async def test_acquire_release_balance(self, light_handler: ActuatorHandler):
        with pytest.raises(RuntimeError, match="should be used in"):
            await light_handler.release()
        # `light_handler` fixture acquires it
        assert light_handler._ref_count == 1

        async with light_handler.update_status_transaction(allow_inactive=True):
            await light_handler.release()
        with pytest.raises(RuntimeError, match="more times than"):
            async with light_handler.update_status_transaction(allow_inactive=True):
                await light_handler.release()
        assert light_handler._ref_count == 0

    async def test_linked_actuators(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]

        linked_actuators = light_handler.get_linked_actuators()

        assert len(linked_actuators) == 1
        assert linked_actuators[0] == light

    async def test_status(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]

        # Test default status
        assert not light_handler.status
        assert (await light.get_status()) is False

        # Test set status True
        async with light_handler.update_status_transaction():
            success = await light_handler.set_status(True)
        assert success
        assert light_handler.status
        assert (await light.get_status()) is True

        # Test set status False
        async with light_handler.update_status_transaction():
            success =await light_handler.set_status(False)
        assert success
        assert not light_handler.status
        assert (await light.get_status()) is False

    async def test_level(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]

        # Test default level
        assert light_handler.level == 0.0
        assert (await light.get_pwm_level()) == 0

        # Test level > 0
        async with light_handler.update_status_transaction():
            success = await light_handler.set_level(42)
        assert success
        assert light_handler.level == 42
        assert (await light.get_pwm_level()) == 42

        # Test level = 0
        async with light_handler.update_status_transaction():
            success = await light_handler.set_level(0)
        assert success
        assert light_handler.level == 0
        assert (await light.get_pwm_level()) == 0.0

    async def test_failed_status_retry(
            self,
            light_handler: ActuatorHandler,
            monkeypatch: pytest.MonkeyPatch,
    ):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]

        async def failing_turn_on() -> bool:
            return False

        monkeypatch.setattr(light, "turn_on", failing_turn_on)
        light_handler._retry_delay = 0.05

        # The handler status is the expected one, but the actuator isn't sync
        async with light_handler.update_status_transaction():
            success = await light_handler.set_status(True)
        assert not success
        assert light_handler.status is True
        assert not light_handler.synced
        assert (await light.get_status()) is False

        # Setting the same status is tried again rather than skipped
        async with light_handler.update_status_transaction():
            success = await light_handler.set_status(True)
        assert not success

        # Once the hardware is back, its status automatically sync with its handler
        monkeypatch.undo()
        await sleep(0.1)
        assert light_handler.synced
        assert (await light.get_status()) is True

    async def test_failed_status_retry_survives_refresh(
            self,
            light_handler: ActuatorHandler,
            monkeypatch: pytest.MonkeyPatch,
    ):
        """In manual mode, the pending retry is the only thing that will turn the
        actuator off, so a config change should not cancel it."""
        ecosystem = light_handler.ecosystem
        light: DimmableSwitchMixin = ecosystem.hardware[test_data.light_uid]
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on)

        async def failing_turn_off() -> bool:
            return False

        with monkeypatch.context() as m:
            m.setattr(light, "turn_off", failing_turn_off)
            light_handler._retry_delay = 0.05
            async with light_handler.update_status_transaction():
                await light_handler.turn_to(gv.ActuatorModePayload.off)
        assert (await light.get_status()) is True

        await ecosystem.refresh_hardware()
        await ecosystem.actuator_hub.mount_needed_handlers()

        await sleep(0.1)
        assert light_handler.synced
        assert (await light.get_status()) is False

    async def test_handler_timer_modification(self, light_handler: ActuatorHandler):
        # Test default countdown
        assert light_handler.countdown is None

        # Test setup countdown
        timer = 0.40
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on, countdown=timer)
        assert math.isclose(light_handler.countdown, timer, abs_tol=0.015)

        # Test setup countdown
        increase = 0.20
        timer += increase  # remaining ~ 0.60 sec
        async with light_handler.update_status_transaction():
            light_handler.increase_countdown(increase)
        assert math.isclose(light_handler.countdown, timer, abs_tol=0.015)

        # Test decrease countdown
        decrease = 0.30
        timer -= decrease  # remaining ~ 0.30 sec
        async with light_handler.update_status_transaction():
            light_handler.decrease_countdown(decrease)
        assert math.isclose(light_handler.countdown, timer, abs_tol=0.015)

        # Test sleep, remaining above 0
        decrease = 0.05
        timer -= decrease  # remaining ~ 0.25 sec
        await sleep(decrease)
        assert math.isclose(light_handler.countdown, timer, abs_tol=0.015)

        # Test sleep, remaining under 0
        decrease = 0.30
        timer -= decrease  # remaining ~ -0.05 sec
        assert timer < 0
        await sleep(decrease)
        assert not light_handler.countdown  # Either None or 0.0

    async def test_handler_timer_reset(self, light_handler: ActuatorHandler):
        # Test reset timer
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on, countdown=1.0)

        await yield_control()
        assert light_handler.countdown > 0.0

        async with light_handler.update_status_transaction():
            light_handler.reset_timer()
        assert light_handler.countdown is None

    async def test_turn_to(
            self,
            light_handler: ActuatorHandler,
            registered_events_handler: Events,
    ):
        # Test default state
        assert light_handler.status is False
        assert light_handler.mode is gv.ActuatorMode.automatic

        # Test turn on
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on)
        assert light_handler.status is True
        assert light_handler.mode is gv.ActuatorMode.manual

        await yield_control()  # Allow the send data task to be processed
        event_payload = registered_events_handler.dispatcher.emit_store.popleft()
        assert event_payload["event"] == "actuators_data"
        ecosystem_payload: gv.ActuatorsDataPayloadDict = event_payload["data"][0]
        assert ecosystem_payload["uid"] == test_data.ecosystem_uid
        actuator_payload = gv.ActuatorStateRecord(*ecosystem_payload["data"][0])

        assert actuator_payload.type == gv.HardwareType.actuator
        assert actuator_payload.group == light_handler.group
        assert actuator_payload.active is True
        assert actuator_payload.mode == gv.ActuatorMode.manual
        assert actuator_payload.status is True

        # Test turn off
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.off)
        assert light_handler.status is False
        assert light_handler.mode is gv.ActuatorMode.manual

        await yield_control()  # Allow the send data task to be processed
        event_payload = registered_events_handler.dispatcher.emit_store.popleft()
        ecosystem_payload: gv.ActuatorsDataPayloadDict = event_payload["data"][0]
        actuator_payload = gv.ActuatorStateRecord(*ecosystem_payload["data"][0])

        assert actuator_payload.type == gv.HardwareType.actuator
        assert actuator_payload.group == light_handler.group
        assert actuator_payload.active is True
        assert actuator_payload.mode == gv.ActuatorMode.manual
        assert actuator_payload.status is False

        # Test turn automatic
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.automatic)
        # Light handler status changes throughout the day, cannot test it
        assert light_handler.mode is gv.ActuatorMode.automatic

        await yield_control()  # Allow the send data task to be processed
        event_payload = registered_events_handler.dispatcher.emit_store.popleft()
        ecosystem_payload: gv.ActuatorsDataPayloadDict = event_payload["data"][0]
        actuator_payload = gv.ActuatorStateRecord(*ecosystem_payload["data"][0])

        assert actuator_payload.type == gv.HardwareType.actuator
        assert actuator_payload.group == light_handler.group
        assert actuator_payload.active is True
        assert actuator_payload.mode == gv.ActuatorMode.automatic
        assert actuator_payload.status is False

        # Test countdown
        countdown = 0.02
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on, countdown=countdown)
        assert light_handler.mode is gv.ActuatorMode.automatic  # Make sure it hasn't changed yet
        assert math.isclose(light_handler.countdown, countdown, abs_tol=0.001)

        await sleep(countdown + 0.01)  # Allow the countdown to finish
        assert light_handler.status is True
        assert light_handler.mode is gv.ActuatorMode.manual

        await yield_control()  # Allow the send data task to be processed
        event_payload = registered_events_handler.dispatcher.emit_store.popleft()
        ecosystem_payload: gv.ActuatorsDataPayloadDict = event_payload["data"][0]
        actuator_payload = gv.ActuatorStateRecord(*ecosystem_payload["data"][0])

        assert actuator_payload.type == gv.HardwareType.actuator
        assert actuator_payload.group == light_handler.group
        assert actuator_payload.active is True
        assert actuator_payload.mode == gv.ActuatorMode.manual
        assert actuator_payload.status is True

    async def test_turn_off_dimmer(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]

        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on, level=42.0)
        assert (await light.get_pwm_level()) == 42.0

        # Ouranos doesn't send any level, so "off" comes with the default one
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.off, level=100.0)
        assert light_handler.level == 0.0
        assert (await light.get_status()) is False
        assert (await light.get_pwm_level()) == 0.0

    async def test_automatic_target(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]

        # In automatic mode, the target is applied right away
        async with light_handler.update_status_transaction():
            await light_handler.set_automatic_target(True, 42.0)
        assert light_handler.status is True
        assert light_handler.level == 42.0
        assert (await light.get_status()) is True

        # In manual mode, the target is only stored
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.off, level=0.0)
            await light_handler.set_automatic_target(True, 21.0)
        assert light_handler.status is False
        assert light_handler.level == 0.0
        assert light_handler._automatic_status is True
        assert light_handler._automatic_level == 21.0

        # Going back to automatic applies the latest target
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.automatic)
        assert light_handler.status is True
        assert light_handler.level == 21.0
        assert (await light.get_status()) is True

        # Releasing the handler clears the target, so it is not applied again later
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on)
            await light_handler.release()
        assert light_handler.mode is gv.ActuatorMode.automatic
        assert light_handler.status is False
        assert light_handler.level == 0.0
        assert light_handler._automatic_status is False
        assert light_handler._automatic_level == 0.0
        assert (await light.get_status()) is False

    async def test_hold_dropped_by_last_release(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]
        async with light_handler.update_status_transaction():
            await light_handler.acquire()
            await light_handler.set_automatic_target(True, 21.0)
            await light_handler.turn_to(gv.ActuatorModePayload.on, level=42.0)

        assert light_handler.status is True
        assert light_handler.level == 42.0

        # The regulating subroutine leaves: the light handler is still held by
        #  the fixture
        async with light_handler.update_status_transaction():
            await light_handler.set_automatic_target(False, 0.0)
            await light_handler.release()
        assert light_handler.mode is gv.ActuatorMode.manual
        assert (await light.get_pwm_level()) == 42.0

        # Nothing manages the light handler anymore, it falls back to its fail-safe state
        async with light_handler.update_status_transaction():
            await light_handler.release()
        assert not light_handler.active
        assert light_handler.mode is gv.ActuatorMode.automatic
        assert light_handler.status is False
        assert (await light.get_status()) is False
        assert (await light.get_pwm_level()) == 0.0

    async def test_release_turns_off_out_of_sync_actuator(self, light_handler: ActuatorHandler):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]
        # Turned on without the handler knowing
        await light.turn_on()
        assert light_handler.status is False

        async with light_handler.update_status_transaction():
            await light_handler.release()
        assert (await light.get_status()) is False

    async def test_failed_release_is_retried(
            self,
            light_handler: ActuatorHandler,
            monkeypatch: pytest.MonkeyPatch,
            caplog: pytest.LogCaptureFixture,
    ):
        light: DimmableSwitchMixin = light_handler.ecosystem.hardware[test_data.light_uid]
        async with light_handler.update_status_transaction():
            await light_handler.turn_to(gv.ActuatorModePayload.on)

        async def turn_off(self) -> bool:
            raise OSError("The bus is down")

        with monkeypatch.context() as m:
            m.setattr(type(light), "turn_off", turn_off)
            async with light_handler.update_status_transaction():
                await light_handler.release()
        assert "The bus is down" in caplog.text
        # The handler is released, but the light is still on
        assert not light_handler.active
        assert not light_handler.synced
        assert light_handler._retry_timer is not None
        assert (await light.get_status()) is True

        light_handler._retry_timer.cancel()
        await light_handler._retry_sync()
        assert light_handler.synced
        assert (await light.get_status()) is False

    async def test_release_without_actuator(self, light_handler: ActuatorHandler):
        async with light_handler.update_status_transaction():
            await light_handler.set_automatic_target(True, 42.0)
        await light_handler.ecosystem.remove_hardware(test_data.light_uid)
        assert light_handler.status is True

        # Turning off doesn't raise ...
        async with light_handler.update_status_transaction():
            await light_handler.set_automatic_target(False, 0.0)
        assert light_handler.status is False
        # ... But turning on does
        with pytest.raises(RuntimeError, match="no actuator linked"):
            async with light_handler.update_status_transaction():
                await light_handler.set_automatic_target(True, 42.0)
        assert light_handler.status is False

        # The handler can be still be released
        async with light_handler.update_status_transaction():
            await light_handler.release()
        assert not light_handler.active


@pytest.mark.asyncio
@with_config(
    hardware={test_data.humidifier_uid: test_data.humidifier_info},
    weather={"rain": test_data.rain_cfg},
)
async def test_release_shared_actuator(ecosystem: Ecosystem):
    """An actuator still managed through another group is left alone"""
    humidifier = ecosystem.hardware[test_data.humidifier_uid]
    handlers = [
        ecosystem.actuator_hub.actuator_handlers.get(group)
        or await ecosystem.actuator_hub.mount_handler(group)
        for group in ("rainer", "fogger")
    ]
    for handler in handlers:
        async with handler.update_status_transaction(allow_inactive=True):
            await handler.acquire()
            await handler.turn_to(gv.ActuatorModePayload.on)

    # Releasing a handler still held doesn't trigger the fail-safe ...
    async with handlers[0].update_status_transaction():
        await handlers[0].release()
    assert (await humidifier.get_status()) is True

    # ... but the last release triggers the fail-safe
    async with handlers[1].update_status_transaction():
        await handlers[1].release()
    assert (await humidifier.get_status()) is False


@pytest.mark.asyncio
@with_hardware({
    test_data.ws_switch_uid: test_data.ws_switch_info,
    test_data.ws_dimmer_uid: test_data.ws_dimmer_info,
})
async def test_unreachable_devices(ecosystem: Ecosystem, caplog: pytest.LogCaptureFixture):
    """The remote devices never connects. That should be logged and retried later,
    without raising
    """
    for group in ("fogger", "dehumidifier"):
        caplog.clear()
        handler = ecosystem.actuator_hub.get_handler(group)
        async with handler.update_status_transaction(allow_inactive=True):
            await handler.acquire()
            await handler.turn_to(gv.ActuatorModePayload.on)
        assert "Could not connect" in caplog.text
        assert not handler.synced
        assert handler._retry_timer is not None

        async with handler.update_status_transaction(allow_inactive=True):
            await handler.release()
        # Don't let the retry outlive the test
        handler._cancel_retry()
