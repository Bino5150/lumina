"""Explicit, idempotent, reversible migration of a pre-Slice-A companion install
(BROWSER-COMPANION-MULTIVERSAL-01 Slice A).

Before Slice A the install record, the ONE pairing, the host config and the
launcher lived in the shared soul (<soul>/chrome_companion/). Slice A moves that
state to a per-body root. This module is the ONLY code that reads the legacy
location; the hub, the tools and every other command never fall back to it.

    stage     copy the legacy wiring into the body root. Nothing outside the body
              root is touched; the legacy files are only read, never changed.
    activate  point Chrome's host manifest at the staged launcher, saving the exact
              prior manifest bytes first.
    rollback  put the saved manifest bytes back. Staged state is kept.

What migration deliberately does NOT do: it never upgrades the native host (the
staged launcher is the legacy launcher with exactly one substitution, the --config
path, so the legacy interpreter and the legacy pinned host script are preserved),
never changes the extension, and never rotates the pairing (same instance id, same
origin, same timestamps). Every phase is safe to repeat.

A body adopts legacy state only if it can prove the state is its own: THIS
machine's Chrome host manifest must register the legacy launcher, and the legacy
launcher's interpreter and host script must exist here. Another OS that merely
sees the soul (a bind mount) satisfies neither, and adopts nothing.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from pathlib import Path

from chrome_companion import body, installer, protocol, state

MIGRATION_DIRNAME = "migration"
RECORD_FILENAME = "record.json"
PRIOR_MANIFEST_FILENAME = "prior_manifest.json"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _fail(code: str, message: str):
    raise body.BodyError(code, message)


# ---------------------------------------------------------------------------
# Reading the legacy wiring (read-only) and proving it is this body's own
# ---------------------------------------------------------------------------

def read_legacy(legacy_data_dir, chrome_dir=None) -> dict:
    """Parsed, validated legacy wiring plus its fingerprints. Raises a stable
    ``legacy_*`` code for anything missing, inconsistent, unusable or not this
    body's own. Writes nothing."""
    legacy = state.absolute_path(legacy_data_dir)
    host_dir = installer.native_host_dir(legacy)
    try:
        companion_fd = state.open_companion_dir(legacy, create=False)
    except state.StateError as exc:
        _fail("legacy_not_found", f"no readable legacy companion directory under {legacy} ({exc})")
    try:
        install_value = state.read_private_json_at(companion_fd, state.INSTALL_FILENAME,
                                                   path=state.companion_dir(legacy) / state.INSTALL_FILENAME)
        pairing_value = state.read_private_json_at(companion_fd, state.PAIRING_FILENAME,
                                                   path=state.companion_dir(legacy) / state.PAIRING_FILENAME)
        try:
            host_fd = state.open_private_subdir(companion_fd, installer.NATIVE_HOST_DIRNAME, create=False,
                                                path=host_dir)
        except state.StateError:
            host_fd = None
        config_value, launcher_raw = None, None
        if host_fd is not None:
            try:
                config_value = state.read_private_json_at(host_fd, installer.HOST_CONFIG_FILENAME,
                                                          path=host_dir / installer.HOST_CONFIG_FILENAME)
                launcher_raw = installer._read_regular_at(host_fd, installer.LAUNCHER_FILENAME)
            finally:
                os.close(host_fd)
    except state.StateError as exc:
        if isinstance(exc, body.BodyError):
            raise
        _fail("legacy_unreadable", str(exc))
    finally:
        os.close(companion_fd)
    missing = [name for name, value in (("install.json", install_value), ("pairing.json", pairing_value),
                                        ("host_config.json", config_value), ("launcher", launcher_raw))
               if value is None]
    if missing:
        _fail("legacy_incomplete", f"legacy companion state is missing: {', '.join(missing)}")
    origin = install_value.get("extension_origin")
    if protocol.extension_id_from_origin(origin) is None or not isinstance(install_value.get("socket_path"), str) \
            or not protocol.is_hex_id(pairing_value.get("instance_id")) \
            or pairing_value.get("extension_origin") != origin \
            or config_value.get("extension_origin") != origin \
            or config_value.get("socket_path") != install_value["socket_path"]:
        _fail("legacy_inconsistent", "legacy install.json, pairing.json and host_config.json do not agree")
    try:
        launcher_text = launcher_raw.decode("utf-8")
        interpreter, host_script, config_arg = installer.parse_launcher(launcher_text)
    except (UnicodeDecodeError, state.StateError) as exc:
        _fail("legacy_launcher_unusable", f"the legacy launcher is not in the generated shape ({exc})")
    if config_arg != str(host_dir / installer.HOST_CONFIG_FILENAME):
        _fail("legacy_launcher_unusable", "the legacy launcher does not point at the legacy host config")
    if not (os.path.isfile(interpreter) and os.access(interpreter, os.X_OK)) \
            or not (os.path.isfile(host_script) and os.access(host_script, os.R_OK)):
        _fail("legacy_launcher_unusable", "the legacy launcher's interpreter or pinned host script does not "
              "exist on this machine, so this body cannot be the one it was installed for")
    # Ownership proof: THIS machine's Chrome must already register the legacy launcher.
    legacy_launcher = str(host_dir / installer.LAUNCHER_FILENAME)
    try:
        manifest = installer.read_manifest(installer.host_manifest_path(chrome_dir))
    except state.StateError:
        manifest = None
    if manifest is None or manifest[0] is None or manifest[0].get("path") != legacy_launcher \
            or manifest[0].get("allowed_origins") != [origin]:
        _fail("legacy_not_registered_here", "this machine's Chrome does not register the legacy companion "
              "launcher, so the legacy state may belong to another body; nothing was adopted")
    return {
        "data_dir": str(legacy), "origin": origin, "socket_path": install_value["socket_path"],
        "installed_at": install_value.get("installed_at", 0), "paired_at": pairing_value.get("paired_at", 0),
        "instance_id": pairing_value["instance_id"], "launcher_text": launcher_text,
        "fingerprints": {"install.json": _sha(_json_bytes(install_value)),
                         "pairing.json": _sha(_json_bytes(pairing_value)),
                         "host_config.json": _sha(_json_bytes(config_value)),
                         "launcher": _sha(launcher_raw)},
    }


def _expected(legacy: dict, root: Path, socket_path: str) -> dict[str, bytes]:
    """The exact bytes stage writes, derived only from the legacy wiring, the body
    root and the new socket path -- so a repeat computes identical bytes."""
    config_path = installer.native_host_dir(root) / installer.HOST_CONFIG_FILENAME
    return {
        state.INSTALL_FILENAME: _json_bytes({"version": state.STATE_VERSION, "extension_origin": legacy["origin"],
                                             "socket_path": socket_path, "installed_at": legacy["installed_at"]}),
        state.PAIRING_FILENAME: _json_bytes({"version": state.STATE_VERSION, "instance_id": legacy["instance_id"],
                                             "extension_origin": legacy["origin"], "paired_at": legacy["paired_at"]}),
        installer.HOST_CONFIG_FILENAME: _json_bytes({"version": state.STATE_VERSION,
                                                     "extension_origin": legacy["origin"],
                                                     "socket_path": socket_path}),
        installer.LAUNCHER_FILENAME: installer.rewrite_launcher_config(
            legacy["launcher_text"], config_path).encode("utf-8"),
    }


# ---------------------------------------------------------------------------
# The migration record (inside the body root)
# ---------------------------------------------------------------------------

def _migration_fd(companion_fd: int, root: Path, *, create: bool) -> int:
    return state.open_private_subdir(companion_fd, MIGRATION_DIRNAME, create=create,
                                     path=state.companion_dir(root) / MIGRATION_DIRNAME)


def load_record(root) -> dict | None:
    root = state.absolute_path(root)
    try:
        companion_fd = state.open_companion_dir(root, create=False)
    except state._Missing:
        return None
    try:
        try:
            migration_fd = _migration_fd(companion_fd, root, create=False)
        except state._Missing:
            return None
        try:
            return state.read_private_json_at(migration_fd, RECORD_FILENAME,
                                              path=state.companion_dir(root) / MIGRATION_DIRNAME / RECORD_FILENAME)
        finally:
            os.close(migration_fd)
    finally:
        os.close(companion_fd)


def _save_record(root: Path, record: dict) -> None:
    companion_fd = state.open_companion_dir(root, create=True)
    try:
        migration_fd = _migration_fd(companion_fd, root, create=True)
        try:
            state.write_private_json_at(migration_fd, RECORD_FILENAME, dict(record, version=state.STATE_VERSION),
                                        path=state.companion_dir(root) / MIGRATION_DIRNAME / RECORD_FILENAME)
        finally:
            os.close(migration_fd)
    finally:
        os.close(companion_fd)


def _read_prior(root: Path) -> bytes | None:
    try:
        companion_fd = state.open_companion_dir(root, create=False)
    except state._Missing:
        return None
    try:
        try:
            migration_fd = _migration_fd(companion_fd, root, create=False)
        except state._Missing:
            return None
        try:
            return installer._read_regular_at(migration_fd, PRIOR_MANIFEST_FILENAME)
        finally:
            os.close(migration_fd)
    finally:
        os.close(companion_fd)


# ---------------------------------------------------------------------------
# stage
# ---------------------------------------------------------------------------

def _existing_artifacts(root: Path) -> dict[str, bytes | None]:
    """Raw bytes of the four wiring files currently in the body root (None = absent)."""
    out: dict[str, bytes | None] = {name: None for name in
                                    (state.INSTALL_FILENAME, state.PAIRING_FILENAME,
                                     installer.HOST_CONFIG_FILENAME, installer.LAUNCHER_FILENAME)}
    try:
        companion_fd = state.open_companion_dir(root, create=False)
    except state._Missing:
        return out
    try:
        out[state.INSTALL_FILENAME] = installer._read_regular_at(companion_fd, state.INSTALL_FILENAME)
        out[state.PAIRING_FILENAME] = installer._read_regular_at(companion_fd, state.PAIRING_FILENAME)
        try:
            host_fd = state.open_private_subdir(companion_fd, installer.NATIVE_HOST_DIRNAME, create=False,
                                                path=installer.native_host_dir(root))
        except state._Missing:
            return out
        try:
            out[installer.HOST_CONFIG_FILENAME] = installer._read_regular_at(host_fd, installer.HOST_CONFIG_FILENAME)
            out[installer.LAUNCHER_FILENAME] = installer._read_regular_at(host_fd, installer.LAUNCHER_FILENAME)
        finally:
            os.close(host_fd)
    finally:
        os.close(companion_fd)
    return out


def _socket_for(root: Path) -> str | None:
    """The socket path a stage into ``root`` uses: derived from the body
    companion directory's own identity (None if it does not exist yet)."""
    try:
        companion_fd = state.open_companion_dir(root, create=False)
    except state._Missing:
        return None
    try:
        return state.default_socket_path(companion_fd, root)
    finally:
        os.close(companion_fd)


def stage(root, *, legacy_data_dir, lineage, chrome_dir=None, apply: bool = False) -> dict:
    """Copy the legacy wiring into the body root (``apply=True``), or report what
    would happen (the default). Repeating is a no-op. Never writes outside
    ``root``; never modifies the legacy state."""
    root = state.absolute_path(root)
    body.refuse_soul_overlap(root, [state.absolute_path(legacy_data_dir)])
    legacy = read_legacy(legacy_data_dir, chrome_dir)
    ident = body.load_identity(root)
    machine = body.machine_fingerprint()
    if ident is not None and ident.machine_fp != machine:
        _fail("foreign_body", "this companion root belongs to another body")
    if ident is not None and ident.lineage != lineage:
        _fail("wrong_lineage", f"this companion root is for the {ident.lineage} lineage, not {lineage}")
    record = load_record(root)
    existing = _existing_artifacts(root)
    present = any(value is not None for value in existing.values())
    if ident is None and present:
        _fail("untracked_state", "this companion root holds install state but no body marker; it will not be adopted")
    report = {"legacy": legacy["data_dir"], "root": str(root), "lineage": lineage,
              "preserved": {"interpreter_and_host_script": True, "pairing_instance_fingerprint":
                            state.instance_fingerprint(legacy["instance_id"]), "extension_origin": legacy["origin"]}}
    plan = "fresh"
    if present:
        expected = _expected(legacy, root, _socket_for(root))
        if record is not None and record.get("source") != legacy["fingerprints"]:
            changed = sorted(name for name in legacy["fingerprints"]
                             if (record.get("source") or {}).get(name) != legacy["fingerprints"][name])
            _fail("legacy_changed_since_stage", f"the legacy state changed since it was staged ({', '.join(changed)}); "
                  "nothing was written")
        interrupted = record is not None and not record.get("complete")
        # An interrupted stage may have written only some of its files; each one
        # present must still be exactly what this stage would write.
        acceptable = all(existing[name] in ((None, expected[name]) if interrupted else (expected[name],))
                         for name in expected)
        if not acceptable:
            _fail("body_state_exists", "this companion root already holds different wiring; it will not be overwritten")
        plan = "already_staged" if record is not None and record.get("complete") else "resume"
    elif record is not None and not record.get("complete"):
        plan = "resume"
    if not apply:
        return dict(report, action="dry_run", plan=plan, writes=0)
    if plan == "already_staged":
        return dict(report, action="already_staged", writes=0)

    body.verify_root(root, lineage=lineage, create=True)
    companion_fd = state.open_companion_dir(root, create=True)
    try:
        socket_path = state.default_socket_path(companion_fd, root)
        expected = _expected(legacy, root, socket_path)
        pending = {"version": state.STATE_VERSION, "source_data_dir": legacy["data_dir"],
                   "source": legacy["fingerprints"], "complete": False, "staged_at": time.time()}
        _save_record(root, pending)
        host_dir = installer.native_host_dir(root)
        host_fd = state.open_private_subdir(companion_fd, installer.NATIVE_HOST_DIRNAME, create=True, path=host_dir)
        try:
            state.write_file_at(host_fd, installer.HOST_CONFIG_FILENAME, expected[installer.HOST_CONFIG_FILENAME],
                                mode=0o600, path=host_dir / installer.HOST_CONFIG_FILENAME)
            state.write_file_at(host_fd, installer.LAUNCHER_FILENAME, expected[installer.LAUNCHER_FILENAME],
                                mode=0o700, path=host_dir / installer.LAUNCHER_FILENAME)
        finally:
            os.close(host_fd)
        # The pairing and the install record come last: until both exist the root is
        # truthfully "not installed", so an interrupted stage can never look usable.
        state.write_file_at(companion_fd, state.PAIRING_FILENAME, expected[state.PAIRING_FILENAME], mode=0o600,
                            path=state.companion_dir(root) / state.PAIRING_FILENAME)
        state.write_file_at(companion_fd, state.INSTALL_FILENAME, expected[state.INSTALL_FILENAME], mode=0o600,
                            path=state.companion_dir(root) / state.INSTALL_FILENAME)
    finally:
        os.close(companion_fd)
    # Read it all back through the normal loaders before declaring it staged.
    install_record, pairing_record = state.load_install(root), state.load_pairing(root)
    if install_record is None or pairing_record is None \
            or install_record.extension_origin != legacy["origin"] \
            or pairing_record.instance_id != legacy["instance_id"]:
        _fail("stage_verification_failed", "the staged wiring did not read back as written")
    bad = [c["code"] for c in installer.check_wiring(root, chrome_dir)
           if not c["ok"] and c["check"] != "manifest_registers_this_launcher"]
    if bad:
        _fail("stage_verification_failed", f"the staged wiring is inconsistent ({', '.join(bad)})")
    _save_record(root, dict(pending, complete=True))
    return dict(report, action="staged", resumed=(plan == "resume"), writes=6,
                socket_path_changed=(install_record.socket_path != legacy["socket_path"]),
                next="restart Lumina on this code, then run migrate --activate")


# ---------------------------------------------------------------------------
# activate / rollback (the only operations that touch Chrome's host manifest)
# ---------------------------------------------------------------------------

def _staged_launcher(root: Path) -> str:
    return str(installer.native_host_dir(root) / installer.LAUNCHER_FILENAME)


def _write_manifest(manifest_path: Path, data: bytes) -> None:
    registry_fd = state.open_trusted_dir(manifest_path.parent, create=False, private=False)
    try:
        state.write_file_at(registry_fd, manifest_path.name, data, mode=0o600, path=manifest_path)
    finally:
        os.close(registry_fd)


def _activated_bytes(prior_obj: dict, staged_launcher: str) -> bytes:
    return (json.dumps(dict(prior_obj, path=staged_launcher), indent=2) + "\n").encode("utf-8")


def activate(root, *, lineage, chrome_dir=None) -> dict:
    root = state.absolute_path(root)
    body.verify_root(root, lineage=lineage, create=False)
    record = load_record(root)
    if record is None or not record.get("complete"):
        _fail("not_staged", "no completed staging exists in this companion root; run migrate --stage first")
    bad = [c["code"] for c in installer.check_wiring(root, chrome_dir)
           if not c["ok"] and c["check"] != "manifest_registers_this_launcher"]
    if bad:
        _fail("staged_state_inconsistent", f"the staged wiring is inconsistent ({', '.join(bad)}); nothing changed")
    manifest_path = installer.host_manifest_path(chrome_dir)
    try:
        current = installer.read_manifest(manifest_path)
    except state.StateError as exc:
        _fail("manifest_unsafe", str(exc))
    if current is None:
        _fail("manifest_missing", "Chrome's host manifest does not exist; nothing changed")
    obj, raw = current
    if obj is None:
        _fail("manifest_unreadable", "Chrome's host manifest is not a JSON object; nothing changed")
    staged = _staged_launcher(root)
    legacy_launcher = str(installer.native_host_dir(state.absolute_path(record["source_data_dir"]))
                          / installer.LAUNCHER_FILENAME)
    note = "Lumina's hub must be running this code (it listens on the staged socket) for Chrome to connect."
    if obj.get("path") == staged:
        prior = _read_prior(root)
        if record.get("activated_at"):
            return {"action": "already_active", "root": str(root), "note": note}
        if prior is not None:  # interrupted between the swap and the record update: finish truthfully
            _save_record(root, dict(record, activated_at=time.time(), activated_manifest_sha256=_sha(raw)))
            return {"action": "activated", "resumed": True, "root": str(root), "note": note}
        return {"action": "already_active", "root": str(root), "rollback_available": False,
                "note": "the manifest already registers the staged launcher but migrate saved no prior manifest, "
                        "so --rollback is not available. " + note}
    if obj.get("path") != legacy_launcher:
        _fail("manifest_changed", "Chrome's host manifest registers neither the legacy nor the staged launcher; "
              "nothing changed")
    # Save the exact prior bytes (and prove the swap is reversible) BEFORE swapping.
    companion_fd = state.open_companion_dir(root, create=False)
    try:
        migration_fd = _migration_fd(companion_fd, root, create=True)
        try:
            state.write_file_at(migration_fd, PRIOR_MANIFEST_FILENAME, raw, mode=0o600,
                                path=state.companion_dir(root) / MIGRATION_DIRNAME / PRIOR_MANIFEST_FILENAME)
        finally:
            os.close(migration_fd)
    finally:
        os.close(companion_fd)
    pending = dict(record, prior_manifest_sha256=_sha(raw), activated_at=None, rolled_back_at=None)
    _save_record(root, pending)
    new_bytes = _activated_bytes(obj, staged)
    _write_manifest(manifest_path, new_bytes)
    _save_record(root, dict(pending, activated_at=time.time(), activated_manifest_sha256=_sha(new_bytes)))
    return {"action": "activated", "root": str(root), "resumed": False, "note": note}


def rollback(root, *, lineage, chrome_dir=None) -> dict:
    root = state.absolute_path(root)
    body.verify_root(root, lineage=lineage, create=False)
    record = load_record(root)
    prior = _read_prior(root)
    if record is None or prior is None:
        _fail("not_activated", "migrate saved no prior manifest in this companion root, so there is nothing to roll back")
    manifest_path = installer.host_manifest_path(chrome_dir)
    try:
        current = installer.read_manifest(manifest_path)
    except state.StateError as exc:
        _fail("manifest_unsafe", str(exc))
    if current is None:
        _fail("manifest_missing", "Chrome's host manifest does not exist; nothing changed")
    _obj, raw = current
    if _sha(raw) == _sha(prior):
        return {"action": "already_rolled_back", "root": str(root)}
    try:
        prior_obj = json.loads(prior.decode("utf-8"))
    except ValueError:
        prior_obj = None
    if not isinstance(prior_obj, dict) or raw != _activated_bytes(prior_obj, _staged_launcher(root)):
        _fail("manifest_changed", "Chrome's host manifest is not the one migrate activated; nothing changed")
    _write_manifest(manifest_path, prior)
    _save_record(root, dict(record, rolled_back_at=time.time(), activated_at=None))
    return {"action": "rolled_back", "root": str(root),
            "note": "staged state is kept; the legacy state was never modified"}
