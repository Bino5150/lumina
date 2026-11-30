"""BROWSER-COMPANION-MULTIVERSAL-01 Slice A -- per-body companion isolation.

Mint and Kali share one soul but must never share companion wiring. These tests
build a synthetic two-body world in temporary directories (synthetic machine
identities, homes, Chrome profile dirs, runtime dirs; one shared soul) and prove:
the root and identity rules, shared-soul protection, two-body coexistence with
real hubs, no cross-body adoption or overwrite, truthful status, installation
isolation, and no implicit fallback to the legacy soul location.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

import data_directory
from chrome_companion import body, installer, protocol, state
from chrome_companion_bodykit import KALI_MACHINE_ID, World, private_tree, tree_digest
from chrome_companion_testkit import (EXT_ID, INSTANCE, OTHER_EXT_ID, OTHER_INSTANCE, FakeHost, connect_ready,
                                      make_hub, short_tmpdir)

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("chrome_companion_setup", REPO / "scripts" / "chrome_companion_setup.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

ORIGIN = protocol.extension_origin(EXT_ID)
OTHER_ORIGIN = protocol.extension_origin(OTHER_EXT_ID)


def _cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def world():
    with short_tmpdir() as base:
        yield World(Path(base))


# -- root resolution ------------------------------------------------------------

def test_root_resolution_precedence_and_the_per_lineage_default(tmp_path, monkeypatch):
    env = {body.ROOT_ENV: "/x/from-env"}
    assert body.resolve_root(explicit="/x/from-flag", env=env, lineage="dev") == Path("/x/from-flag")
    assert body.resolve_root(env=env, lineage="dev") == Path("/x/from-env")
    monkeypatch.setenv("HOME", str(tmp_path))
    dev = body.resolve_root(env={}, lineage="dev")
    release = body.resolve_root(env={}, lineage="release")
    assert dev == tmp_path / ".local/share/lumina-companion/dev/state"
    assert release == tmp_path / ".local/share/lumina-companion/release/state"
    assert dev != release, "lineages never share a root"
    # `release` (a lineage) can never alias the existing `releases/` bundle directory
    assert "releases" not in release.parts and release.parent.name == "release"


def test_the_owner_cli_never_guesses_a_root_or_a_lineage():
    with pytest.raises(body.BodyError) as exc:
        body.resolve_root(env={})
    assert exc.value.code == "root_required"
    with pytest.raises(body.BodyError) as exc:
        body.resolve_root(env={body.ROOT_ENV: "relative/path"}, lineage="dev")
    assert exc.value.code == "root_not_absolute"
    with pytest.raises(body.BodyError) as exc:
        body.default_root("staging")
    assert exc.value.code == "unknown_lineage"


# -- shared-soul protection -----------------------------------------------------

def test_a_companion_root_can_never_be_or_sit_inside_or_contain_the_soul(tmp_path):
    soul = private_tree(tmp_path / "lumina")
    body.refuse_soul_overlap(tmp_path / "lumina-companion" / "dev" / "state", [soul])  # a sibling is fine
    link = tmp_path / "link-to-soul"
    link.symlink_to(soul)
    for bad in (soul, soul / "companion", soul / "a" / "b", tmp_path, link / "inside"):
        with pytest.raises(body.BodyError) as exc:
            body.refuse_soul_overlap(bad, [soul])
        assert exc.value.code == "root_in_soul", bad


def test_the_cli_refuses_the_soul_as_a_root_and_the_old_flag_outright(world, monkeypatch):
    mint = world.mint.enter(monkeypatch)
    monkeypatch.setenv("LUMINA_DATA_DIR", str(world.soul))
    before = tree_digest(world.soul)
    code, out, err = _cli("--lineage", "dev", "--companion-root", str(world.soul), "install", "--extension-id", EXT_ID)
    assert code == 1 and "root_in_soul" in err and out == ""
    code, _, err = _cli("--lineage", "dev", "--companion-root", str(world.soul / "inner"), "install",
                        "--extension-id", EXT_ID)
    assert code == 1 and "root_in_soul" in err
    assert tree_digest(world.soul) == before == {}, "nothing was written into the soul"
    assert not mint.manifest.exists()
    with pytest.raises(SystemExit) as exc:  # the command that used to overwrite the other OS's wiring
        _cli("--data-dir", str(world.soul), "install", "--extension-id", EXT_ID)
    assert "--companion-root" in str(exc.value) and "migrate" in str(exc.value)
    assert tree_digest(world.soul) == {}


def test_the_runtime_refuses_a_root_inside_its_own_data_directory(world, monkeypatch):
    import config
    from core import chrome_companion_hub as hub_module
    world.mint.enter(monkeypatch)
    monkeypatch.setattr(config, "DATA_DIR", str(world.soul))
    monkeypatch.setenv(body.ROOT_ENV, str(world.soul / "companion"))
    with pytest.raises(body.BodyError) as exc:
        hub_module.resolve_runtime_body()
    assert exc.value.code == "root_in_soul"


# -- body identity --------------------------------------------------------------

def test_the_marker_binds_a_root_to_the_machine_that_made_it(world, monkeypatch):
    mint = world.mint.enter(monkeypatch)
    made = body.verify_root(mint.root, lineage="dev", create=True)
    assert body.verify_root(mint.root, lineage="dev").body_id == made.body_id
    marker = (mint.root / "chrome_companion" / "body.json").read_text()
    assert "mint-machine-id" not in marker, "the raw machine id is never stored"
    before = tree_digest(mint.root)
    world.kali.enter(monkeypatch)  # the same root reached from the OTHER body (a bind mount, a mistake)
    for attempt in (lambda: body.verify_root(mint.root, lineage="dev"), lambda: body.verify_root(mint.root, create=True)):
        with pytest.raises(body.BodyError) as exc:
            attempt()
        assert exc.value.code == "foreign_body" and "mint-machine-id" not in str(exc.value)
    assert tree_digest(mint.root) == before
    world.mint.enter(monkeypatch)
    with pytest.raises(body.BodyError) as exc:
        body.verify_root(mint.root, lineage="release")
    assert exc.value.code == "wrong_lineage"


def test_identity_distinguishes_the_two_synthetic_bodies(world, monkeypatch):
    world.mint.enter(monkeypatch)
    mint_fp = body.machine_fingerprint()
    world.kali.enter(monkeypatch)
    kali_fp = body.machine_fingerprint()
    assert mint_fp != kali_fp and len(mint_fp) == len(kali_fp) == 16


def test_state_without_a_marker_is_never_adopted(world, monkeypatch):
    mint = world.mint.enter(monkeypatch)
    installer.install(mint.root, extension_id=EXT_ID, chrome_dir=mint.chrome)  # wiring, no marker
    before = tree_digest(mint.root)
    for create in (False, True):
        with pytest.raises(body.BodyError) as exc:
            body.verify_root(mint.root, lineage="dev", create=create)
        assert exc.value.code == "untracked_state"
    assert tree_digest(mint.root) == before


def test_missing_unidentifiable_or_corrupt_body_state_fails_truthfully_and_writes_nothing(world, monkeypatch):
    kali = world.kali.enter(monkeypatch)
    with pytest.raises(body.BodyError) as exc:
        body.verify_root(kali.root, lineage="dev")
    assert exc.value.code == "body_state_missing"
    with pytest.raises(body.BodyError) as exc:
        body.verify_root(kali.root, create=True)
    assert exc.value.code == "need_lineage"
    monkeypatch.setattr(body, "MACHINE_ID_PATH", str(kali.root.parent / "no-such-machine-id"))
    with pytest.raises(body.BodyError) as exc:
        body.verify_root(kali.root, lineage="dev", create=True)
    assert exc.value.code == "unidentified_body"
    assert body.describe(kali.root)["problem"] in {"unidentified_body", "body_state_missing"}
    assert not kali.root.exists(), "no refusal created a directory"
    monkeypatch.setattr(body, "MACHINE_ID_PATH", str(kali.machine_id_file))
    body.verify_root(kali.root, lineage="dev", create=True)
    (kali.root / "chrome_companion" / "body.json").write_text("not json")
    (kali.root / "chrome_companion" / "body.json").chmod(0o600)
    with pytest.raises(body.BodyError) as exc:
        body.verify_root(kali.root, lineage="dev")
    assert exc.value.code == "body_state_invalid"


# -- two bodies, one soul -------------------------------------------------------

def test_two_bodies_coexist_over_one_soul_and_never_touch_each_other(world, monkeypatch):
    soul_before = tree_digest(world.soul)
    mint = world.mint.enter(monkeypatch)
    mint_wiring = mint.install(ext=EXT_ID)
    mint.pair(INSTANCE, EXT_ID)
    mint_tree, mint_manifest = tree_digest(mint.root), mint.manifest.read_bytes()

    kali = world.kali.enter(monkeypatch)
    kali_wiring = kali.install(ext=OTHER_EXT_ID, python_executable="/opt/kali/venv/bin/python")
    kali.pair(OTHER_INSTANCE, OTHER_EXT_ID)

    assert tree_digest(mint.root) == mint_tree and mint.manifest.read_bytes() == mint_manifest, \
        "installing and pairing in one body changed nothing in the other"
    assert tree_digest(world.soul) == soul_before == {}, "neither body wrote companion state into the soul"
    assert mint_wiring["socket_path"] != kali_wiring["socket_path"]
    assert installer.parse_launcher(Path(mint_wiring["launcher"]).read_text())[0] == sys.executable
    assert installer.parse_launcher(Path(kali_wiring["launcher"]).read_text())[0] == "/opt/kali/venv/bin/python"

    hub_mint, hub_kali = make_hub(mint.root), make_hub(kali.root)
    try:
        hub_mint.start()
        hub_kali.start()
        for _ in range(3):  # cross the boundary back and forth
            host, _welcome = connect_ready(hub_mint, mint_wiring["socket_path"], origin=ORIGIN, instance=INSTANCE)
            host.close()
            host, _welcome = connect_ready(hub_kali, kali_wiring["socket_path"], origin=OTHER_ORIGIN,
                                           instance=OTHER_INSTANCE)
            host.close()
        stranger = FakeHost(mint_wiring["socket_path"])
        assert stranger.handshake(origin=OTHER_ORIGIN, instance=OTHER_INSTANCE)["reason"] == "wrong_origin"
        stranger = FakeHost(mint_wiring["socket_path"])
        assert stranger.handshake(origin=ORIGIN, instance=OTHER_INSTANCE)["reason"] == "wrong_instance"
    finally:
        hub_mint.stop()
        hub_kali.stop()
    assert tree_digest(mint.root) == mint_tree
    installer.uninstall(kali.root, chrome_dir=kali.chrome)
    assert tree_digest(mint.root) == mint_tree and mint.manifest.read_bytes() == mint_manifest


def test_one_body_pointed_at_the_others_root_refuses_every_command_and_changes_nothing(world, monkeypatch):
    mint = world.mint.enter(monkeypatch)
    mint.install()
    mint.pair()
    before, manifest_before = tree_digest(mint.root), mint.manifest.read_bytes()
    world.kali.enter(monkeypatch)
    for argv in (["install", "--extension-id", OTHER_EXT_ID], ["pair", OTHER_INSTANCE], ["unpair"], ["uninstall"]):
        code, out, err = _cli("--lineage", "dev", "--companion-root", str(mint.root), *argv)
        assert code == 1 and "foreign_body" in err and out == "", argv
    assert tree_digest(mint.root) == before and mint.manifest.read_bytes() == manifest_before
    code, out, _ = _cli("--lineage", "dev", "--companion-root", str(mint.root), "status")
    status = json.loads(out)
    assert code == 0 and status["body"]["machine_match"] is False and status["body"]["problem"] == "foreign_body"
    assert tree_digest(mint.root) == before, "status is read-only"


# -- truthful status ------------------------------------------------------------

def test_status_tells_the_truth_for_a_body_that_was_never_set_up_or_cannot_use_what_it_sees(world, monkeypatch):
    kali = world.kali.enter(monkeypatch)
    code, out, _ = _cli("--lineage", "dev", "--companion-root", str(kali.root), "status")
    status = json.loads(out)
    assert code == 0 and status["installed"] is False and status["consistent"] is False
    assert status["body"]["problem"] == "body_state_missing" and not kali.root.exists()
    # Mint's pre-per-body install sits in the shared soul: Kali sees it, and says it is not Kali's to take.
    world.legacy_install(world.mint)
    code, out, _ = _cli("--lineage", "dev", "--companion-root", str(kali.root), "status", "--from-data-dir",
                        str(world.soul))
    status = json.loads(out)
    assert status["installed"] is False
    assert status["legacy_in_soul"] == [{"data_dir": str(world.soul), "install_present": True,
                                         "migratable_here": False, "code": "legacy_not_registered_here"}]
    assert not kali.root.exists()


def test_status_reports_each_wiring_problem_with_its_own_code(world, monkeypatch):
    kali = world.kali.enter(monkeypatch)
    kali.install(python_executable="/opt/kali/venv/bin/python")  # a launcher naming an interpreter this body lacks
    codes = {c["check"]: c["code"] for c in installer.check_wiring(kali.root, kali.chrome) if not c["ok"]}
    assert codes == {"launcher_interpreter": "launcher_interpreter_missing"}
    kali.manifest.unlink()
    codes = {c["check"]: c["code"] for c in installer.check_wiring(kali.root, kali.chrome) if not c["ok"]}
    assert codes["manifest_registers_this_launcher"] == "manifest_missing"
    code, out, _ = _cli("--lineage", "dev", "--companion-root", str(kali.root), "status")
    assert json.loads(out)["consistent"] is False and code == 0


# -- installation isolation -----------------------------------------------------

def test_install_never_silently_takes_over_a_manifest_that_registers_another_launcher(world, monkeypatch):
    mint = world.mint.enter(monkeypatch)
    mint.install()
    original = mint.manifest.read_bytes()
    second = mint.root.parent / "second-root"
    body.verify_root(second, lineage="release", create=True)
    before = tree_digest(second)
    with pytest.raises(body.BodyError) as exc:
        installer.install(second, extension_id=OTHER_EXT_ID, chrome_dir=mint.chrome)
    assert exc.value.code == "manifest_registered_elsewhere"
    assert mint.manifest.read_bytes() == original and tree_digest(second) == before, "refused before any file"
    third = mint.root.parent / "third-root"
    code, _, err = _cli("--lineage", "dev", "--companion-root", str(third), "install", "--extension-id", OTHER_EXT_ID)
    assert code == 1 and "manifest_registered_elsewhere" in err and not third.exists()
    # Taking it over is possible, but only deliberately -- and re-installing one's own root is never a conflict.
    installer.install(second, extension_id=OTHER_EXT_ID, chrome_dir=mint.chrome, replace_manifest=True)
    assert json.loads(mint.manifest.read_text())["path"] == str(installer.native_host_dir(second) / installer.LAUNCHER_FILENAME)
    installer.install(second, extension_id=OTHER_EXT_ID, chrome_dir=mint.chrome)


# -- no implicit legacy fallback ------------------------------------------------

class _Registry:
    def __init__(self):
        self.names = []

    def register(self, name, *_a, **_k):
        self.names.append(name)


def _runtime_world(world, monkeypatch, body_obj):
    import config
    from core import chrome_companion_hub as hub_module
    from tools import chrome_companion as chrome_tools
    body_obj.enter(monkeypatch)
    monkeypatch.setattr(config, "DATA_DIR", str(world.soul))
    monkeypatch.setenv(body.ROOT_ENV, str(body_obj.root))
    monkeypatch.setattr(hub_module, "_hub", None)
    monkeypatch.setattr(chrome_tools, "_ANNOUNCED", set())
    return chrome_tools, hub_module


def test_a_body_with_only_a_legacy_soul_install_registers_nothing_and_says_how_to_migrate(world, monkeypatch, capsys):
    world.legacy_install(world.mint)
    chrome_tools, hub_module = _runtime_world(world, monkeypatch, world.mint)
    registry = _Registry()
    assert chrome_tools.register_chrome_companion_tools(registry, agent=object()) is False
    assert registry.names == [] and hub_module._hub is None, "no tools and no hub from the legacy location"
    printed = capsys.readouterr().out
    assert "[CHROME COMPANION]" in printed and "migrate" in printed and str(world.soul) in printed
    assert not world.mint.root.exists()


def test_a_body_with_nothing_installed_anywhere_stays_silent(world, monkeypatch, capsys):
    chrome_tools, _hub = _runtime_world(world, monkeypatch, world.kali)
    registry = _Registry()
    assert chrome_tools.register_chrome_companion_tools(registry, agent=object()) is False
    assert registry.names == [] and capsys.readouterr().out == ""


def test_a_body_with_its_own_install_registers_the_tools_and_a_foreign_one_does_not(world, monkeypatch, capsys):
    lineage = data_directory.DEFAULT_PROFILE
    mint = world.mint.enter(monkeypatch)
    mint.install(lineage=lineage)
    mint.pair()
    chrome_tools, hub_module = _runtime_world(world, monkeypatch, mint)
    registry = _Registry()
    assert chrome_tools.register_chrome_companion_tools(registry, hub=object(), agent=object()) is True
    assert set(registry.names) == set(chrome_tools.CHROME_TOOL_NAMES)
    chrome_tools, hub_module = _runtime_world(world, monkeypatch, world.kali)
    monkeypatch.setenv(body.ROOT_ENV, str(mint.root))  # the other body's root, reached by mistake
    registry = _Registry()
    assert chrome_tools.register_chrome_companion_tools(registry, hub=object(), agent=object()) is False
    assert registry.names == [] and "foreign_body" in capsys.readouterr().out


def test_the_hub_reports_which_body_it_serves_without_leaking_paths(world, monkeypatch):
    mint = world.mint.enter(monkeypatch)
    mint.install()
    summary = {"lineage": "dev", "body_fp": "0123456789ab", "os_id": "linuxmint"}
    assert make_hub(mint.root, body=summary).status()["body"] == summary
    assert "body" not in make_hub(mint.root).status()
