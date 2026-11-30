"""BROWSER-COMPANION-MULTIVERSAL-01 Slice A -- reproducible, verifiable bundles.

An approved source commit must be sufficient to reproduce and verify the
deployed bundle. The build script is tracked source now; these tests keep its
host-file list honest (derived from the code's own imports, so it cannot lag the
way it did when F0 added interaction.py) and prove the bundle really builds from
a commit and its bundled CLI and host really import.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("chrome_companion_build_bundle",
                                               REPO / "scripts" / "chrome_companion_build_bundle.py")
builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(builder)

_FORBIDDEN_IN_HOST = {"config", "core", "tools", "ui", "comms", "data_directory", "PySide6", "platformdirs"}


def _imports(path: Path) -> tuple[set[str], set[str]]:
    """(chrome_companion module names imported, top-level non-package modules imported)."""
    tree = ast.parse(path.read_text())
    package, other = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top == "chrome_companion":
                if node.module == "chrome_companion":
                    package.update(alias.name for alias in node.names)
                else:
                    package.add(node.module.split(".")[1])
            else:
                other.add(top)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top == "chrome_companion" and "." in alias.name:
                    package.add(alias.name.split(".")[1])
                elif top != "chrome_companion":
                    other.add(top)
    return package, other


def _closure() -> set[str]:
    seen: set[str] = set()
    todo = ["chrome_companion/native_host.py", "scripts/chrome_companion_setup.py"]
    while todo:
        rel = todo.pop()
        if rel in seen:
            continue
        seen.add(rel)
        package, _other = _imports(REPO / rel)
        todo.extend(f"chrome_companion/{name}.py" for name in package
                    if (REPO / "chrome_companion" / f"{name}.py").exists())
    return seen


def test_host_files_are_exactly_what_the_host_installer_and_cli_import():
    closure = _closure()
    listed = set(builder.HOST_FILES)
    assert closure <= listed, f"a bundled host would fail to import: {sorted(closure - listed)}"
    assert listed - closure == {"chrome_companion/__init__.py"}, "no dead weight in the host bundle"
    for rel in listed:
        assert (REPO / rel).is_file(), rel


def test_the_bundled_host_code_stays_stdlib_only_and_config_free():
    for rel in builder.HOST_FILES:
        _package, other = _imports(REPO / rel)
        assert not (other & _FORBIDDEN_IN_HOST), f"{rel} imports {sorted(other & _FORBIDDEN_IN_HOST)}"


def _unlock(path: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(path):
        os.chmod(dirpath, 0o700)
        for name in filenames:
            os.chmod(Path(dirpath) / name, 0o600)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=bundle-test", "-c", "user.email=bundle@example.invalid",
                           "-c", "commit.gpgsign=false", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source_commit(tmp_path):
    """A throwaway git repo holding exactly the companion files of THIS tree, committed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    extension = sorted(p.relative_to(REPO).as_posix() for p in (REPO / "chrome_companion" / "extension").rglob("*")
                       if p.is_file())
    for rel in [*extension, *builder.HOST_FILES]:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO / rel).read_bytes())
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bundle fixture")
    return repo, extension


def test_a_bundle_is_reproduced_and_verified_from_one_commit(tmp_path, source_commit, capsys):
    repo, extension = source_commit
    version = json.loads((REPO / "chrome_companion" / "extension" / "manifest.json").read_text())["version"]
    deploy = tmp_path / "deploy"
    try:
        builder.main([str(repo), "HEAD", str(deploy), "--version", version])
        summary = json.loads(capsys.readouterr().out)
        commit = _git(repo, "rev-parse", "HEAD")
        release = deploy / "releases" / f"{version}-{commit[:7]}"
        assert Path(summary["release"]) == release and summary["commit"] == commit
        record = json.loads((release / "DEPLOYMENT.json").read_text())
        assert record["commit"] == commit and record["tree"] == _git(repo, "rev-parse", "HEAD^{tree}")
        assert len(record["files"]) == len(extension) + len(builder.HOST_FILES)
        for entry in record["files"]:
            deployed = release / entry["deployed"]
            data = deployed.read_bytes()
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
            assert _git(repo, "hash-object", str(deployed)) == entry["git_blob"] == \
                _git(repo, "rev-parse", f"HEAD:{entry['source']}")
            assert data == (REPO / entry["source"]).read_bytes(), "the bundle is exactly the source tree"
            assert (deployed.stat().st_mode & 0o777) == 0o400
        for rel in extension:  # the unpacked extension Chrome loads
            assert (release / "extension" / Path(rel).relative_to("chrome_companion/extension")).is_file()
        assert (release / "DEPLOYMENT.json").stat().st_mode & 0o777 == 0o400
        assert (release.stat().st_mode & 0o777) == 0o500

        with pytest.raises(SystemExit, match="already exists"):  # a deployed release is never rewritten
            builder.main([str(repo), "HEAD", str(deploy), "--version", version])
        with pytest.raises(SystemExit, match="carries extension version"):
            builder.main([str(repo), "HEAD", str(tmp_path / "other"), "--version", "9.9.9"])

        # What an owner runs from the bundle: the bundled CLI and host must really import.
        clean_env = {"HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"]}
        (tmp_path / "home").mkdir()
        cli = subprocess.run([sys.executable, "-I", str(release / "host" / "scripts" / "chrome_companion_setup.py"),
                              "--companion-root", str(tmp_path / "root"), "status"],
                             capture_output=True, text=True, env=clean_env, timeout=60)
        assert cli.returncode == 0, cli.stderr
        status = json.loads(cli.stdout)
        assert status["installed"] is False and status["body"]["problem"] == "body_state_missing"
        host = subprocess.run([sys.executable, "-I", str(release / "host" / "chrome_companion" / "native_host.py")],
                              capture_output=True, text=True, env=clean_env, timeout=60)
        assert "Error" not in host.stderr.replace("usage", ""), host.stderr  # no ModuleNotFoundError / ImportError
    finally:
        _unlock(deploy)
