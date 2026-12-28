import pytest

from gaia import Ecosystem
from gaia.events import ECOSYSTEMS_INFO_PAYLOADS, Events, PayloadName

from tests.contract import snapshots


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ecosystem_config",
    [{
        "hardware": snapshots.SNAPSHOT_HARDWARE,
        "plants": snapshots.SNAPSHOT_PLANTS,
        "climate": snapshots.SNAPSHOT_CLIMATE,
        "weather": snapshots.SNAPSHOT_WEATHER,
    }],
    indirect=True,
    ids=["snapshot_config"],
)
@pytest.mark.parametrize("payload_name", ECOSYSTEMS_INFO_PAYLOADS)
async def test_payload_matches_snapshot(ecosystem: Ecosystem, payload_name: PayloadName):
    # SWe can use a bare `Events` with no dispatcher attached
    events = Events(ecosystem.engine)
    raw_payload = snapshots.generate_payload(events, payload_name)
    payload = snapshots.normalize_payload(payload_name, raw_payload)
    snapshot = snapshots.load_payload(payload_name)

    # Both the payload and the snapshot must be valid for Ouranos
    snapshots.validate_payload(payload_name, payload)
    snapshots.validate_payload(payload_name, snapshot["data"])

    # Compare raw dicts as `gv` models injects missing defaults and ignore
    # extra fields, so comparing parsed models would hide modified fields
    test = {
        "gaia_contract": ecosystem.engine.config.app_config.GAIA_CONTRACT,
        "data": payload,
    } == {
        "gaia_contract": snapshot["gaia_contract"],
        "data": snapshot["data"],
    }
    error_msg = (
        f"The '{payload_name}' payload changed. Run `{snapshots.DUMP_COMMAND}` "
        f"and review the diff: bump `GAIA_CONTRACT` only for a breaking change."
    )
    assert test, error_msg
