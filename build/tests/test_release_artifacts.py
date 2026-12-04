import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release_artifacts import create_candidate, verify_candidate


class ReleaseArtifactsTests(unittest.TestCase):
    version = "1.2.3-preview.1"
    commit = "a" * 40
    run_id = "218"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for directory in ("release-packages", "release-binaries", "sbom"):
            (self.root / directory).mkdir()
        for package_id in ("SqlDataPack", "SqlDataPack.Cli"):
            self.write_package(package_id, self.version, "nupkg")
            self.write_package(package_id, self.version, "snupkg")
        for platform in ("win", "linux", "osx"):
            for arch in ("x64", "arm64"):
                suffix = "exe" if platform == "win" else "tar.gz"
                (self.root / "release-binaries" / f"sqldatapack-{platform}-{arch}.{suffix}").write_bytes(b"binary")
        for name in ("sqldatapack-sbom.json", "sqldatapack-cli-sbom.json"):
            (self.root / "sbom" / name).write_text("{}", encoding="utf-8")

    def write_package(self, package_id, embedded_version, suffix):
        path = self.root / "release-packages" / f"{package_id}.{self.version}.{suffix}"
        with zipfile.ZipFile(path, "w") as package:
            package.writestr(
                f"{package_id}.nuspec",
                '<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
                f"<metadata><id>{package_id}</id><version>{embedded_version}</version></metadata></package>",
            )

    def create(self):
        create_candidate(self.root, self.version, self.commit, self.run_id)

    def verify(self, commit=None):
        return verify_candidate(self.root, self.version, commit or self.commit, self.run_id)

    def test_inventory_records_binary_contents_and_source(self):
        self.create()
        contents = self.verify()
        path = "release-binaries/sqldatapack-win-x64.exe"
        self.assertEqual(contents[path], hashlib.sha256(b"binary").hexdigest())
        self.assertIn(f"{contents[path]}  sqldatapack-win-x64.exe", (self.root / "release-binaries/SHA256SUMS").read_text())
        self.assertEqual(json.loads((self.root / "manifest.json").read_text())["commit"], self.commit)

    def test_verify_rejects_modified_asset(self):
        self.create()
        (self.root / "sbom/sqldatapack-sbom.json").write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, "digest"):
            self.verify()

    def test_verify_rejects_different_snapshot(self):
        self.create()
        with self.assertRaisesRegex(ValueError, "commit"):
            self.verify("b" * 40)

    def test_create_rejects_missing_binary(self):
        (self.root / "release-binaries/sqldatapack-osx-x64.tar.gz").unlink()
        with self.assertRaisesRegex(ValueError, "sqldatapack-osx-x64.tar.gz"):
            self.create()

    def test_create_rejects_missing_cli_symbols(self):
        (self.root / f"release-packages/SqlDataPack.Cli.{self.version}.snupkg").unlink()
        with self.assertRaisesRegex(ValueError, r"SqlDataPack\.Cli.*\.snupkg"):
            self.create()

    def test_create_rejects_unexpected_file(self):
        (self.root / "release-packages/other.nupkg").touch()
        with self.assertRaisesRegex(ValueError, "other.nupkg"):
            self.create()

    def test_create_detects_wrong_embedded_version(self):
        self.write_package("SqlDataPack.Cli", "1.2.2", "nupkg")
        with self.assertRaisesRegex(ValueError, "package ID or version"):
            self.create()


if __name__ == "__main__":
    unittest.main()
