"""Prepare and validate the files shared by the release workflow jobs."""

import hashlib
import json
import os
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
import zipfile


BINARIES = tuple(
    f"sqldatapack-{platform}-{arch}.{'exe' if platform == 'win' else 'tar.gz'}"
    for platform in ("linux", "osx", "win")
    for arch in ("arm64", "x64")
)
PACKAGE_IDS = ("SqlDataPack", "SqlDataPack.Cli")
SBOMS = ("sqldatapack-sbom.json", "sqldatapack-cli-sbom.json")
MANIFEST = "manifest.json"
CHECKSUMS = "release-binaries/SHA256SUMS"


def digest(path: Path) -> str:
    sha256 = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def package_identity(path: Path) -> tuple[str, str]:
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if "/" not in name and name.endswith(".nuspec")]
        if len(names) != 1:
            raise ValueError(f"Expected one package specification in {path.name}")
        metadata = ET.fromstring(archive.read(names[0])).find("{*}metadata")
        if metadata is None:
            raise ValueError(f"Missing package metadata in {path.name}")
        return metadata.findtext("{*}id", ""), metadata.findtext("{*}version", "")


def inventory(root: Path, version: str) -> dict[str, str]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"Expected an artifact directory at {root}")

    paths = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink in candidate: {path.relative_to(root)}")
        if path.is_file():
            paths.add(path.relative_to(root).as_posix())

    binaries = {f"release-binaries/{name}" for name in BINARIES}
    sboms = {f"sbom/{name}" for name in SBOMS}
    packages = {
        f"release-packages/{package_id}.{version}.{extension}": package_id
        for package_id in PACKAGE_IDS
        for extension in ("nupkg", "snupkg")
    }

    expected = binaries | sboms | packages.keys()
    missing = expected - paths
    extra = paths - expected - {MANIFEST, CHECKSUMS}
    if missing or extra:
        raise ValueError(
            f"Unexpected candidate files. Missing: {', '.join(sorted(missing)) or 'none'}; "
            f"extra: {', '.join(sorted(extra)) or 'none'}"
        )

    for path, package_id in packages.items():
        if package_identity(root / path) != (package_id, version):
            raise ValueError(f"Wrong package ID or version in {path}")

    for path in expected:
        if (root / path).stat().st_size == 0:
            raise ValueError(f"Empty candidate file: {path}")

    return {path: digest(root / path) for path in sorted(expected)}


def binary_checksums(files: dict[str, str]) -> str:
    return "".join(f"{files[f'release-binaries/{name}']}  {name}\n" for name in BINARIES)


def create_candidate(root: Path, version: str, commit: str, run_id: str) -> None:
    files = inventory(root, version)
    (root / CHECKSUMS).write_text(binary_checksums(files), encoding="utf-8")
    files[CHECKSUMS] = digest(root / CHECKSUMS)
    manifest = {"version": version, "commit": commit, "run_id": run_id, "files": files}
    (root / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def verify_candidate(root: Path, version: str, commit: str, run_id: str) -> dict[str, str]:
    files = inventory(root, version)
    manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid candidate manifest")
    for key, value in (("version", version), ("commit", commit), ("run_id", run_id)):
        if manifest.get(key) != value:
            raise ValueError(f"Candidate manifest {key} does not match this release")
    if (root / CHECKSUMS).read_text(encoding="utf-8") != binary_checksums(files):
        raise ValueError("Candidate binary checksums do not match the binaries")
    files[CHECKSUMS] = digest(root / CHECKSUMS)
    if manifest.get("files") != files:
        raise ValueError("Candidate file digests do not match its manifest")
    return files


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("create", "verify"):
        sys.exit("usage: release_artifacts.py {create|verify} <candidate directory>")
    operation = create_candidate if sys.argv[1] == "create" else verify_candidate
    try:
        operation(Path(sys.argv[2]), os.environ["RELEASE_VERSION"], os.environ["RELEASE_COMMIT"], os.environ["RELEASE_RUN_ID"])
    except (KeyError, OSError, ValueError, ET.ParseError, zipfile.BadZipFile) as error:
        sys.exit(f"Invalid release candidate: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
