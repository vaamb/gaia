from __future__ import annotations

from asyncio import sleep
from collections import deque
import os
import tempfile
from typing import AsyncIterator, TypedDict

import pytest

from dispatcher import AsyncDispatcher

from gaia.config import BaseConfig, GaiaConfigHelper
from gaia.utils import get_yaml

from .data import engine_uid


class EmitDict(TypedDict):
    event: str
    data: dict | list | str | tuple | None
    room: str
    namespace: str


def create_config_dir(ecosystems_info: dict) -> str:
    """Create a temporary Gaia directory holding the given ecosystems config.
    The caller removes it."""
    config_dir = tempfile.mkdtemp(prefix="gaia-")
    os.mkdir(os.path.join(config_dir, ".cache"))
    with open(os.path.join(config_dir, "ecosystems.cfg"), "w") as file:
        get_yaml().dump(ecosystems_info, file)
    return config_dir


def set_testing_config(config_dir: str) -> None:
    """Set the config used by the tests and by the payload snapshots dump."""
    class Config(BaseConfig):
        TESTING = True
        LOG_TO_STDOUT = False
        VIRTUALIZATION = True
        DIR = config_dir
        ENGINE_UID = engine_uid
        AGGREGATOR_COMMUNICATION_URL = "memory:///"
        CONFIG_WATCHER_PERIOD = 100
        INITIALIZATION_DATA_DELAY = 0.0

        @property
        def SQLALCHEMY_DATABASE_URI(self):
            return "sqlite+aiosqlite://"

        # Make sure routines are only called on purpose
        SENSORS_LOOP_PERIOD = 25.0
        CLIMATE_LOOP_PERIOD = 25.0
        LIGHT_LOOP_PERIOD = 25.0
        PICTURE_TAKING_PERIOD = 25.0
        PICTURE_SENDING_PERIOD = 25.0
        PICTURE_SIZE = (42, 21)

    GaiaConfigHelper.set_config(Config)


def with_config(
        *,
        hardware: dict | None = None,
        climate: dict | None = None,
        weather: dict | None = None,
) -> pytest.MarkDecorator:
    """Parametrize the `ecosystem_config` fixture with the given hardware, climate
    and weather parameters. What is not given is left empty. The test ID lists the
    hardware names, then the climate and weather parameters."""
    hardware_names = [info["name"] for info in (hardware or {}).values()]
    return pytest.mark.parametrize(
        "ecosystem_config",
        [{"hardware": hardware, "climate": climate, "weather": weather}],
        indirect=True,
        ids=["+".join([*hardware_names, *(climate or {}), *(weather or {})])],
    )


def with_hardware(hardware_dict: dict) -> pytest.MarkDecorator:
    """Shortcut for the tests that only need hardware, cf. `with_config()`."""
    return with_config(hardware=hardware_dict)


async def yield_control(iterations: int = 10) -> None:
    """Yield control to the event loop to let background tasks process."""
    for _ in range(iterations):
        await sleep(0)


class MockDispatcher(AsyncDispatcher):
    def __init__(self, namespace: str):
        super().__init__(namespace)
        self.emit_store: deque[EmitDict] = deque()

    async def _listen(self) -> AsyncIterator[bytes]:
        pass  # No used

    async def _publish(self, namespace: str, payload: bytes, ttl: int | None = None,
                       timeout: int | float | None = None) -> None:
        pass  # Short-circuited

    async def _broker_reachable(self) -> bool:
        return True

    async def emit(
            self,
            event: str,
            data: dict | list | str | tuple | None = None,
            to: dict | None = None,
            room: str | None = None,
            namespace: str | None = None,
            ttl: int | None = None,
            **kwargs,
    ):
        self.emit_store.append(
            EmitDict(**{
                "event": event,
                "data": data,
                "room": room,
                "namespace": namespace,
            })
        )

    def clear_store(self):
        self.emit_store.clear()

    async def start(self, *args, **kwargs) -> None:
        self._connected.set()
        self._running.set()

    async def stop(self, *args, **kwargs) -> None:
        self._running.set()
        self._connected.set()
