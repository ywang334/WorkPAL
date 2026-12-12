"""Idle queues must not decode completed runs and their full model histories."""

import json
from pathlib import Path

import pytest

from packages.adapters.detail_store import DetailStore
from packages.adapters.hardware_store import HardwareStore
from packages.adapters.platform_store import Platform
from packages.adapters.requirements_store import RequirementsStore
from packages.adapters.software_store import SoftwareStore
from packages.adapters.storage import Store
from packages.adapters.strategy_store import StrategyStore


@pytest.mark.parametrize(
    "store_type", [RequirementsStore, StrategyStore, HardwareStore, DetailStore, SoftwareStore]
)
def test_queue_filter_excludes_historical_payload_before_json_decode(tmp_path, store_type):
    db = Store(tmp_path)
    try:
        store = store_type(db, Platform(db, Path(__file__).resolve().parents[1]))
        with db.engine.begin() as conn:
            conn.execute(
                store.records.insert(),
                [
                    dict(
                        id="old",
                        owner_id="owner",
                        task_id="task",
                        kind="run",
                        status="completed",
                        data={},
                    ),
                    dict(
                        id="next",
                        owner_id="owner",
                        task_id="task",
                        kind="run",
                        status="queued",
                        data={"public": {}},
                    ),
                ],
            )
            # Poison only an isolated historical fixture: loading it would fail.
            conn.exec_driver_sql(
                f"UPDATE {store.records.name} SET data=? WHERE id=?", ("not-json", "old")
            )
        assert [row["id"] for row in store.list(kind="run", status="queued")] == ["next"]
        with db.engine.connect() as conn:
            assert store.list(kind="run", status="running", conn=conn) == []
        with pytest.raises(json.JSONDecodeError):
            store.list(kind="run")
    finally:
        db.close()
