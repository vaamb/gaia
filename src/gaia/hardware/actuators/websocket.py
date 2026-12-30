from asyncio import timeout
from typing import Type

from gaia.exceptions import DeviceError
from gaia.hardware.abc import (
    Actuator, DimmerMixin, SwitchMixin, WebSocketAddressMixin)


# Don't overspend time on termination when a connected device doesn't answer
FAIL_SAFE_TIMEOUT: float = 5.0


# /!\ Must come before other type mixins in the bases of its subclasses, so its
#  `fail_safe()` method wraps theirs
class WebSocketActuator(WebSocketAddressMixin, Actuator):
    async def fail_safe(self) -> bool:
        try:
            async with timeout(FAIL_SAFE_TIMEOUT):
                return await super().fail_safe()
        except TimeoutError:
            self._logger.warning(
                f"The device did not confirm its fail-safe state within "
                f"{FAIL_SAFE_TIMEOUT} seconds")
            return False


class WebSocketSwitch(WebSocketActuator, SwitchMixin):
    async def turn_on(self) -> bool:
        try:
            return await self._execute_action(
                {"action": "turn_actuator", "data": "on"},
                "Failed to turn on the switch"
            )
        except (ConnectionError, DeviceError):
            return False

    async def turn_off(self) -> bool:
        try:
            return await self._execute_action(
                {"action": "turn_actuator", "data": "off"},
                "Failed to turn off the switch"
            )
        except (ConnectionError, DeviceError):
            return False

    async def get_status(self) -> bool:
        return await self._execute_action(
            {"action": "get_status"},
            "Failed to get status"
        )


class WebSocketDimmer(WebSocketActuator, DimmerMixin):
    async def set_pwm_level(self, level) -> bool:
        try:
            return await self._execute_action(
                {"action": "set_level", "data": level},
                f"Failed to set the level to {level}"
            )
        except (ConnectionError, DeviceError):
            return False

    async def get_pwm_level(self) -> int | float:
        return await self._execute_action(
            {"action": "get_pwm_level"},
            "Failed to get PWM level"
        )


websocket_actuator_models: dict[str, Type[WebSocketActuator]] = {
    hardware.__name__: hardware
    for hardware in [
        WebSocketDimmer,
        WebSocketSwitch,
    ]
}
