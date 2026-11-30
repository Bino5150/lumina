"""
TEST-DATA-ISOLATION-01: the module-level code below (not a fixture) is what
actually keeps the suite from touching the owner's real Lumina state
(~/.local/share/lumina/*, ~/.config/lumina/*). It has to run here, at
conftest.py's own import, rather than in even an autouse session fixture --
config.py resolves DATA_DIR (and every *_PATH/*_DIR constant derived from
it: prefs.json, the shared sqlite DB behind chat/Palace/Knowledge
Base/Skills/checkpoints, telemetry, the idempotency ledger, project
bindings, custom tools) exactly once, from the LUMINA_DATA_DIR env var, the
first time anything does `import config` -- and pytest imports every test
module (many of which `import config` at their own top level) during
collection, before any fixture, autouse or not, has had a chance to run.
This mirrors a fix already proven for the eval harness (eval/run_eval.py's
own "CRITICAL" comment, eval/scratch_dir.py) after a stale prefs.json there
once silently contaminated two already-cited eval runs -- the pytest suite
had no equivalent guard at all until TEST-DATA-ISOLATION-01.

core/secrets.py's credentials.json is hardcoded outside DATA_DIR entirely
(by design -- see that module's docstring), so it needs its own env var,
LUMINA_SECRETS_PATH, set below for the same import-time reason: config.py
itself reads get_secret("custom_api_key") at its own module level, so even
this needs to be in place before the first `import config` anywhere, not
just isolated per-test.

core/test_isolation.py is the second, independent layer: persistence.py,
secrets.py and db.py each refuse outright if a resolved path still lands in
the real owner-data roots while LUMINA_TESTING=1, catching a rogue
monkeypatch or a symlinked test root even if the isolation below were ever
removed or bypassed.

Per-test isolation (tmp_path-scoped PREFS_PATH/DATA_DIR/etc. via
monkeypatch, already used throughout this suite) still matters and is
unaffected by this file -- this is a backstop for tests that don't bother,
not a replacement for tests that already isolate themselves more tightly.
"""
import os
import shutil
import sys
import tempfile

_TEST_DATA_ROOT = tempfile.mkdtemp(prefix="lumina-pytest-")
os.environ["LUMINA_DATA_DIR"] = _TEST_DATA_ROOT
os.environ["LUMINA_SECRETS_PATH"] = os.path.join(_TEST_DATA_ROOT, "credentials.json")
# SUBSCRIPTION-PLAN-BACKENDS-01C: ChatGPT session custody lives outside the
# data dir (OS-local, ~/.config/lumina/chatgpt by default) -- isolate it the
# same way, before anything can import core.chatgpt_auth.
os.environ["LUMINA_CHATGPT_AUTH_DIR"] = os.path.join(_TEST_DATA_ROOT, "chatgpt_auth")
# TELEGRAM-OWNER-INBOUND-WAKE-01: the single-consumer Telegram poller lock
# lives in the per-user runtime dir ($XDG_RUNTIME_DIR/lumina), shared with a
# real Lumina on this machine -- never let a test take or probe that one.
os.environ["LUMINA_RUNTIME_DIR"] = os.path.join(_TEST_DATA_ROOT, "runtime")
# BROWSER-COMPANION-MULTIVERSAL-01: the Chrome Companion root is per body and
# lives OUTSIDE the data dir (default ~/.local/share/lumina-companion/<lineage>/state).
# A test that builds an owner agent must never see -- or start a hub for -- the
# real machine's companion, so point the default at a path that does not exist
# (a sibling of the data dir, never inside it, which the soul guard would refuse).
os.environ["LUMINA_COMPANION_ROOT"] = _TEST_DATA_ROOT + "-companion"
os.environ["LUMINA_TESTING"] = "1"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "castle_walls_evidence: CASTLE-WALLS-ADVERSARIAL-01's frozen historical "
        "evidence corpus (tests/test_castle_walls_adversarial_c*.py). These files "
        "are never edited and are NOT part of the normal pass/fail gate -- see "
        "pytest_collection_modifyitems below.",
    )


_CASTLE_WALLS_PYSIDE6_GATED_EVIDENCE_FILES = frozenset({
    "test_castle_walls_adversarial_c2.py",
    "test_castle_walls_adversarial_c6.py",
})


def pytest_ignore_collect(collection_path, config):
    """CASTLE-WALLS-CLOSURE-01 CI-COLLECTION-REPAIR -- exactly two files in
    the frozen tests/test_castle_walls_adversarial_c*.py corpus (c2, c6)
    import ui.main_window at module level with no pytest.importorskip
    guard, unlike every one of the ~20 other test files in this suite
    that do the identical import (all of which DO have that guard --
    e.g. tests/test_chat_startup_restore_01.py). CI's own
    .github/workflows/tests.yml deliberately never installs PySide6 (see
    that file's own top comment), so those two files hard-crash pytest's
    COLLECTION phase there with ModuleNotFoundError -- not a test
    failure, a failure before any test runs at all -- while every other
    GUI-dependent file gracefully reports "skipped".

    The established, accepted-history fix for a PySide6-shaped CI gap is
    always pytest.importorskip("PySide6") (see git history: 0bf34ce,
    fe5c69a) -- but these two specific files are frozen historical
    evidence, preserved byte-for-byte on purpose (see
    pytest_collection_modifyitems below), so that guard cannot be added
    inside them without changing their content and breaking every prior
    SHA-256 attestation of them. This hook reproduces exactly what that
    guard would have done -- skip collecting the file, gracefully, only
    when PySide6 is genuinely unavailable -- from outside the frozen
    files instead of inside them. A PySide6-having environment (e.g. a
    developer machine with the full app installed) is completely
    unaffected: this only ever returns True when QApplication is None."""
    if QApplication is not None:
        return None
    if collection_path.name in _CASTLE_WALLS_PYSIDE6_GATED_EVIDENCE_FILES:
        return True
    return None


def pytest_collection_modifyitems(config, items):
    """CASTLE-WALLS-REPAIR-01 -- the five test_castle_walls_adversarial_c*.py
    files are a deliberately frozen historical record of a confirmed-
    vulnerable state (CANNONFIRE), preserved byte-for-byte as evidence.
    Repairing the underlying bugs makes several of their own assertions
    start failing ON PURPOSE -- that failure IS the proof the fix landed,
    exactly as those files' own docstrings say ("these tests record
    current behavior; they deliberately do not repair any boundary").

    This hook never edits those files -- it only tags their tests at
    collection time so the distinction is structurally unmistakable rather
    than something a future engineer has to rediscover from a comment:
        pytest -m "not castle_walls_evidence"   -- the normal, real gate
        pytest -m castle_walls_evidence         -- the frozen corpus alone,
                                                    reported separately
    Repaired-state regression coverage for every CANNON-0x finding lives in
    separate, ordinarily-gated test files/functions -- this marker exists
    so the frozen corpus's expected reds are never mistaken for a broken
    build in ordinary CI output.
    """
    for item in items:
        if "test_castle_walls_adversarial_c" in str(item.fspath):
            item.add_marker(pytest.mark.castle_walls_evidence)


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_data_root():
    """Best-effort removal of the whole-session scratch data dir at the end
    of the run. Failure to clean up is not a safety issue (it's still a
    throwaway /tmp dir, never owner state) so this never raises."""
    yield
    shutil.rmtree(_TEST_DATA_ROOT, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _retained_qapplication():
    """CODING-08R.1C: guarantee one QApplication survives for the whole
    pytest session, independent of which tests are selected or in what
    order.

    Without a live QApplication anywhere in the process, PySide6's C++-side
    static teardown at interpreter exit can destroy a still-queued
    QQueuedMetaCallEvent left behind by any test that imports ui.main_window
    (test_emergency_stop_ui.py, test_operator_stop_ui.py,
    test_compaction_trigger.py, etc.) — destroying it calls back into Python
    (PyGILState_Ensure) after the interpreter has already finalized, which
    segfaults (native exit 139) *after* every test has already reported
    passed. Confirmed reproducible with several of those files run in
    isolation or in a subset that happens not to include one of the ~20
    files that already build their own local QApplication (e.g.
    test_review_panel.py's `qapp` fixture); confirmed to disappear the
    moment any real QApplication exists earlier in the same process.

    This mirrors the ad hoc `QApplication.instance() or QApplication([])`
    pattern already duplicated across those ~20 files (none of which ever
    tear it down either) — centralizing it here just guarantees it exists
    *before* the first test runs, regardless of selection, rather than
    depending on some other file happening to have created one first.
    """
    if QApplication is None:
        yield
        return
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _per_test_idempotency_ledger(tmp_path, monkeypatch):
    """TELEGRAM-OWNER-INBOUND-WAKE-01: inbound Telegram text is claimed
    durably (at most once) in core.idempotency's ledger.db, keyed by chat
    and message id. Many tests reuse the same fake message id, so each test
    gets its own ledger -- otherwise a later test's message would be dropped
    as a redelivery of an earlier test's. A test that sets LEDGER_PATH
    itself still wins (its monkeypatch runs after this one)."""
    from core import idempotency
    monkeypatch.setattr(idempotency, "LEDGER_PATH", str(tmp_path / "ledger.db"))


@pytest.fixture(autouse=True)
def _per_test_dispatch_ledger(tmp_path, monkeypatch):
    """PULSE-TRANSPORT-COST-GUARD-01: every test gets its own dispatch ledger
    (created lazily on first dispatch), under a folder of its own so a test
    that builds restore_history/ in tmp_path never reads as a restored root
    to the ledger. A test that sets LEDGER_PATH itself still wins."""
    from core import dispatch_ledger
    dispatch_ledger.reset_for_tests()
    monkeypatch.setattr(dispatch_ledger, "LEDGER_PATH",
                        str(tmp_path / "pulse-ledger-root" / "ledger" / "dispatch_ledger.db"))
    yield
    dispatch_ledger.reset_for_tests()


@pytest.fixture(autouse=True)
def _drain_qt_events_after_each_test(_retained_qapplication):
    """CODING-08R.1C: process any events left queued by the test that just
    ran, before the next one starts.

    Retaining one QApplication for the whole session (above) fixes the
    exit-139 teardown crash, but it also means a queued cross-thread or
    deferred call (e.g. `QTimer.singleShot(0, ...)`) that a test schedules
    and never pumps no longer just vanishes at interpreter exit -- it stays
    queued and can fire during a *later*, unrelated test's own
    `QApplication.processEvents()` call, against objects that test never
    set up (see the test_on_user_message_blocked_while_latched fake-wiring
    fix in test_emergency_stop_ui.py, found via exactly this mechanism).
    Draining here attributes any such leak to the test that actually
    caused it instead of contaminating whichever test happens to run next.
    """
    yield
    if _retained_qapplication is not None:
        _retained_qapplication.processEvents()


@pytest.fixture(autouse=True)
def _retire_lumina_windows_after_each_test(_retained_qapplication):
    """PULSE-QT-TEST-LIFECYCLE-01: no LuminaWindow a test built keeps working
    after it.

    A window's own fixture closes it, but close() stops none of its timers,
    and the process-wide Companion routing broker keeps every presenter
    window (and through it, its agent) reachable for the life of the
    process -- correct for the one window a real launch has, which ends the
    event loop when it closes. The pytest session instead builds a hundred
    or more windows in one retained QApplication, so each closed window's
    once-a-minute Dreaming idle check kept running. Once a test window had
    been idle for DREAM_IDLE_MINUTES (20 by default), it started a
    `_run_dream_sweep` thread during whichever later test was pumping
    events -- a failed thread-count assertion in one run, a full-suite hang
    in another. Every surviving window has every timer it owns stopped here,
    after the test's own fixtures have torn down.

    The window itself is deliberately NOT deleted: deleting it from Qt's
    side (deleteLater plus a DeferredDelete flush) made a later Qt timer
    event land on a freed object, and the full suite segfaulted in the
    drain above in three runs out of three; the base passed the same
    prefix. Which object it was was not identified.
    """
    yield
    window_module = sys.modules.get("ui.main_window")
    if _retained_qapplication is None or window_module is None:
        return
    from PySide6.QtCore import QTimer
    for window in _retained_qapplication.topLevelWidgets():
        if isinstance(window, window_module.LuminaWindow):
            for timer in window.findChildren(QTimer):
                timer.stop()


@pytest.fixture
def telegram_remote_access_on(monkeypatch):
    """TELEGRAM-MASTER-SWITCH-01: Telegram remote access defaults to OFF.
    Opt-in only (never autouse): for tests that exercise Telegram traffic
    and model the owner having turned remote access ON in Settings. The
    switch itself is tested in test_telegram_master_switch_01*.py."""
    from comms import telegram_access
    monkeypatch.setattr(telegram_access, "remote_access_enabled", lambda: True)
    monkeypatch.setattr(telegram_access, "on_since", lambda: None)


_SUSPENSION_TEST_STORES = os.path.join(_TEST_DATA_ROOT, "suspension-test-stores")
_suspension_store_counter = [0]


def _fresh_suspension_test_store():
    """A brand-new disposable store under the test root, never a real data
    directory. Its initialization uses a local suspension-control envelope,
    exactly like the desktop's explicit Initialize button."""
    from core import operator_ingress, suspension, suspension_runtime
    _suspension_store_counter[0] += 1
    root = os.path.join(_SUSPENSION_TEST_STORES, f"store-{_suspension_store_counter[0]}")
    os.makedirs(os.path.join(root, suspension.MEMORY_DIRNAME), mode=0o700)
    suspension.initialize(
        root, ingress=operator_ingress.local_suspension_control("pytest_disposable_store")).close()
    suspension_runtime.start(root, role="test", heartbeat=False)
    return root


@pytest.fixture(autouse=True)
def _suspension_owner_root_turn():
    """AGENT-RUNAWAY-SUSPEND-01 C1b: runaway-suspension participation is
    fail-closed (a process with no active store admits nothing; work with no
    lineage is refused). Every test therefore runs the way an owner's own
    synchronous turn does: this process participates against a disposable
    store, and an owner root token is bound on the test's call stack.

    The store is rebuilt whenever a test leaves anything behind (an incident,
    a local stop, a stopped or re-pointed runtime), so a trip in one test can
    never leak into the next. Threads a test starts do NOT inherit the token,
    by design -- production handoffs carry it explicitly. Tests of the
    fail-closed paths clear the binding themselves."""
    from core import suspension, suspension_runtime
    current = suspension_runtime.status()
    if (current.state is not suspension_runtime.State.ACTIVE or current.role != "test"
            or not (current.data_dir or "").startswith(_SUSPENSION_TEST_STORES)
            or current.active_incidents or current.local_stops):
        _fresh_suspension_test_store()
    token = suspension_runtime.capture(suspension.OWNER_SCOPE)
    with suspension.carrying(token):
        yield


@pytest.fixture(autouse=True)
def _synthetic_body_identity(tmp_path_factory, monkeypatch):
    """BROWSER-COMPANION-MULTIVERSAL-01: a Chrome Companion root is bound to the
    machine that made it (a fingerprint of /etc/machine-id). No test may depend on
    the identity of the machine running it -- a clean CI container may not even
    have /etc/machine-id -- so every test sees one fixed synthetic identity unless
    it patches `chrome_companion.body.MACHINE_ID_PATH` itself."""
    from chrome_companion import body
    path = tmp_path_factory.mktemp("machine-id") / "machine-id"
    path.write_text("0123456789abcdef0123456789abcdef\n")
    monkeypatch.setattr(body, "MACHINE_ID_PATH", str(path))
    yield
