"""
App persistence — saves avatar paths, window state, preferences.
Uses a simple JSON file so nothing is lost between sessions.
"""
import json, os, threading
import config
from core.test_isolation import refuse_if_production_path

PREFS_PATH = os.path.join(config.DATA_DIR, "memory", "prefs.json")

_defaults = {
    "avatar_path": None,
    "user_avatar_path": None,
    "last_chat_id": None,
    "window_width": 1150,
    "window_height": 760,
    "tts_enabled": True,
    "tts_host": "http://localhost:8880",
    "tts_voice": "af_bella",
    "tts_speed": 1.0,
}

# WIRE-AUTONOMY-01: a background consumer now writes prefs (its spend ledger)
# while the GUI thread writes owner toggles. Every in-process writer takes this
# one re-entrant lock (update() -> save() re-enters it), so two writers can
# never interleave on the temp file or overwrite each other's keys.
_update_lock = threading.RLock()


def load() -> dict:
    refuse_if_production_path(PREFS_PATH)
    try:
        with open(PREFS_PATH, "r") as f:
            data = json.load(f)
            return {**_defaults, **data}
    except Exception:
        return dict(_defaults)

def save(prefs: dict) -> bool:
    """Returns True on success, False on failure (and logs why — this used
    to be a bare `except: pass`, so a failed save vanished with zero trace).
    Writes to a temp file in the same directory then os.replace()s it into
    place, so a crash mid-write can never leave prefs.json half-written —
    the swap is atomic at the filesystem level; the old file stays intact
    until the new one is fully flushed and ready."""
    refuse_if_production_path(PREFS_PATH)
    with _update_lock:
        # A temp name no other writer in this process (or another process) shares.
        tmp_path = f"{PREFS_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            os.makedirs(os.path.dirname(PREFS_PATH), exist_ok=True)
            with open(tmp_path, "w") as f:
                json.dump(prefs, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, PREFS_PATH)
            return True
        except Exception as e:
            print(f"[PERSISTENCE] save failed: {e}", flush=True)
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return False

def get(key: str):
    return load().get(key, _defaults.get(key))

def set(key: str, value):
    update({key: value})

def update(mapping: dict) -> bool:
    """PREFS-STALE-WRITE-01 repair primitive: fresh-load -> mutate owned keys
    -> atomic save, in ONE disk transaction.

    Invariant: no long-lived component may publish an authoritative
    whole-document prefs snapshot it loaded at an earlier time (MainWindow
    and the settings tabs used to hold startup-era self._prefs and republish
    it on New Chat / chat switch / persona switch / avatar change / My Human
    autosaves, silently reverting backend, model, per-backend context,
    disabled_tools, Telegram owner binding, and curated-profile state
    written after their snapshot was taken). The load() inside this function
    is the only authoritative read, so keys written by other components
    after the caller's snapshot can never be reverted. Callers may keep a
    local prefs dict as a READ cache, but must never persistence.save() it
    whole. Returns True on success (save()'s convention)."""
    with _update_lock:
        prefs = load()
        prefs.update(mapping)
        return save(prefs)


def set_if_unset(key_set, mapping: dict) -> str:
    """C1-S2 (PS-4): write `mapping` only if none of `key_set` is present,
    checked and written in ONE critical section, from a STRICT read.

    Unlike load(), an unreadable or corrupt prefs.json is never treated as
    empty: it answers "unreadable" and writes nothing, so a set-once value
    can never be replaced because the file couldn't be read. An absent file
    is empty. Returns "set", "already_set", "unreadable" or "write_failed"."""
    refuse_if_production_path(PREFS_PATH)
    keys = frozenset(key_set)
    with _update_lock:
        try:
            with open(PREFS_PATH, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            current = {}
        except OSError:
            return "unreadable"
        else:
            try:
                current = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                return "unreadable"
            if type(current) is not dict:
                return "unreadable"
        if any(k in current for k in keys):
            return "already_set"
        # Exactly what was read plus `mapping`: no defaults are injected, so a
        # set-once write never adds keys an export would have to classify.
        return "set" if save({**current, **mapping}) else "write_failed"


def read_strict() -> tuple:
    """PULSE-REFORGE-01: (status, prefs). status is "ok" with the parsed dict,
    "absent" with {} (no file yet), or "unreadable" with None (an I/O error,
    invalid JSON or a non-object document). Unlike load(), unreadable is never
    reported as empty or defaulted, so a caller can refuse instead of writing
    over a file it could not read."""
    refuse_if_production_path(PREFS_PATH)
    with _update_lock:
        try:
            with open(PREFS_PATH, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return "absent", {}
        except OSError:
            return "unreadable", None
        try:
            current = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return "unreadable", None
        if type(current) is not dict:
            return "unreadable", None
        return "ok", current


def update_strict(mapping: dict) -> str:
    """PULSE-REFORGE-01: merge `mapping` into prefs.json from a STRICT read,
    in ONE critical section, then save atomically.

    update() answers an unreadable prefs.json with the defaults and would
    then write them over the file; a policy change must never do that. Here an
    unreadable document answers "unreadable" and nothing is written, so a
    corrupt file is left exactly as it was for the owner to repair. Exactly
    what was read plus `mapping` is written: no defaults are injected.
    Returns "set", "unreadable" or "write_failed"."""
    with _update_lock:
        status, current = read_strict()
        if status == "unreadable":
            return "unreadable"
        return "set" if save({**current, **mapping}) else "write_failed"
