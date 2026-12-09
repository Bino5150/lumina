"""Prime intake must remain restorable through the actual export/restore path."""

from contextlib import closing
from datetime import datetime
import sqlite3

from core import agent_backup_restore as restore_engine
from comms.wire_prime_intake import PrimeIntakeStore
from test_agent_backup_restore_02 import source, target, restore, _build_v2  # noqa: F401 fixtures
from test_wire_prime_intake_01 import canonical_event


def populated(source, tmp_path):
    data, _ = source
    store = PrimeIntakeStore(data / "memory/lumina.db")
    request = {"version": 1, "summary": "Review compiler evidence",
               "requested_action": "Read the evidence and propose a change, pending authorization.",
               "evidence_refs": ["/tmp/compiler.json"], "task_ref": "WIRE-REGRESSION"}
    pending = store.enqueue(tmp_path / "relay", canonical_event(), request)
    store.record_ack(pending["intake_id"], 7)
    dismissed = store.enqueue(tmp_path / "relay", canonical_event(mid=6, aid="b" * 32), request)
    store.dismiss(dismissed["intake_id"])
    return store, [pending["intake_id"], dismissed["intake_id"]]


def test_lazy_intake_schema_has_only_restore_supported_literal_defaults(source, tmp_path):
    store, ids = populated(source, tmp_path)
    with closing(sqlite3.connect(store.path)) as conn:
        assert restore_engine._non_literal_defaults(conn) == []
    for key in ids:
        assert datetime.fromisoformat(store.get(key)["created_at"].replace("Z", "+00:00")).tzinfo


def test_real_export_then_restore_preserves_populated_prime_intake(source, target, tmp_path):
    store, ids = populated(source, tmp_path)
    before = [store.get(key) for key in ids]
    archive = _build_v2(source, tmp_path / "prime-intake-export.zip")
    data, install = target
    plan, receipt = restore(archive, data, install)
    assert plan["status"] == "ready"
    assert restore_engine.verify_restored_root(data, receipt)["passed"] is True
    restored = PrimeIntakeStore(data / "memory/lumina.db")
    assert [restored.get(key) for key in ids] == before
    assert restored.snapshot()[1] == 1
    assert restored.get(ids[0])["source"]["owner"] is False
    assert restored.get(ids[0])["state"] == "needs_review"
    assert restored.get(ids[1])["state"] == "dismissed"
