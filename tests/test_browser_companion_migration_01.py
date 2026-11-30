"""BROWSER-COMPANION-MULTIVERSAL-01 Slice A -- upgrading an existing install.

The ordinary-upgrade scenario: an existing user has a pre-per-body companion
install in the shared soul (made by the old code, registered with this body's
Chrome, paired). `migrate` moves it into the body's own root WITHOUT upgrading the
native host, changing its interpreter, rotating the pairing or touching the
legacy files, and every phase can be repeated or undone. Everything here runs in
temporary directories with synthetic identities; nothing touches a real install.
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from chrome_companion import body, installer, migration, protocol, state
from chrome_companion_bodykit import World, private_tree, tree_digest
from chrome_companion_testkit import EXT_ID, INSTANCE, OTHER_INSTANCE, make_hub, short_tmpdir, wait_until

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("chrome_companion_setup", REPO / "scripts" / "chrome_companion_setup.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)
ORIGIN = protocol.extension_origin(EXT_ID)


def _cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def upgrade(monkeypatch):
    """An existing user on Mint: legacy install + pairing in the soul, registered with Mint's Chrome."""
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        legacy = world.legacy_install(mint)
        yield world, mint, legacy


def stage(mint, soul, *, apply, lineage="dev", root=None):
    return migration.stage(root or mint.root, legacy_data_dir=soul, lineage=lineage, chrome_dir=mint.chrome, apply=apply)


def activate(mint):
    return migration.activate(mint.root, lineage="dev", chrome_dir=mint.chrome)


def rollback(mint):
    return migration.rollback(mint.root, lineage="dev", chrome_dir=mint.chrome)


def failing_codes(mint, root=None):
    return {c["check"]: c["code"] for c in installer.check_wiring(root or mint.root, mint.chrome) if not c["ok"]}


# -- preview and staging --------------------------------------------------------

def test_preview_reads_only_and_writes_nothing(upgrade):
    world, mint, _legacy = upgrade
    soul_before, manifest_before = tree_digest(world.soul), mint.manifest.read_bytes()
    result = stage(mint, world.soul, apply=False)
    assert result["action"] == "dry_run" and result["plan"] == "fresh" and result["writes"] == 0
    assert not mint.root.exists(), "a preview creates not even the root"
    assert tree_digest(world.soul) == soul_before and mint.manifest.read_bytes() == manifest_before


def test_staging_preserves_the_pinned_host_interpreter_pairing_and_extension(monkeypatch):
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        pinned = private_tree(Path(base) / "pinned")
        pinned_python = pinned / "python"
        pinned_python.write_text("#!/bin/sh\nexec python3 \"$@\"\n")
        pinned_python.chmod(0o755)
        pinned_host = pinned / "native_host.py"
        pinned_host.write_text("# pinned 0.4.1 host stand-in\n")
        monkeypatch.setattr(installer, "HOST_SCRIPT", pinned_host)
        legacy = world.legacy_install(mint, python_executable=str(pinned_python))
        # From now on the repo's own host script is what a NEW install would pin -- migration must not use it.
        monkeypatch.setattr(installer, "HOST_SCRIPT", REPO / "chrome_companion" / "native_host.py")
        legacy_install = json.loads((world.soul / "chrome_companion" / "install.json").read_text())
        legacy_pairing = json.loads((world.soul / "chrome_companion" / "pairing.json").read_text())
        legacy_launcher = Path(legacy["launcher"]).read_text()
        soul_before, manifest_before = tree_digest(world.soul), mint.manifest.read_bytes()

        result = stage(mint, world.soul, apply=True)

        assert result["action"] == "staged" and result["resumed"] is False
        staged_launcher = (mint.root / "chrome_companion" / "native_host" / installer.LAUNCHER_FILENAME).read_text()
        new_config = str(mint.root / "chrome_companion" / "native_host" / installer.HOST_CONFIG_FILENAME)
        assert staged_launcher == legacy_launcher.replace(legacy["host_config"], new_config), \
            "the staged launcher is the legacy launcher with exactly one substitution: the --config path"
        assert installer.parse_launcher(staged_launcher)[:2] == (str(pinned_python), str(pinned_host))
        assert str(REPO / "chrome_companion" / "native_host.py") not in staged_launcher, "no implicit host upgrade"
        install = json.loads((mint.root / "chrome_companion" / "install.json").read_text())
        pairing = json.loads((mint.root / "chrome_companion" / "pairing.json").read_text())
        assert install["extension_origin"] == legacy_install["extension_origin"] == ORIGIN, "same extension"
        assert install["installed_at"] == legacy_install["installed_at"]
        assert pairing == legacy_pairing, "same instance id, origin and timestamp: the pairing is not rotated"
        host_config = json.loads((mint.root / "chrome_companion" / "native_host" / "host_config.json").read_text())
        assert host_config["socket_path"] == install["socket_path"] != legacy_install["socket_path"]
        assert install["socket_path"].startswith(str(mint.runtime)), "the new endpoint is this body's own"
        assert body.load_identity(mint.root).lineage == "dev"
        assert failing_codes(mint) == {"manifest_registers_this_launcher": "manifest_registers_elsewhere"}, \
            "everything but the (not yet swapped) Chrome manifest is consistent"
        assert tree_digest(world.soul) == soul_before, "the legacy state was only read"
        assert mint.manifest.read_bytes() == manifest_before, "staging never touches Chrome's manifest"
        record = migration.load_record(mint.root)
        assert record["complete"] is True and set(record["source"]) == {"install.json", "pairing.json",
                                                                         "host_config.json", "launcher"}


def test_staging_twice_is_a_no_op(upgrade):
    world, mint, _legacy = upgrade
    stage(mint, world.soul, apply=True)
    before = tree_digest(mint.root)
    assert stage(mint, world.soul, apply=False)["plan"] == "already_staged"
    again = stage(mint, world.soul, apply=True)
    assert again["action"] == "already_staged" and again["writes"] == 0
    assert tree_digest(mint.root) == before, "byte- and mode-identical after a repeat"


# -- activation and rollback ----------------------------------------------------

def test_activation_changes_only_the_manifest_path_and_rollback_restores_it_byte_for_byte(upgrade):
    world, mint, legacy = upgrade
    original = mint.manifest.read_bytes()
    soul_before = tree_digest(world.soul)
    stage(mint, world.soul, apply=True)
    staged = str(mint.root / "chrome_companion" / "native_host" / installer.LAUNCHER_FILENAME)

    assert activate(mint)["action"] == "activated"
    after = json.loads(mint.manifest.read_text())
    before = json.loads(original)
    assert after["path"] == staged and {k: v for k, v in after.items() if k != "path"} == \
        {k: v for k, v in before.items() if k != "path"}, "only the launcher path changed"
    prior = mint.root / "chrome_companion" / "migration" / "prior_manifest.json"
    assert prior.read_bytes() == original
    assert failing_codes(mint) == {}, "after activation the whole wiring is consistent"
    activated_bytes = mint.manifest.read_bytes()
    assert activate(mint)["action"] == "already_active" and mint.manifest.read_bytes() == activated_bytes

    assert rollback(mint)["action"] == "rolled_back"
    assert mint.manifest.read_bytes() == original, "exactly the bytes that were there"
    assert rollback(mint)["action"] == "already_rolled_back" and mint.manifest.read_bytes() == original
    assert state.load_install(mint.root) is not None, "the staged state is kept"
    assert installer.check_wiring(world.soul, mint.chrome) == [dict(c, ok=True, code=None) for c in
                                                               installer.check_wiring(world.soul, mint.chrome)], \
        "after rollback the ORIGINAL install is fully consistent again -- the previous code works unchanged"
    assert tree_digest(world.soul) == soul_before, "the legacy files were never modified"

    assert activate(mint)["action"] == "activated" and rollback(mint)["action"] == "rolled_back"
    assert mint.manifest.read_bytes() == original and tree_digest(world.soul) == soul_before


def test_an_interrupted_stage_is_never_mistaken_for_an_install_and_resumes(upgrade, monkeypatch):
    world, mint, _legacy = upgrade
    soul_before = tree_digest(world.soul)
    real = state.write_file_at
    hit = []

    def crash_on_the_install_record(dir_fd, name, data, *, mode, path):
        if name == "install.json" and not hit:
            hit.append(True)
            raise OSError("simulated power loss")
        return real(dir_fd, name, data, mode=mode, path=path)

    monkeypatch.setattr(state, "write_file_at", crash_on_the_install_record)
    with pytest.raises(OSError):
        stage(mint, world.soul, apply=True)
    monkeypatch.setattr(state, "write_file_at", real)
    assert state.load_install(mint.root) is None, "no install record, so the body truthfully reports not installed"
    assert migration.load_record(mint.root)["complete"] is False
    assert tree_digest(world.soul) == soul_before
    resumed = stage(mint, world.soul, apply=True)
    assert resumed["action"] == "staged" and resumed["resumed"] is True
    assert state.load_install(mint.root) is not None
    assert failing_codes(mint) == {"manifest_registers_this_launcher": "manifest_registers_elsewhere"}


def test_an_interrupted_activation_leaves_a_recoverable_installation(upgrade, monkeypatch):
    world, mint, _legacy = upgrade
    original = mint.manifest.read_bytes()
    stage(mint, world.soul, apply=True)
    real_write = migration._write_manifest
    monkeypatch.setattr(migration, "_write_manifest", lambda *_a, **_k: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        activate(mint)
    monkeypatch.setattr(migration, "_write_manifest", real_write)
    assert mint.manifest.read_bytes() == original, "a crash before the swap changed nothing"
    assert rollback(mint)["action"] == "already_rolled_back"
    assert activate(mint)["action"] == "activated"

    # ...and a crash AFTER the swap but before the record caught up:
    assert rollback(mint)["action"] == "rolled_back"
    real_save = migration._save_record
    armed = []

    def lose_the_final_record(root, record):
        if record.get("activated_at") and not armed:
            armed.append(True)
            raise OSError("crash after the swap")
        return real_save(root, record)

    monkeypatch.setattr(migration, "_save_record", lose_the_final_record)
    with pytest.raises(OSError):
        activate(mint)
    monkeypatch.setattr(migration, "_save_record", real_save)
    staged = str(mint.root / "chrome_companion" / "native_host" / installer.LAUNCHER_FILENAME)
    assert json.loads(mint.manifest.read_text())["path"] == staged
    finished = activate(mint)
    assert finished["action"] == "activated" and finished["resumed"] is True
    assert rollback(mint)["action"] == "rolled_back" and mint.manifest.read_bytes() == original


# -- refusals adopt nothing -----------------------------------------------------

def test_legacy_state_that_changed_since_it_was_staged_is_refused(upgrade):
    world, mint, _legacy = upgrade
    stage(mint, world.soul, apply=True)
    before = tree_digest(mint.root)
    state.save_pairing(world.soul, instance_id=OTHER_INSTANCE, extension_origin=ORIGIN)  # re-paired meanwhile
    with pytest.raises(body.BodyError) as exc:
        stage(mint, world.soul, apply=True)
    assert exc.value.code == "legacy_changed_since_stage" and "pairing.json" in str(exc.value)
    assert tree_digest(mint.root) == before


def _expect(code, mint, soul, **kw):
    snapshot = (tree_digest(soul), tree_digest(mint.root), mint.manifest.read_bytes() if mint.manifest.exists() else None)
    with pytest.raises(body.BodyError) as exc:
        stage(mint, soul, apply=True, **kw)
    assert exc.value.code == code, str(exc.value)
    assert (tree_digest(soul), tree_digest(mint.root),
            mint.manifest.read_bytes() if mint.manifest.exists() else None) == snapshot, "a refusal changes nothing"


def test_the_other_body_that_merely_sees_the_soul_adopts_nothing(upgrade, monkeypatch):
    """The Kali case: the soul (a bind mount) shows Mint's legacy install, but Kali's own Chrome
    does not register that launcher, so Kali can prove nothing and takes nothing."""
    world, _mint, _legacy = upgrade
    kali = world.kali.enter(monkeypatch)
    _expect("legacy_not_registered_here", kali, world.soul)
    assert not kali.root.exists()
    # ...even when Kali's own Chrome has a (different) companion registered
    kali_world_manifest = {"name": protocol.HOST_NAME, "path": "/home/kali/other/launcher", "type": "stdio",
                           "allowed_origins": [ORIGIN]}
    kali.manifest.write_text(json.dumps(kali_world_manifest))
    kali.manifest.chmod(0o600)
    _expect("legacy_not_registered_here", kali, world.soul)


def test_legacy_state_that_cannot_be_trusted_is_refused(monkeypatch):
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        # a legacy launcher whose interpreter does not exist on this body
        world.legacy_install(mint, python_executable="/nonexistent/python")
        _expect("legacy_launcher_unusable", mint, world.soul)
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        installer.install(world.soul, extension_id=EXT_ID, chrome_dir=mint.chrome)  # installed, never paired
        _expect("legacy_incomplete", mint, world.soul)
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        world.legacy_install(mint)
        host_dir = world.soul / "chrome_companion" / "native_host"
        state.write_private_json(host_dir / "host_config.json", {"version": 1, "extension_origin": ORIGIN,
                                                                 "socket_path": "/run/elsewhere.sock"})
        _expect("legacy_inconsistent", mint, world.soul)
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        world.legacy_install(mint)
        launcher = world.soul / "chrome_companion" / "native_host" / installer.LAUNCHER_FILENAME
        launcher.write_text("#!/bin/sh\nexec /bin/true\n")
        _expect("legacy_launcher_unusable", mint, world.soul)
    with short_tmpdir() as base:
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        _expect("legacy_not_found", mint, world.soul / "never-installed")


def _scratch_install(world, root, label, *, ext=EXT_ID):
    """Wiring written into ``root`` against a SEPARATE scratch Chrome dir, so the
    body's own manifest still registers the legacy launcher."""
    chrome = private_tree(world.base / label / "google-chrome")
    private_tree(chrome / "NativeMessagingHosts")
    return installer.install(root, extension_id=ext, chrome_dir=chrome)


def test_a_root_that_is_not_cleanly_this_bodys_is_never_overwritten_or_adopted(monkeypatch):
    def fresh():
        base_dir = short_tmpdir()
        base = base_dir.__enter__()
        world = World(Path(base))
        mint = world.mint.enter(monkeypatch)
        world.legacy_install(mint)
        return base_dir, world, mint

    cm, world, mint = fresh()            # marker present, but different wiring already there
    try:
        body.verify_root(mint.root, lineage="dev", create=True)
        _scratch_install(world, mint.root, "scratch", ext="ponmlkjihgfedcbaponmlkjihgfedcba")
        _expect("body_state_exists", mint, world.soul)
    finally:
        cm.__exit__(None, None, None)
    cm, world, mint = fresh()            # the lineage must agree
    try:
        body.verify_root(mint.root, lineage="release", create=True)
        _expect("wrong_lineage", mint, world.soul)
    finally:
        cm.__exit__(None, None, None)
    cm, world, mint = fresh()            # wiring without a marker is never adopted
    try:
        _scratch_install(world, mint.root, "scratch")
        _expect("untracked_state", mint, world.soul)
    finally:
        cm.__exit__(None, None, None)
    cm, world, mint = fresh()            # a root made by another machine
    try:
        world.kali.enter(monkeypatch)
        body.verify_root(world.kali.root, lineage="dev", create=True)
        world.mint.enter(monkeypatch)
        _expect("foreign_body", mint, world.soul, root=world.kali.root)
    finally:
        cm.__exit__(None, None, None)
    cm, world, mint = fresh()            # a root inside the soul
    try:
        _expect("root_in_soul", mint, world.soul, root=world.soul / "inside")
    finally:
        cm.__exit__(None, None, None)


def test_activate_and_rollback_refuse_truthfully_when_the_state_is_not_theirs(upgrade):
    world, mint, _legacy = upgrade
    original = mint.manifest.read_bytes()
    with pytest.raises(body.BodyError) as exc:
        activate(mint)
    assert exc.value.code == "body_state_missing"
    stage(mint, world.soul, apply=True)
    with pytest.raises(body.BodyError) as exc:
        rollback(mint)
    assert exc.value.code == "not_activated"
    mint.manifest.write_text(json.dumps({"name": protocol.HOST_NAME, "path": "/opt/someone/else", "type": "stdio",
                                         "allowed_origins": [ORIGIN]}))
    elsewhere = mint.manifest.read_bytes()
    with pytest.raises(body.BodyError) as exc:
        activate(mint)
    assert exc.value.code == "manifest_changed" and mint.manifest.read_bytes() == elsewhere
    mint.manifest.write_bytes(original)
    activate(mint)
    tampered = json.loads(mint.manifest.read_text())
    tampered["description"] = "edited by someone else"
    mint.manifest.write_text(json.dumps(tampered))
    edited = mint.manifest.read_bytes()
    with pytest.raises(body.BodyError) as exc:
        rollback(mint)
    assert exc.value.code == "manifest_changed" and mint.manifest.read_bytes() == edited
    mint.manifest.unlink()
    for call in (activate, rollback):
        with pytest.raises(body.BodyError) as exc:
            call(mint)
        assert exc.value.code == "manifest_missing"


# -- the whole upgrade, through the owner CLI and a real host -------------------

def test_an_existing_user_upgrades_stays_paired_and_the_staged_launcher_really_connects(upgrade):
    world, mint, _legacy = upgrade
    soul_before = tree_digest(world.soul)
    base = ["--lineage", "dev", "--companion-root", str(mint.root), "migrate", "--from-data-dir", str(world.soul)]
    code, out, _ = _cli(*base)
    assert code == 0 and json.loads(out)["action"] == "dry_run" and not mint.root.exists()
    code, out, err = _cli(*base, "--stage")
    assert code == 0 and json.loads(out)["action"] == "staged", err
    code, out, _ = _cli(*base, "--stage")
    assert json.loads(out)["action"] == "already_staged"
    code, out, err = _cli("--lineage", "dev", "--companion-root", str(mint.root), "migrate", "--activate")
    assert code == 0 and json.loads(out)["action"] == "activated", err
    code, out, _ = _cli("--lineage", "dev", "--companion-root", str(mint.root), "status")
    status = json.loads(out)
    assert status["installed"] and status["consistent"] and status["body"]["machine_match"] is True
    assert status["paired_instance_fingerprint"] == state.instance_fingerprint(INSTANCE), "still paired, no re-pair"
    with pytest.raises(SystemExit):  # one phase at a time
        _cli(*base, "--stage", "--activate")

    # What Chrome does now: run the launcher the manifest names, against Lumina's hub on the body root.
    hub = make_hub(mint.root)
    hub.start()
    try:
        launcher = json.loads(mint.manifest.read_text())["path"]
        proc = subprocess.Popen([launcher, ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        try:
            proc.stdin.write(protocol.encode_frame(
                {"v": 1, "type": "hello", "extension_id": EXT_ID, "instance_id": INSTANCE,
                 "extension_version": "0.4.1"}, protocol.MAX_FROM_EXTENSION_BYTES))
            proc.stdin.flush()
            frames = []
            while not frames or frames[-1]["type"] != "welcome":
                frame = protocol.read_frame(proc.stdout.read, protocol.MAX_TO_EXTENSION_BYTES)
                assert frame is not None and len(frames) < 4, frames
                frames.append(frame)
            assert frames[0] == {"v": 1, "type": "host_status", "state": "hub_connected"}, frames
            welcome = frames[-1]
            assert wait_until(lambda: hub.current_connection_id() == welcome["connection_id"])
            assert hub.status()["paired_instance"] == state.instance_fingerprint(INSTANCE)
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
    finally:
        hub.stop()

    code, out, _ = _cli("--lineage", "dev", "--companion-root", str(mint.root), "migrate", "--rollback")
    assert code == 0 and json.loads(out)["action"] == "rolled_back"
    assert tree_digest(world.soul) == soul_before, "the whole upgrade never modified the legacy state"
