from typing import Type

from gaia.exceptions import DeviceError
from gaia.hardware.abc import (
    Actuator, DimmerMixin, SwitchMixin, WebSocketAddressMixin)


class WebSocketActuator(WebSocketAddressMixin, Actuator):
    ...


class WebSocketSwitch(SwitchMixin, WebSocketActuator):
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


class WebSocketDimmer(DimmerMixin, WebSocketActuator):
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
