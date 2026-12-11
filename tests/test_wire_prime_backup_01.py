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


def test_real_agent_backup_preserves_execution_and_full_outcome_receipt(source, target, tmp_path):
    import json
    from comms.wire_prime_execution_store import PrimeExecutionStore
    from comms.wire_prime_execution import PrimeExecution
    from test_wire_prime_dispatch_01 import Wire, enqueue, report
    data, _ = source
    prefs_path = data / 'memory/prefs.json'
    prefs = json.loads(prefs_path.read_text())
    prefs['wire_prime_execution'] = True
    prefs_path.write_text(json.dumps(prefs))
    store = PrimeExecutionStore(data / 'memory/lumina.db')
    wire = Wire(tmp_path / 'relay')
    enqueue(store, wire)
    engine = PrimeExecution(store, wire, enabled=lambda: True,
                            session_id=lambda: 'prime-session', artifact_dir=tmp_path/'reports')
    execution = engine.tick(idle=True)
    engine.started(execution, chat_id=42)
    engine.root_finished(execution, report())
    engine.tick(idle=True)
    before, events = store.execution_get(execution.execution_id), store.events(execution.execution_id)
    assert before['phase'] == 'finished'
    with closing(sqlite3.connect(store.path)) as conn:
        assert restore_engine._non_literal_defaults(conn) == []
    archive = _build_v2(source, tmp_path / 'prime-execution-export.zip')
    restored_data, install = target
    plan, receipt = restore(archive, restored_data, install)
    assert plan['status'] == 'ready'
    assert restore_engine.verify_restored_root(restored_data, receipt)['passed'] is True
    restored = PrimeExecutionStore(restored_data / 'memory/lumina.db')
    assert restored.execution_get(execution.execution_id) == before
    assert restored.events(execution.execution_id) == events
    assert restored.execution_get(execution.execution_id)['details']['full_report']['response'] == report()
    assert 'wire_prime_execution' not in json.loads((restored_data/'memory/prefs.json').read_text())
    engine.close()


def test_prime_execution_activation_is_classified_installation_local():
    import json
    from core import agent_backup_export
    cleaned, counts = agent_backup_export._scrub_preferences_counts(b'{"wire_prime_execution":true}')
    assert 'wire_prime_execution' not in json.loads(cleaned)
    assert counts == {'omitted': 1, 'unclassified': 0, 'destination_local': 1}
