"""Synthetic two-body world for the BROWSER-COMPANION-MULTIVERSAL-01 tests.

A "body" is one operating-system install of Lumina: its own machine identity,
home, Chrome profile directory, runtime directory and companion root. Two bodies
here share ONE soul directory, exactly as Mint and Kali share the real one. All
paths are temporary and every identity is synthetic; nothing touches the real
home, Chrome, or any real Lumina data.
"""
from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

from chrome_companion import body, installer, protocol, state
from chrome_companion_testkit import EXT_ID, INSTANCE

MINT_MACHINE_ID = "mint-machine-id-aaaaaaaaaaaaaaaaaaaaaaaa\n"
KALI_MACHINE_ID = "kali-machine-id-bbbbbbbbbbbbbbbbbbbbbbbb\n"


def private_tree(path) -> Path:
    """Create ``path`` and every missing parent at 0700 (the walk refuses wider)."""
    path = Path(path)
    missing = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for level in reversed(missing):
        os.mkdir(level, 0o700)
        os.chmod(level, 0o700)
    return path


def tree_digest(root) -> dict:
    """Every entry under ``root``: kind, mode and (for files) sha256. Two equal
    digests mean byte-identical content AND permissions."""
    root = Path(root)
    out = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            path = Path(dirpath) / name
            info = os.lstat(path)
            rel = str(path.relative_to(root))
            if stat.S_ISREG(info.st_mode):
                out[rel] = ("file", stat.S_IMODE(info.st_mode), hashlib.sha256(path.read_bytes()).hexdigest())
            else:
                out[rel] = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode))
    return out


class Body:
    """One synthetic operating system sharing the world's soul."""

    def __init__(self, base: Path, name: str, machine_id: str):
        self.name = name
        self.machine_id = machine_id
        top = private_tree(base / name)
        self.home = private_tree(top / "home")
        self.runtime = private_tree(top / "run")
        self.config = private_tree(top / "config")
        self.chrome = private_tree(self.config / "google-chrome")
        self.registry = private_tree(self.chrome / "NativeMessagingHosts")
        self.root = top / "companion-root"              # deliberately not created
        self.machine_id_file = top / "machine-id"
        self.machine_id_file.write_text(machine_id)

    def enter(self, monkeypatch) -> "Body":
        """Become this body: its machine identity, home, runtime and Chrome dirs."""
        monkeypatch.setattr(body, "MACHINE_ID_PATH", str(self.machine_id_file))
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(self.runtime))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(self.config))
        monkeypatch.delenv("CHROME_CONFIG_HOME", raising=False)
        monkeypatch.delenv("LUMINA_DATA_DIR", raising=False)
        monkeypatch.delenv(body.ROOT_ENV, raising=False)
        return self

    @property
    def manifest(self) -> Path:
        return self.registry / f"{protocol.HOST_NAME}.json"

    def install(self, *, ext=EXT_ID, python_executable=None, lineage="dev", replace_manifest=False) -> dict:
        body.verify_root(self.root, lineage=lineage, create=True)
        return installer.install(self.root, extension_id=ext, chrome_dir=self.chrome,
                                 python_executable=python_executable or sys.executable,
                                 replace_manifest=replace_manifest)

    def pair(self, instance=INSTANCE, ext=EXT_ID):
        return state.save_pairing(self.root, instance_id=instance, extension_origin=protocol.extension_origin(ext))


class World:
    """A shared soul plus bodies."""

    def __init__(self, base: Path):
        self.base = Path(base)
        self.soul = private_tree(self.base / "soul")
        self.mint = Body(self.base, "mint", MINT_MACHINE_ID)
        self.kali = Body(self.base, "kali", KALI_MACHINE_ID)

    def legacy_install(self, owner: Body, *, ext=EXT_ID, instance=INSTANCE, python_executable=None) -> dict:
        """What the pre-per-body code did: install and pair INTO THE SOUL, against
        ``owner``'s Chrome. (It is the very same installer, pointed at the soul.)"""
        result = installer.install(self.soul, extension_id=ext, chrome_dir=owner.chrome,
                                   python_executable=python_executable or sys.executable)
        state.save_pairing(self.soul, instance_id=instance, extension_origin=protocol.extension_origin(ext))
        return result


def runtime_body_root(monkeypatch, root, *, socket_path, extension_id=EXT_ID):
    """Make ``root`` THIS body's companion root as the Lumina RUNTIME sees it: an
    identity marker for the installation's own lineage, an install record, and
    ``LUMINA_COMPANION_ROOT`` pointing at it. (Tests that build a real owner agent
    use this; the data directory is no longer where the companion is installed.)"""
    import data_directory
    body.verify_root(root, lineage=data_directory.DEFAULT_PROFILE, create=True)
    state.save_install(root, extension_id=extension_id, socket_path=socket_path)
    monkeypatch.setenv(body.ROOT_ENV, str(root))
    return root
