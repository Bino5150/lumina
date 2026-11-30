#!/usr/bin/env python3
"""Build a pinned Chrome Companion deployment bundle from ONE git commit.

    python scripts/chrome_companion_build_bundle.py <repo> <commit> <deploy_root> --version 0.3.0

Creates  <deploy_root>/releases/<version>-<commit7>/
            extension/                              (the unpacked extension Chrome loads)
            host/chrome_companion/<HOST_FILES>      (the native host, installer and body/migration code)
            host/scripts/chrome_companion_setup.py  (running THIS installer pins the launcher to host/)
            DEPLOYMENT.json                         (commit, tree, per-file git blob + sha256)

Every file comes from `git show <commit>:<path>` (never the working tree) and is
re-verified against its git blob id after writing. The directory is refused if it
already exists (a deployed release is never rewritten in place), and is made
read-only afterwards -- OPERATIONAL hygiene only: the owner's UID (and so any
process running as it, including Lumina's own tools) can still chmod it back.
Enforceable integrity belongs to AUTHORITY-PLANE-01A.

Provenance (BROWSER-COMPANION-MULTIVERSAL-01 Slice A): taken into tracked source
unchanged in behavior from
``reports/BROWSER-COMPANION-DEPLOYMENT-ISOLATION_EVIDENCE/build_bundle.py``
(2026-10-15, sha256 a0a625a8d1c1dc46d61cffde0ccdc4f93559ad5b1e9d307a94b051a067002cba),
which produced the pinned 0.3.0/0.4.1 releases. Differences: ``main(argv=None)`` so
it can be driven from tests, and HOST_FILES now lists every module the bundled
host, installer and setup script import. The original list was missing
``chrome_companion/interaction.py`` (imported by protocol.py since F0), so a bundle
cut from F0 or later would not have imported. tests/test_chrome_companion_build_bundle.py
derives the import closure from the sources and fails if this list ever lags.
"""
import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

HOST_FILES = ["chrome_companion/__init__.py", "chrome_companion/native_host.py", "chrome_companion/protocol.py",
              "chrome_companion/policy.py", "chrome_companion/interaction.py", "chrome_companion/state.py",
              "chrome_companion/body.py", "chrome_companion/migration.py", "chrome_companion/installer.py",
              "chrome_companion/owner_control.py", "scripts/chrome_companion_setup.py"]


def git(repo, *args, binary=False):
    out = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    return out.stdout if binary else out.stdout.decode().strip()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("commit")
    ap.add_argument("deploy_root")
    ap.add_argument("--version", required=True)
    a = ap.parse_args(argv)
    commit = git(a.repo, "rev-parse", "--verify", f"{a.commit}^{{commit}}")
    manifest = json.loads(git(a.repo, "show", f"{commit}:chrome_companion/extension/manifest.json"))
    if manifest.get("version") != a.version:
        sys.exit(f"refused: {commit[:7]} carries extension version {manifest.get('version')}, not {a.version}")
    ext_files = git(a.repo, "ls-tree", "-r", "--name-only", commit, "chrome_companion/extension").splitlines()
    release = Path(a.deploy_root).expanduser().absolute() / "releases" / f"{a.version}-{commit[:7]}"
    if release.exists():
        sys.exit(f"refused: {release} already exists; a deployed release is never rewritten")
    for parent in (release.parent.parent, release.parent):
        parent.mkdir(mode=0o700, exist_ok=True)
    release.mkdir(mode=0o700)
    plan = [(p, release / "extension" / Path(p).relative_to("chrome_companion/extension")) for p in ext_files]
    plan += [(p, release / "host" / p) for p in HOST_FILES]
    files = []
    for src, dst in plan:
        blob = git(a.repo, "rev-parse", f"{commit}:{src}")
        data = git(a.repo, "show", f"{commit}:{src}", binary=True)
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst.write_bytes(data)
        os.chmod(dst, 0o400)
        if git(a.repo, "hash-object", str(dst)) != blob:
            sys.exit(f"refused: {dst} does not match git blob {blob}")
        files.append({"source": src, "deployed": str(dst.relative_to(release)), "git_blob": blob,
                      "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
    record = {"kind": "lumina-chrome-companion-release", "version": a.version, "commit": commit,
              "tree": git(a.repo, "rev-parse", f"{commit}^{{tree}}"), "built_at": time.time(), "files": files,
              "note": "Load extension/ unpacked; run host/scripts/chrome_companion_setup.py install from THIS "
                      "directory so the launcher pins host/chrome_companion/native_host.py. Read-only mode is "
                      "operational hygiene, not an enforced boundary."}
    (release / "DEPLOYMENT.json").write_text(json.dumps(record, indent=1) + "\n")
    os.chmod(release / "DEPLOYMENT.json", 0o400)
    for d in sorted({p.parent for p in release.rglob("*")} | {release}, key=lambda p: len(p.parts), reverse=True):
        os.chmod(d, 0o500)
    print(json.dumps({"release": str(release), "commit": commit, "files": len(files),
                      "extension_files": len(ext_files)}, indent=1))


if __name__ == "__main__":
    main()
