"""Runtime identity regression checks; no production state or provider access."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_sqlite_runtime.py"
spec = importlib.util.spec_from_file_location("sqlite_runtime_preflight", SCRIPT)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class SQLiteRuntimePolicyTests(unittest.TestCase):
    def setUp(self):
        self.manifest = preflight.load_manifest()
        runtime = self.manifest["validated_runtime"]
        self.snapshot = {"sqlite_version": runtime["sqlite_version"],
                         "sqlite_source_id": runtime["sqlite_source_id"],
                         "platform": "linux", "machine": "x86_64", "prefix": "/example/conda",
                         "native_libraries": [{"path": "/example/conda/lib/" + runtime["shared_library_basename"],
                                               "sha256": runtime["shared_library_sha256"]}]}
        self.records = {p["name"]: dict(p) for p in self.manifest["packages"]}

    def managed_errors(self):
        return preflight.assess(self.snapshot, self.manifest, managed=True, records=self.records)

    def test_both_affected_releases_are_rejected(self):
        for version in ("3.51.0", "3.51.1"):
            with self.subTest(version=version):
                self.snapshot["sqlite_version"] = version
                self.assertTrue(preflight.assess(self.snapshot, self.manifest))

    def test_older_unaffected_and_fixed_releases_are_not_arbitrarily_rejected(self):
        for version in ("3.50.4", "3.51.2", "3.54.1"):
            self.snapshot["sqlite_version"] = version
            self.assertEqual(preflight.assess(self.snapshot, self.manifest), [])

    def test_missing_version_cannot_pass(self):
        self.snapshot.pop("sqlite_version")
        self.assertTrue(preflight.assess(self.snapshot, self.manifest))

    def test_managed_identity_passes(self):
        self.assertEqual(self.managed_errors(), [])

    def test_managed_version_must_match(self):
        self.snapshot["sqlite_version"] = "3.54.0"
        self.assertTrue(self.managed_errors())

    def test_source_id_must_match(self):
        self.snapshot["sqlite_source_id"] = "different build"
        self.assertTrue(self.managed_errors())

    def test_library_hash_must_match(self):
        self.snapshot["native_libraries"][0]["sha256"] = "0" * 64
        self.assertTrue(self.managed_errors())

    def test_library_must_be_loaded_from_selected_prefix(self):
        self.snapshot["native_libraries"][0]["path"] = "/another/libsqlite3.so.3.54.1"
        self.assertTrue(self.managed_errors())

    def test_unavailable_or_multiple_libraries_cannot_pass_managed(self):
        for libraries in ([], self.snapshot["native_libraries"] * 2):
            self.snapshot["native_libraries"] = libraries
            self.assertTrue(self.managed_errors())

    def test_missing_package_record_is_rejected(self):
        del self.records["ncurses"]
        self.assertTrue(self.managed_errors())

    def test_wrong_build_or_archive_is_rejected(self):
        for key, value in (("build", "another_build"), ("sha256", "0" * 64)):
            with self.subTest(key=key):
                self.records = {p["name"]: dict(p) for p in self.manifest["packages"]}
                self.records["sqlite"][key] = value
                self.assertTrue(self.managed_errors())

    def test_other_platform_is_not_claimed_as_managed_linux(self):
        self.snapshot["platform"] = "darwin"
        self.assertTrue(self.managed_errors())

    def test_manifest_cannot_select_affected_runtime(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["validated_runtime"]["sqlite_version"] = "3.51.1"
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):
                preflight.load_manifest(path)

    def test_manifest_cannot_duplicate_package_identity(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["packages"].append(dict(manifest["packages"][0]))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):
                preflight.load_manifest(path)

    def test_actual_loaded_runtime_does_not_have_known_deadlock(self):
        self.assertEqual(preflight.assess(preflight.runtime_snapshot(), self.manifest), [])

    def test_cli_is_read_only_and_does_not_import_product_configuration(self):
        import os
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            marker = directory / "untouched"
            marker.write_text("preserved")
            environment = dict(os.environ, LUMINA_DATA_DIR=root,
                               LUMINA_SECRETS_PATH=str(directory / "credentials.json"))
            result = subprocess.run([sys.executable, "-I", str(SCRIPT), "--json"],
                                    env=environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["ok"])
            self.assertEqual(sorted(p.name for p in directory.iterdir()), ["untouched"])
            self.assertEqual(marker.read_text(), "preserved")


if __name__ == "__main__":
    unittest.main()
