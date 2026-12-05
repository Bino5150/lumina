#!/usr/bin/env python3
"""Read-only SQLite runtime preflight; no Lumina imports or persistent databases.

The default detects the known 3.51.0/3.51.1 WAL locking regression. --managed
also verifies the release-managed Linux Conda package/library identities.
Neither mode installs packages or substitutes a different SQLite binding.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import re
import sqlite3
import sys


MANIFEST = Path(__file__).resolve().parents[1] / "runtime/sqlite-conda-linux-64.json"


def load_manifest(path=MANIFEST):
    manifest = json.loads(Path(path).read_text())
    names = [p["name"] for p in manifest["packages"]]
    if manifest["schema"] != "lumina.sqlite.conda-linux-64.v1":
        raise ValueError("Unknown SQLite manifest schema")
    if len(names) != len(set(names)) or "sqlite" not in names:
        raise ValueError("Missing or duplicate SQLite package identity")
    if manifest["validated_runtime"]["sqlite_version"] in manifest["known_affected_versions"]:
        raise ValueError("Manifest selects a known affected SQLite version")
    for package in manifest["packages"]:
        if not re.fullmatch(r"[0-9a-f]{64}", package["sha256"]):
            raise ValueError("Invalid package SHA-256")
    return manifest


def runtime_snapshot():
    connection = sqlite3.connect(":memory:")
    try:
        source_id = connection.execute("SELECT sqlite_source_id()").fetchone()[0]
    finally:
        connection.close()
    libraries = []
    maps = Path("/proc/self/maps")
    if maps.exists():
        paths = set()
        for line in maps.read_text().splitlines():
            fields = line.split(maxsplit=5)
            if len(fields) == 6 and "libsqlite3.so" in fields[5]:
                paths.add(fields[5])
        for name in sorted(paths):
            path = Path(name)
            try:
                checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                checksum = None
            libraries.append({"path": name, "sha256": checksum})
    return {
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_source_id": source_id,
        "python_executable": sys.executable,
        "prefix": str(Path(sys.prefix).resolve()),
        "platform": sys.platform,
        "machine": platform.machine(),
        "native_libraries": libraries,
    }


def managed_records(prefix, manifest):
    records = {}
    for package in manifest["packages"]:
        name = f"{package['name']}-{package['version']}-{package['build']}.json"
        path = Path(prefix) / "conda-meta" / name
        if path.is_file():
            records[package["name"]] = json.loads(path.read_text())
    return records


def assess(snapshot, manifest, *, managed=False, records=None):
    errors = []
    version = snapshot.get("sqlite_version", "")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        errors.append("SQLite version is unavailable or unrecognized")
    elif version in manifest["known_affected_versions"]:
        errors.append(f"SQLite {version} has the known concurrent WAL open/close deadlock")
    if not managed:
        return errors

    if snapshot.get("platform") != "linux" or snapshot.get("machine") not in ("x86_64", "AMD64"):
        errors.append("The managed manifest applies only to Linux x86-64 Conda")
    expected = manifest["validated_runtime"]
    for field in ("sqlite_version", "sqlite_source_id"):
        if snapshot.get(field) != expected[field]:
            errors.append(f"Managed {field} does not match the validated build")
    native_path = str(Path(snapshot["prefix"]) / "lib" / expected["shared_library_basename"])
    libraries = snapshot.get("native_libraries", [])
    if libraries != [{"path": native_path, "sha256": expected["shared_library_sha256"]}]:
        errors.append("Loaded SQLite path/hash is missing, ambiguous or differs from the managed build")
    for package in manifest["packages"]:
        actual = (records or {}).get(package["name"], {})
        if any(actual.get(key) != package[key] for key in ("name", "version", "build", "sha256")):
            errors.append(f"Managed Conda record differs: {package['name']}")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--managed", action="store_true", help="Check exact Linux Conda identities")
    parser.add_argument("--json", action="store_true", help="Emit a machine-readable receipt")
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest()
        snapshot = runtime_snapshot()
        records = managed_records(snapshot["prefix"], manifest) if args.managed else None
        errors = assess(snapshot, manifest, managed=args.managed, records=records)
        receipt = {"check": "managed-identities" if args.managed else "known-locking-regression",
                   "ok": not errors, "runtime": snapshot, "errors": errors}
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        receipt = {"ok": False, "errors": [f"Runtime preflight unavailable: {exc}"]}
    if args.json:
        print(json.dumps(receipt, indent=2))
    elif receipt["ok"]:
        print(f"SQLite {receipt['runtime']['sqlite_version']}: {receipt['check']} passed")
    else:
        print("\n".join(receipt["errors"]), file=sys.stderr)
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
