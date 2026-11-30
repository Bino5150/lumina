#!/usr/bin/env python3
"""Owner CLI for Lumina's Chrome Companion (BROWSER-COMPANION-01A, per-body since MULTIVERSAL-01 Slice A).

    python scripts/chrome_companion_setup.py --companion-root DIR --lineage dev|release install --extension-id ID
    python scripts/chrome_companion_setup.py --companion-root DIR pair INSTANCE_ID
    python scripts/chrome_companion_setup.py --companion-root DIR status
    python scripts/chrome_companion_setup.py --companion-root DIR unpair
    python scripts/chrome_companion_setup.py --companion-root DIR uninstall
    python scripts/chrome_companion_setup.py --companion-root DIR --lineage L migrate --from-data-dir SOUL
                                              [--stage | --activate | --rollback]

--companion-root is THIS BODY's companion root: the install record, the one
pairing, the host config and the launcher live there, never in the shared Lumina
data directory (the soul), so Mint and Kali each keep their own and neither can
overwrite the other's. It is required (LUMINA_COMPANION_ROOT is honored when
exported) so a companion can never be silently registered against the wrong body.
A root that is, or sits inside, a Lumina data directory is refused.
The lineage (dev/release) is only needed when a root is first created.

Upgrading an existing install: `migrate --from-data-dir <soul>` previews, `--stage`
copies the legacy wiring into this body's root (keeping the pinned host and the
pairing), `--activate` points Chrome at it, `--rollback` undoes the activation.
The legacy files are never modified.

This script never imports Lumina's config (no import-time data migration side effects).

Steps (owner, once, fresh install):
  1. chrome://extensions -> Developer mode -> Load unpacked ->
     <repo>/chrome_companion/extension   (in Lumina's Chrome profile)
  2. install --extension-id <the ID Chrome shows for it>
  3. open the extension popup, copy its Pairing ID, run: pair <that ID>
  4. (re)start Lumina
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chrome_companion import body, installer, migration, state  # noqa: E402


def _root(args, *, must_exist: bool = True) -> Path:
    raw = args.companion_root or os.environ.get(body.ROOT_ENV)
    if not raw:
        raise SystemExit("error: --companion-root is required (this body's Companion root, never the shared Lumina "
                         f"data directory; {body.ROOT_ENV} is honored when exported)")
    # Never resolved (R4 / AR4): the walk must see the path as given.
    root = body.resolve_root(explicit=state.absolute_path(Path(raw).expanduser()))
    extra = [args.from_data_dir] if getattr(args, "from_data_dir", None) else []
    body.refuse_soul_overlap(root, body.soul_paths(extra=extra))
    exists = state.check_data_dir(root)  # a hostile chain raises StateError -> exit 1
    if must_exist and not exists:
        raise SystemExit(f"error: companion root does not exist: {root}")
    return root


def cmd_install(args) -> int:
    root = _root(args, must_exist=False)
    installer.guard_manifest(root, replace_manifest=args.replace_manifest)  # refuse before anything is written
    body.verify_root(root, lineage=args.lineage, create=True)
    result = installer.install(root, extension_id=args.extension_id.strip(), replace_manifest=args.replace_manifest)
    print(f"Companion root:  {root}")
    print(f"Extension:       {result['extension_origin']}")
    print(f"Host manifest:   {result['host_manifest']}")
    print(f"Host launcher:   {result['launcher']}")
    print(f"Hub socket:      {result['socket_path']}")
    print("Next: open the Lumina Companion popup in Chrome, copy its Pairing ID, then run")
    print(f"  python scripts/{Path(__file__).name} --companion-root {root} pair <PAIRING-ID>")
    return 0


def _verified(root, args):
    """This body's identity marker for an EXISTING root; a root with nothing
    installed says so in the owner's terms."""
    try:
        return body.verify_root(root, lineage=args.lineage)
    except body.BodyError as exc:
        if exc.code == "body_state_missing":
            raise SystemExit(f"error: no companion is installed for this body at {root} -- run install first") from None
        raise


def cmd_pair(args) -> int:
    root = _root(args)
    _verified(root, args)
    install = state.load_install(root)
    if install is None:
        raise SystemExit("error: not installed for this companion root -- run install first")
    record = state.save_pairing(root, instance_id=args.instance_id,
                                extension_origin=install.extension_origin)
    print(f"Paired Chrome instance {state.format_instance_id(record.instance_id)}")
    print(f"  fingerprint {state.instance_fingerprint(record.instance_id)} for {record.extension_origin}")
    print("Any other Chrome profile/instance of this extension will be refused.")
    return 0


def cmd_unpair(args) -> int:
    root = _root(args)
    _verified(root, args)
    removed = state.clear_pairing(root)
    print("Pairing removed." if removed else "No pairing existed.")
    return 0


def cmd_status(args) -> int:
    """Read-only: creates nothing, adopts nothing, and says so truthfully."""
    root = _root(args, must_exist=False)
    install = state.load_install(root)
    pairing = state.load_pairing(root)
    manifest_path = installer.host_manifest_path()
    checks = installer.check_wiring(root)
    extra = [args.from_data_dir] if getattr(args, "from_data_dir", None) else []
    legacy = []
    for path in body.legacy_install_dirs(body.soul_paths(extra=extra)):
        try:
            migration.read_legacy(path)
            legacy.append({"data_dir": str(path), "install_present": True, "migratable_here": True})
        except state.StateError as exc:
            legacy.append({"data_dir": str(path), "install_present": True, "migratable_here": False,
                           "code": getattr(exc, "code", "legacy_unreadable")})
    print(json.dumps({
        "companion_root": str(root),
        "installed": install is not None,
        "extension_origin": install.extension_origin if install else None,
        "socket_path": install.socket_path if install else None,
        "host_manifest": str(manifest_path) if manifest_path.exists() else None,
        "paired_instance_fingerprint": state.instance_fingerprint(pairing.instance_id) if pairing else None,
        "body": body.describe(root, lineage=args.lineage),
        "consistent": install is not None and all(check["ok"] for check in checks),
        "consistency": checks,
        "legacy_in_soul": legacy,
    }, indent=2))
    return 0


def cmd_uninstall(args) -> int:
    root = _root(args)
    _verified(root, args)
    for path in installer.uninstall(root):
        print(f"removed {path}")
    return 0


def cmd_migrate(args) -> int:
    root = _root(args, must_exist=False)
    if args.lineage is None:
        raise SystemExit("error: migrate needs --lineage dev|release")
    if args.activate or args.rollback:
        run = migration.activate if args.activate else migration.rollback
        result = run(root, lineage=args.lineage)
    else:
        if not args.from_data_dir:
            raise SystemExit("error: migrate needs --from-data-dir (the legacy Lumina data directory to read)")
        result = migration.stage(root, legacy_data_dir=args.from_data_dir, lineage=args.lineage, apply=args.stage)
    print(json.dumps(result, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Lumina Chrome Companion installer / pairing (per body)")
    parser.add_argument("--companion-root", help="this body's Companion root (LUMINA_COMPANION_ROOT)")
    parser.add_argument("--lineage", choices=body.LINEAGES, help="dev or release; needed only when a root is first created")
    parser.add_argument("--data-dir", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    p_install = sub.add_parser("install", help="register the native host for an extension ID")
    p_install.add_argument("--extension-id", required=True)
    p_install.add_argument("--replace-manifest", action="store_true",
                           help="deliberately take over Chrome's host manifest from another launcher")
    p_install.set_defaults(fn=cmd_install)
    p_pair = sub.add_parser("pair", help="enroll the Chrome extension instance shown in the popup")
    p_pair.add_argument("instance_id")
    p_pair.set_defaults(fn=cmd_pair)
    sub.add_parser("unpair", help="remove the enrolled instance").set_defaults(fn=cmd_unpair)
    p_status = sub.add_parser("status", help="show install/pairing/consistency state (read-only)")
    p_status.add_argument("--from-data-dir", help="also look for a legacy install in this data directory")
    p_status.set_defaults(fn=cmd_status)
    sub.add_parser("uninstall", help="remove this root's companion registration").set_defaults(fn=cmd_uninstall)
    p_migrate = sub.add_parser("migrate", help="move a pre-per-body install out of the shared data directory")
    p_migrate.add_argument("--from-data-dir", help="the legacy Lumina data directory (read only)")
    phase = p_migrate.add_mutually_exclusive_group()
    phase.add_argument("--stage", action="store_true", help="copy the legacy wiring into this root (default: preview)")
    phase.add_argument("--activate", action="store_true", help="point Chrome's host manifest at the staged launcher")
    phase.add_argument("--rollback", action="store_true", help="restore the manifest saved by --activate")
    p_migrate.set_defaults(fn=cmd_migrate)
    args = parser.parse_args(argv)
    if args.data_dir:
        raise SystemExit("error: --data-dir is no longer accepted: Companion state lives in a per-body root, never in "
                         "the shared Lumina data directory. Use --companion-root; to move an existing install run "
                         "`migrate --from-data-dir DIR`.")
    try:
        return args.fn(args)
    except state.StateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
