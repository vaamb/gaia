from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
from typing import Any, Callable

import orjson

import gaia_validators as gv

from dispatcher.serializer import json_dumps, json_loads

from gaia import Engine
from gaia.config import EngineConfig
from gaia.events import (
    ECOSYSTEMS_INFO_PAYLOADS, Events, payload_classes_dict, PayloadName)

from tests import data as test_data
from tests.utils import create_config_dir, set_testing_config


PAYLOADS_DIR = Path(__file__).parent / "payloads"
DUMP_COMMAND = "uv run python -m tests.contract.snapshots"

# We need enough hardware to mount a handler for both climate and weather groups
SNAPSHOT_HARDWARE: dict[str, gv.AnonymousHardwareConfigDict] = {
    test_data.sensor_uid: test_data.sensor_info,
    test_data.light_uid: test_data.light_info,
    test_data.heater_uid: test_data.heater_info,
    test_data.humidifier_uid: test_data.humidifier_info,
}
SNAPSHOT_PLANTS: dict[str, gv.AnonymousPlantConfigDict] = {
    test_data.plant_uid: test_data.plant_info,
}
SNAPSHOT_CLIMATE: dict[str, gv.AnonymousClimateConfigDict] = test_data.climate_cfg
SNAPSHOT_WEATHER: dict[str, gv.AnonymousWeatherConfigDict] = test_data.weather_cfg

FIXED_TIMESTAMP = "2000-01-01T00:00:00+00:00"


# ---------------------------------------------------------------------------
#   Pin variable fields
# ---------------------------------------------------------------------------
_RECORD_GROUP = gv.ActuatorStateRecord._fields.index("group")
_RECORD_TIMESTAMP = gv.ActuatorStateRecord._fields.index("timestamp")


def _normalize_actuators_data(payloads: list[dict]) -> None:
    for payload in payloads:
        for record in payload["data"]:
            record[_RECORD_TIMESTAMP] = FIXED_TIMESTAMP
        # Handlers are stored in a set, their order might change between runs
        payload["data"].sort(key=lambda record: record[_RECORD_GROUP])


# List every field that can change between two runs
VARIABLE_FIELDS: dict[PayloadName, Callable[[Any], None]] = {
    "actuators_data": _normalize_actuators_data,
}


# ---------------------------------------------------------------------------
#   Utils
# ---------------------------------------------------------------------------
def generate_payload(events: Events, payload_name: PayloadName) -> Any:
    return events.get_payload(payload_name)

def normalize_payload(payload_name: PayloadName, payload: Any) -> Any:
    # Round-trip the payload through the dispatcher serializer, so it is exactly
    # what Ouranos receives, then normalize its volatile fields
    round_tripped = json_loads(json_dumps(payload))
    normalizer = VARIABLE_FIELDS.get(payload_name)
    if normalizer is not None:
        normalizer(round_tripped)
    return round_tripped


def get_snapshot_path(payload_name: PayloadName) -> Path:
    return PAYLOADS_DIR / f"{payload_name}.json"


def dump_payload(
        payload_name: PayloadName,
        payload: Any,
        gaia_contract: int,
        snapshot_path: Path,
) -> None:
    snapshot = {
        "gaia_contract": gaia_contract,
        "event": payload_name,
        "data": payload,
    }
    content = orjson.dumps(snapshot, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS)
    snapshot_path.write_bytes(content + b"\n")


def load_payload(payload_name: PayloadName) -> dict:
    return orjson.loads(get_snapshot_path(payload_name).read_bytes())


def validate_payload(payload_name: PayloadName, payload: Any) -> None:
    # Validate the payload with the `gv` model, as done by Ouranos on receipt
    payload_class = payload_classes_dict[payload_name]
    if isinstance(payload, list):
        for ecosystem_payload in payload:
            payload_class.model_validate(ecosystem_payload)
    else:
        payload_class.model_validate(payload)


# ---------------------------------------------------------------------------
#   Dump
# ---------------------------------------------------------------------------
async def dump() -> None:
    """Build an engine with the testing config, and dump every payload sent by
    `Events.send_ecosystems_info()`.
    """
    ecosystems_info = test_data.get_ecosystem_info(
        SNAPSHOT_HARDWARE, SNAPSHOT_PLANTS, SNAPSHOT_CLIMATE, SNAPSHOT_WEATHER)
    config_dir = create_config_dir(ecosystems_info)
    try:
        set_testing_config(config_dir)
        engine_config = EngineConfig()
        await engine_config.initialize_configs()
        engine = await Engine.initialize(engine_config=engine_config)
        ecosystem = engine.get_ecosystem(test_data.ecosystem_uid)
        try:
            ecosystem.virtual_self.start()
            await ecosystem.initialize_hardware()
            await ecosystem.actuator_hub.mount_needed_handlers()

            events = Events(engine)
            gaia_contract = engine.config.app_config.GAIA_CONTRACT
            for payload_name in ECOSYSTEMS_INFO_PAYLOADS:
                raw_payload = generate_payload(events, payload_name)
                payload = normalize_payload(payload_name, raw_payload)
                validate_payload(payload_name, payload)
                snapshot_path = get_snapshot_path(payload_name)
                dump_payload(payload_name, payload, gaia_contract, snapshot_path)
                print(f"Dumped '{payload_name}' to {snapshot_path}")
        finally:
            await ecosystem.terminate_hardware()
            await ecosystem.actuator_hub.unmount_unneeded_handlers()
            await engine.terminate()
    finally:
        shutil.rmtree(config_dir)


if __name__ == "__main__":
    asyncio.run(dump())
