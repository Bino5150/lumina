"""Per-body Chrome Companion root and identity (BROWSER-COMPANION-MULTIVERSAL-01 Slice A).

Lumina's persistent identity -- the shared soul -- may be reached from more than
one operating system (Mint, Kali). A Chrome Companion installation is NOT part of
that identity: its launcher names one OS's interpreter and pinned host, its host
manifest lives in one OS's home, its pairing names one Chrome profile, and its
socket lives in one OS's runtime directory. So the install record, pairing, host
config and launcher live under a per-body companion root, never in the soul.

Every state function in chrome_companion/state.py already takes "the directory
that holds chrome_companion/". Slice A simply stops handing it the soul: in
production that argument is now a body root. This module supplies the three things
that make that safe:

  * resolve_root()          where the body root is (explicit > env > per-lineage default),
  * refuse_soul_overlap()   a body root can never be, or sit inside, the soul,
  * verify_root()/identity  a marker (body.json) fingerprinting THIS machine, so a
                            body never silently adopts or overwrites state that
                            another body created, and unmarked state is never adopted.

Stdlib-only and config-free, like the rest of the package (the native host and the
owner CLI must not import Lumina's config).
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from chrome_companion import protocol, state

LINEAGES = ("dev", "release")
ROOT_ENV = "LUMINA_COMPANION_ROOT"
BODY_FILENAME = "body.json"
MACHINE_ID_PATH = "/etc/machine-id"      # module-level so tests can point it at a synthetic identity
OS_RELEASE_PATH = "/etc/os-release"
_STATE_NAMES = (state.INSTALL_FILENAME, state.PAIRING_FILENAME, "native_host")
_FP_DOMAIN = b"lumina-body-v1\0"


class BodyError(state.StateError):
    """A body-isolation refusal. ``code`` is stable and content-free; the message
    never contains a machine id."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


# ---------------------------------------------------------------------------
# Root resolution and the shared-soul guard
# ---------------------------------------------------------------------------

def default_root(lineage: str, *, home=None) -> Path:
    if lineage not in LINEAGES:
        raise BodyError("unknown_lineage", f"lineage must be one of {', '.join(LINEAGES)}")
    base = Path(home) if home is not None else Path(os.path.expanduser("~"))
    return base / ".local" / "share" / "lumina-companion" / lineage / "state"


def resolve_root(*, explicit=None, env=None, lineage=None) -> Path:
    """The body root: ``explicit`` (the CLI flag) beats ``LUMINA_COMPANION_ROOT``,
    which beats the per-lineage default -- and a default is only ever offered to
    the Lumina runtime, which knows its own lineage. The owner CLI passes no
    lineage, so it can never register a companion against a guessed body. The
    result is absolute and, like every path here, never resolved (state.py R4)."""
    env = os.environ if env is None else env
    raw = explicit if explicit not in (None, "") else env.get(ROOT_ENV) or None
    if raw is None:
        if lineage is None:
            raise BodyError("root_required", f"a companion root is required (--companion-root, or export {ROOT_ENV})")
        return state.absolute_path(default_root(lineage))
    text = os.fspath(raw)
    if not os.path.isabs(text):
        raise BodyError("root_not_absolute", "the companion root must be an absolute path")
    return state.absolute_path(text)


def soul_paths(*, extra=(), env=None, home=None) -> list[Path]:
    """Every directory that may be a shared soul on this machine: the selected data
    dir (``LUMINA_DATA_DIR``), any the caller knows (the runtime's ``config.DATA_DIR``)
    and the two default Lumina data directories."""
    env = os.environ if env is None else env
    base = Path(home) if home is not None else Path(os.path.expanduser("~"))
    found: list[Path] = []
    for candidate in (env.get("LUMINA_DATA_DIR"), *extra,
                      base / ".local" / "share" / "lumina", base / ".local" / "share" / "lumina-release"):
        if candidate not in (None, ""):
            path = Path(os.fspath(candidate))
            if path.is_absolute() and path not in found:
                found.append(path)
    return found


def _forms(path: Path) -> set[str]:
    forms = {os.path.normpath(os.fspath(path))}
    try:
        forms.add(os.path.realpath(os.fspath(path)))
    except OSError:
        pass
    return forms


def same_file(a, b) -> bool:
    """True if two paths name the same existing file object (never raises).
    Lives here, not in installer.py, because the installer's source guard forbids
    canonicalizing a path BEFORE the descriptor walk; this only compares two
    already-recorded launcher paths, and writes nothing."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _contains(outer: str, inner: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip("/") + "/")


def refuse_soul_overlap(root, souls) -> None:
    """The companion root must not be a soul, sit inside one, or have one nested inside it.
    (This is what makes ``--data-dir ~/.local/share/lumina install`` -- the command
    that used to overwrite the other OS's wiring -- impossible to repeat silently.)

    Scope, exactly: the root's own path, as written and with its links resolved, is
    compared the same two ways with each soul's path. That refuses a root that is a
    soul, is inside one, has a soul nested under it, or is itself a link into one.
    It does NOT look inside the root: a link placed under the root that points at a
    soul passes this function. That case is not covered here but by a separate,
    older rule in ``state.py`` (its "Accepted chain" paragraph): the final component
    of a directory companion state is written into is never a link -- only the
    relocated root itself may be one, the directories inside it may not -- so state
    cannot be written through such a link."""
    root_forms = _forms(Path(os.fspath(root)))
    for soul in souls:
        for soul_form in _forms(Path(os.fspath(soul))):
            if any(_contains(soul_form, r) or _contains(r, soul_form) for r in root_forms):
                raise BodyError("root_in_soul", "the companion root may not be, or sit inside, the shared "
                                "Lumina data directory (the soul); choose a per-body root")


def legacy_install_dirs(souls) -> list[Path]:
    """Soul directories that still hold a pre-Slice-A companion install record.
    Existence only: nothing here reads legacy state."""
    return [Path(os.fspath(s)) for s in souls
            if os.path.lexists(os.path.join(os.fspath(s), state.COMPANION_DIRNAME, state.INSTALL_FILENAME))]


# ---------------------------------------------------------------------------
# Body identity
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BodyIdentity:
    body_id: str
    machine_fp: str
    os_id: str
    lineage: str
    created_at: float

    @property
    def body_fp(self) -> str:
        """Short label for status/telemetry -- never the raw body id."""
        return hashlib.sha256(self.body_id.encode("utf-8")).hexdigest()[:12]


def machine_fingerprint() -> str:
    """Fingerprint of THIS operating-system install. Mint and Kali are separate
    installs with separate machine ids; the raw id is never stored or printed."""
    try:
        with open(MACHINE_ID_PATH, "rb") as handle:
            raw = handle.read(256).strip()
    except OSError as exc:
        raise BodyError("unidentified_body", f"this machine's identity is unreadable ({exc.strerror})") from None
    if len(raw) < 8:
        raise BodyError("unidentified_body", "this machine has no usable identity")
    return hashlib.sha256(_FP_DOMAIN + raw).hexdigest()[:16]


def os_label() -> str:
    """Human label only (never trusted for anything)."""
    try:
        with open(OS_RELEASE_PATH, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("ID="):
                    value = line[3:].strip().strip('"\'')
                    return value[:32] if value.isascii() and value.replace("-", "").replace("_", "").isalnum() else "unknown"
    except OSError:
        pass
    return "unknown"


def _identity_from(value: dict) -> BodyIdentity:
    try:
        body_id, machine_fp, os_id = value["body_id"], value["machine_fp"], value["os_id"]
        lineage, created = value["lineage"], value["created_at"]
    except KeyError as exc:
        raise BodyError("body_state_invalid", f"{BODY_FILENAME} lacks {exc.args[0]}") from None
    if (not isinstance(body_id, str) or not protocol.is_hex_id(body_id)
            or not isinstance(machine_fp, str) or len(machine_fp) != 16
            or not isinstance(os_id, str) or lineage not in LINEAGES
            or isinstance(created, bool) or not isinstance(created, (int, float))):
        raise BodyError("body_state_invalid", f"{BODY_FILENAME} is malformed")
    return BodyIdentity(body_id, machine_fp, os_id, lineage, float(created))


def load_identity(root) -> BodyIdentity | None:
    """The marker, or None if the root or marker does not exist. A present but
    malformed marker raises ``body_state_invalid``."""
    try:
        dir_fd = state.open_companion_dir(root, create=False)
    except state._Missing:
        return None
    try:
        try:
            value = state.read_private_json_at(dir_fd, BODY_FILENAME, path=state.companion_dir(root) / BODY_FILENAME)
        except state.StateError as exc:
            raise BodyError("body_state_invalid", str(exc)) from None
    finally:
        os.close(dir_fd)
    return None if value is None else _identity_from(value)


def has_companion_state(root) -> bool:
    """True if the root already holds install/pairing/host state (marker or not)."""
    try:
        dir_fd = state.open_companion_dir(root, create=False)
    except state._Missing:
        return False
    try:
        for name in _STATE_NAMES:
            try:
                os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return True
        return False
    finally:
        os.close(dir_fd)


def verify_root(root, *, lineage=None, create: bool = False) -> BodyIdentity:
    """Return this body's identity marker for ``root``, creating it only when
    ``create`` and the root holds no companion state at all.

    Refuses -- writing nothing -- with: ``unidentified_body`` (this machine cannot
    identify itself), ``foreign_body`` (marker made by another machine),
    ``wrong_lineage``, ``untracked_state`` (state without a marker: never
    adopted), ``body_state_invalid`` (corrupt marker), ``body_state_missing``
    (no marker and not creating), ``need_lineage`` (creating without one)."""
    ident = load_identity(root)
    if ident is not None:
        fingerprint = machine_fingerprint()
        if ident.machine_fp != fingerprint:
            raise BodyError("foreign_body", f"this companion root belongs to another body "
                            f"(marker {ident.machine_fp[:8]}, this machine {fingerprint[:8]})")
        if lineage is not None and ident.lineage != lineage:
            raise BodyError("wrong_lineage", f"this companion root is for the {ident.lineage} lineage, not {lineage}")
        return ident
    if has_companion_state(root):
        raise BodyError("untracked_state", "this companion root holds install state but no body marker; it will "
                        "not be adopted. Use a different root, or have the owner remove it")
    if not create:
        raise BodyError("body_state_missing", "no companion is installed for this body at the given root")
    if lineage not in LINEAGES:
        raise BodyError("need_lineage", "creating a companion root needs --lineage dev|release")
    ident = BodyIdentity(secrets.token_hex(16), machine_fingerprint(), os_label(), lineage, time.time())
    dir_fd = state.open_companion_dir(root, create=True)
    try:
        state.write_private_json_at(dir_fd, BODY_FILENAME, {
            "version": state.STATE_VERSION, "body_id": ident.body_id, "machine_fp": ident.machine_fp,
            "os_id": ident.os_id, "lineage": ident.lineage, "created_at": ident.created_at,
        }, path=state.companion_dir(root) / BODY_FILENAME)
    finally:
        os.close(dir_fd)
    return ident


def describe(root, *, lineage=None) -> dict:
    """Read-only, never-raising summary for ``status``: creates nothing."""
    out = {"root": os.fspath(root), "identified": False, "machine_match": None,
           "lineage": None, "matches_lineage": None, "body_fp": None, "problem": None}
    try:
        fingerprint = machine_fingerprint()
    except BodyError as exc:
        out["problem"] = exc.code
        fingerprint = None
    try:
        ident = load_identity(root)
    except state.StateError as exc:
        out["problem"] = getattr(exc, "code", "body_state_invalid")
        return out
    if ident is None:
        if out["problem"] is None:
            out["problem"] = "untracked_state" if has_companion_state(root) else "body_state_missing"
        return out
    out.update(identified=True, lineage=ident.lineage, body_fp=ident.body_fp, os_id=ident.os_id)
    if fingerprint is not None:
        out["machine_match"] = ident.machine_fp == fingerprint
        if not out["machine_match"]:
            out["problem"] = "foreign_body"
    if lineage is not None:
        out["matches_lineage"] = ident.lineage == lineage
        if not out["matches_lineage"] and out["problem"] is None:
            out["problem"] = "wrong_lineage"
    return out
