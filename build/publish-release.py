"""Stage or publish the exact artifacts selected by the Release workflow."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from release_artifacts import digest as file_digest, package_identity, verify_candidate

NUGET = "https://api.nuget.org"
SOURCE = NUGET + "/v3/index.json"
PREFIX = "sqldatapack-release-v1 "
PACKAGE_IDS = ("SqlDataPack.Cli", "SqlDataPack")
PREPARED = Path("prepared")
BUNDLE = Path("provenance/provenance.intoto.jsonl")


def run(*args, stdin=None, check=True):
    result = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    if check and result.returncode:
        raise ValueError(f"{args[0]} failed: {result.stdout.strip()}")
    return result


def digest(stream):
    sha = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        sha.update(chunk)
    return sha.hexdigest()


def annotation(owner, attempt):
    return PREFIX + json.dumps({**owner, "tag_attempt": attempt}, sort_keys=True, separators=(",", ":"))


def tag_attempt(message, owner):
    if message.startswith(PREFIX):
        fields = json.loads(message[len(PREFIX):])
        attempt = fields.get("tag_attempt") if isinstance(fields, dict) else None
        if type(attempt) is int and attempt > 0 and message == annotation(owner, attempt):
            return attempt
    raise ValueError("Tag ownership does not match this run and its original artifact IDs and digests.")


def marker(message):
    return f"<!-- {message} -->"


def version_key(tag):
    """Order canonical release tags as NuGet.Versioning orders their ASCII labels."""
    match = re.fullmatch(r"v(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})"
                         r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?", tag)
    if not match:
        return None
    core = tuple(int(n) for n in match.groups()[:3])
    if max(core) > 2147483647:
        return None
    labels = []
    if match[4]:
        for label in match[4].split("."):
            if len(label) > 1 and label.isdigit() and label[0] == "0":
                return None
            # NuGet compares a label numerically when Int32.TryParse succeeds.
            if re.fullmatch(r"-?[0-9]+", label) and len(label.lstrip("-").lstrip("0")) <= 10:
                number = int(label)
                if -2147483648 <= number <= 2147483647:
                    labels.append((0, number))
                    continue
            labels.append((1, label.lower()))
    return core, not labels, labels


def select_release(releases, tag):
    matches = [release for release in releases if release["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(f"Multiple GitHub releases refer to {tag}. Inspect them before continuing.")
    current = matches[0] if matches else None
    if current and not current["draft"]:
        return current  # A previously completed release may be verified after later releases.
    candidate = version_key(tag)
    if candidate is None:
        raise ValueError("Invalid release version.")
    for release in releases:
        other = release["tag_name"]
        if release["draft"]:
            if other != tag and "<!-- " + PREFIX in (release["body"] or ""):
                raise ValueError(f"Release {other} has a pending draft. Resume its original run.")
        else:
            completed = version_key(other)
            if completed is not None and candidate <= completed:
                raise ValueError(f"{tag} must sort above the completed release {other}.")
    return current


def inspect_assets(existing, expected):
    seen = set()
    uploaded = set()
    placeholders = []
    for asset in existing:
        name = asset["name"]
        if name in seen or name not in expected:
            raise ValueError(f"Unexpected or duplicate GitHub release asset: {name}")
        seen.add(name)
        if asset["state"] == "uploaded" and asset.get("digest") == "sha256:" + expected[name]:
            uploaded.add(name)
        elif (asset["state"] == "starter" and asset.get("size") == 0
              and asset.get("digest") in (None, "sha256:" + hashlib.sha256(b"").hexdigest())
              and (asset.get("uploader") or {}).get("login") == "github-actions[bot]"
              and type(asset.get("id")) is int and asset["id"] > 0):
            placeholders.append(asset["id"])
        else:
            raise ValueError(f"Mismatched GitHub release asset: {name}")
    return sorted(expected.keys() - uploaded), placeholders

def archive_entries(path, package_id, version, *, signed):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(set(names)) != len(names):
            raise ValueError(f"Duplicate archive entry in {path.name}")
        if (".signature.p7s" in names) != signed:
            raise ValueError(f"Unexpected signature state in {path.name}")
        if package_identity(path) != (package_id, version):
            raise ValueError(f"Unexpected embedded package identity in {path.name}")

        hashes = {}
        for name in names:
            if name != ".signature.p7s":
                with archive.open(name) as entry:
                    hashes[name] = digest(entry)
        return hashes


def compare_entries(candidate, registry, package_id, version):
    if (archive_entries(candidate, package_id, version, signed=False)
            != archive_entries(registry, package_id, version, signed=True)):
        raise ValueError(f"Registry contents differ from the prepared {package_id} {version}.")


def verify_registry_package(candidate, package_id, version):
    # nuget.org adds a repository signature to the unsigned upload. Validate it
    # against the feed's published certificates before comparing ZIP entries.
    with urllib.request.urlopen(SOURCE, timeout=30) as response:
        resources = json.load(response)["resources"]
    signing_url, = [r["@id"] for r in resources if r["@type"] == "RepositorySignatures/5.0.0"]
    if not signing_url.startswith(NUGET + "/"):
        raise ValueError("Unexpected NuGet repository signature endpoint.")
    with urllib.request.urlopen(signing_url, timeout=30) as response:
        signing = json.load(response)
    certificates = [c["fingerprints"]["2.16.840.1.101.3.4.2.1"] for c in signing["signingCertificates"]]
    if (signing["allRepositorySigned"] is not True or not certificates
            or not all(re.fullmatch("[0-9a-f]{64}", c) for c in certificates)):
        raise ValueError("Cannot establish the NuGet.org repository signer.")
    flags = [arg for cert in certificates for arg in ("--certificate-fingerprint", cert)]
    name = package_id.lower()
    normalized = version.lower()
    url = f"{NUGET}/v3-flatcontainer/{name}/{normalized}/{name}.{normalized}.nupkg"
    with tempfile.TemporaryDirectory() as tmp:
        package = Path(tmp) / candidate.name
        with urllib.request.urlopen(url, timeout=60) as response, package.open("wb") as dest:
            shutil.copyfileobj(response, dest)
        run("dotnet", "nuget", "verify", package, "--all", *flags)
        compare_entries(candidate, package, package_id, version)


def nuget_push(package):
    args = ["dotnet", "nuget", "push", package, "--source", SOURCE,
            "--api-key", os.environ["NUGET_API_KEY"], "--force-english-output"]
    if package.suffix == ".nupkg":
        args.append("--no-symbols")
    return run(*args, check=False)


def push_package(package, package_id, version, recovery):
    result = nuget_push(package)
    if not result.returncode:
        return
    if not re.search(r"Response status code does not indicate success:\s*409\b", result.stdout):
        raise ValueError(f"NuGet push failed for {package.name}: {result.stdout.strip()}")
    if package.suffix == ".snupkg":
        raise ValueError(f"Conflicting {package.name} without a successful push receipt. Inspect the symbol upload.")
    if not recovery:
        raise ValueError(f"Duplicate {package.name} on a fresh publish attempt. Inspect the registry.")
    try:
        verify_registry_package(package, package_id, version)
    except (OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise ValueError(f"Could not confirm the existing {package_id} {version}: {exc}") from exc


class Publisher:
    def __init__(self, env):
        self.version = env["RELEASE_VERSION"]
        self.tag = "v" + self.version
        self.commit = env["RELEASE_COMMIT"]
        self.repo = env["GITHUB_REPOSITORY"]
        self.previous = env["RELEASE_PREVIOUS_TAG"]
        if (version_key(self.tag) is None or not re.fullmatch("[a-f0-9]{40}", self.commit)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo)
                or (self.previous and version_key(self.previous) is None)):
            raise ValueError("Invalid release inputs.")
        self.remote = f"https://github.com/{self.repo}.git"
        self.prerelease = "-" in self.version
        if env["RELEASE_PRERELEASE"] != str(self.prerelease).lower():
            raise ValueError("Release prerelease flag disagrees with the version.")
        for key in ("RUN_ID", "RUN_ATTEMPT", "PREPARED_ID", "PROVENANCE_ID"):
            if not re.fullmatch("[1-9][0-9]*", env["RELEASE_" + key]):
                raise ValueError(f"Invalid release {key}.")
        self.attempt = int(env["RELEASE_RUN_ATTEMPT"])
        files = verify_candidate(PREPARED, self.version, self.commit, env["RELEASE_RUN_ID"])
        if BUNDLE.is_symlink() or BUNDLE.parent.is_symlink() or not BUNDLE.is_file() or not BUNDLE.stat().st_size:
            raise ValueError("Missing or invalid provenance bundle.")
        self.owner = dict(version=self.version, commit=self.commit, run_id=env["RELEASE_RUN_ID"],
                          prepared_id=env["RELEASE_PREPARED_ID"], provenance_id=env["RELEASE_PROVENANCE_ID"],
                          manifest_sha256=file_digest(PREPARED / "manifest.json"), provenance_sha256=file_digest(BUNDLE))
        self.files = {PREPARED / name: sha for name, sha in files.items()}
        self.files[BUNDLE] = self.owner["provenance_sha256"]
        self.assets = {path.name: sha for path, sha in self.files.items() if path.suffix != ".snupkg"}

    def api(self, path, *args, pages=False, data=None):
        command = ["gh", "api", f"repos/{self.repo}/{path}", *args]
        if pages:
            command += ["--paginate", "--slurp"]
        if data is not None:
            command += ["--input", "-"]
        result = json.loads(run(*command, stdin=json.dumps(data) if data is not None else None).stdout)
        return [item for page in result for item in page] if pages else result

    def git(self, *args):
        return run("git", *args).stdout.rstrip("\n")

    def ancestry(self):
        if self.git("rev-parse", "HEAD") != self.commit:
            raise ValueError("Checkout differs from the dispatch commit.")
        self.git("fetch", "--no-tags", self.remote, "refs/heads/main")
        if run("git", "merge-base", "--is-ancestor", self.commit, "FETCH_HEAD", check=False).returncode:
            raise ValueError("Cannot confirm the dispatch commit is still an ancestor of upstream main.")

    def remote_tag(self):
        ref = "refs/tags/" + self.tag
        match = self.git("ls-remote", "--refs", self.remote, ref)
        if not match:
            return None
        oid, found_ref = match.split()
        self.git("fetch", "--no-tags", self.remote, ref)
        if (found_ref != ref or self.git("rev-parse", "FETCH_HEAD") != oid
                or self.git("cat-file", "-t", oid) != "tag"):
            raise ValueError(f"{self.tag} is missing, lightweight, or changed during validation.")
        header, message = self.git("cat-file", "tag", oid).split("\n\n", 1)
        if header.splitlines()[:3] != ["object " + self.commit, "type commit", "tag " + self.tag]:
            raise ValueError(f"{self.tag} does not identify the selected commit.")
        attempt = tag_attempt(message, self.owner)
        if attempt > self.attempt:
            raise ValueError("Tag belongs to a newer attempt.")
        return attempt

    def create_tag(self):
        self.git("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "tag", "-a", self.tag, self.commit, "-m", annotation(self.owner, self.attempt))
        # gh reads GH_TOKEN. The credential helper applies to this Git process
        # and this GitHub URL only. Do not persist credentials in the checkout.
        ref = "refs/tags/" + self.tag
        self.git("-c", "credential.helper=", "-c", f"credential.{self.remote}.helper=!gh auth git-credential",
                 "push", "--no-follow-tags", self.remote, f"{ref}:{ref}")
        if self.remote_tag() != self.attempt:
            raise ValueError("Tag creation could not be confirmed.")

    def release(self):
        return select_release(self.api("releases?per_page=100", pages=True), self.tag)

    def wait_for_created_draft(self):
        # GitHub can acknowledge creation before the draft appears in its release list.
        for delay in (0, 1, 2, 4, 8, 15):
            if delay:
                time.sleep(delay)
            release = self.release()
            if release is not None:
                return release
        raise ValueError(
            f"GitHub did not list the new draft for {self.tag} within 30 seconds. "
            "Use Re-run failed jobs on this run to continue staging it."
        )

    def validate_release(self, release, tag_attempt_number):
        expected = marker(annotation(self.owner, tag_attempt_number))
        body = (release or {}).get("body") or ""
        if (not release or release["tag_name"] != self.tag or release["prerelease"] != self.prerelease
                or body.count("<!-- " + PREFIX) != 1 or expected not in body.splitlines()):
            raise ValueError(f"Release {self.tag} does not match this run, tag, commit and artifacts.")

    def asset_inventory(self, release):
        assets = self.api(f"releases/{release['id']}/assets?per_page=100", pages=True)
        return inspect_assets(assets, self.assets)

    def verified_release(self, tag_attempt_number):
        release = self.release()
        self.validate_release(release, tag_attempt_number)
        missing, _ = self.asset_inventory(release)
        if missing:
            raise ValueError(f"Release assets are missing: {', '.join(missing)}")
        return release

    def remove_upload_placeholders(self, release, placeholders, tag_attempt_number):
        # GitHub may leave an empty starter asset after a 502. The old asset ID
        # lets us avoid deleting a replacement that reused the expected filename.
        if tag_attempt_number >= self.attempt or self.remote_tag() != tag_attempt_number:
            raise ValueError("Only the original run may retry an interrupted release upload.")
        for asset_id in placeholders:
            current = self.release()
            self.validate_release(current, tag_attempt_number)
            if not current["draft"] or current["id"] != release["id"]:
                raise ValueError("GitHub draft changed before retrying the interrupted upload.")
            _, stalled = self.asset_inventory(current)
            if asset_id in stalled:
                run("gh", "api", f"repos/{self.repo}/releases/assets/{asset_id}", "-X", "DELETE")
        missing, stalled = self.asset_inventory(release)
        if stalled:
            raise ValueError("Release still contains an interrupted upload after cleanup.")
        return missing

    def notes(self):
        fields = {"tag_name": self.tag, "target_commitish": self.commit}
        if self.previous:
            fields["previous_tag_name"] = self.previous
        response = self.api("releases/generate-notes", data=fields)
        body = response.get("body")
        if not isinstance(body, str) or not body.strip() or "<!-- sqldatapack-" in body:
            raise ValueError("GitHub returned empty or invalid release notes.")
        return body.rstrip()

    def stage(self):
        self.ancestry()
        tag_attempt_number = self.remote_tag()
        release = self.release()
        if tag_attempt_number is None:
            if release:
                raise ValueError(f"GitHub release {self.tag} already exists without its owned tag.")
        elif tag_attempt_number == self.attempt:
            raise ValueError(f"Release tag {self.tag} is occupied on a fresh attempt.")
        if not release:
            notes = self.notes()
            if tag_attempt_number is None:
                self.ancestry()
                self.create_tag()
                tag_attempt_number = self.attempt
            body = notes + "\n\n" + marker(annotation(self.owner, tag_attempt_number)) + "\n"
            run("gh", "release", "create", self.tag, "--repo", self.repo, "--verify-tag", "--draft",
                "--target", self.commit, "--title", self.tag, "--notes-file", "-",
                "--prerelease=" + str(self.prerelease).lower(), stdin=body)
            release = self.wait_for_created_draft()
        self.validate_release(release, tag_attempt_number)
        missing, placeholders = self.asset_inventory(release)
        if missing and not release["draft"]:
            raise ValueError("Published release is missing expected assets.")
        if placeholders:
            missing = self.remove_upload_placeholders(release, placeholders, tag_attempt_number)
        if missing:
            paths = {p.name: p for p in self.files}
            run("gh", "release", "upload", self.tag, *(paths[n] for n in missing), "--repo", self.repo)
        if self.remote_tag() != tag_attempt_number:
            raise ValueError("Tag changed while staging.")
        return not self.verified_release(tag_attempt_number)["draft"]

    def mark_latest(self):
        if self.prerelease:
            return False
        owner, name = self.repo.split("/")
        query = "query($owner:String!, $name:String!) { repository(owner:$owner,name:$name){latestRelease{tagName}} }"
        data = json.loads(run("gh", "api", "graphql", "-f", "query=" + query,
                              "-f", "owner=" + owner, "-f", "name=" + name).stdout)
        latest = data["data"]["repository"]["latestRelease"]
        if latest is None:
            return True
        match = re.fullmatch(r"v([0-9]+\.[0-9]+\.[0-9]+)", latest["tagName"])
        if not match:
            raise ValueError("Current latest release has an unexpected tag. Inspect it before publishing.")
        return tuple(map(int, self.version.split("."))) > tuple(map(int, match[1].split(".")))

    def publish(self):
        if not os.environ.get("NUGET_API_KEY"):
            raise ValueError("NuGet trusted publishing did not return a key.")
        self.ancestry()
        tag_attempt_number = self.remote_tag()
        if tag_attempt_number is None:
            raise ValueError("The staged release tag is missing.")
        release = self.verified_release(tag_attempt_number)
        if not release["draft"]:
            raise ValueError("Expected the staged release to still be a draft.")
        latest = self.mark_latest()
        for extension in ("nupkg", "snupkg"):
            for package_id in PACKAGE_IDS:
                package = PREPARED / "release-packages" / f"{package_id}.{self.version}.{extension}"
                self.ancestry()
                if self.remote_tag() != tag_attempt_number:
                    raise ValueError("Release tag changed before NuGet push.")
                current = self.verified_release(tag_attempt_number)
                if not current["draft"] or current["id"] != release["id"]:
                    raise ValueError("GitHub draft changed before NuGet push.")
                receipt = marker(f"sqldatapack-symbol {package.name} {self.files[package]}")
                if extension == "snupkg" and receipt in current["body"].splitlines():
                    continue
                push_package(package, package_id, self.version, recovery=tag_attempt_number < self.attempt)
                if extension == "snupkg":
                    body = current["body"].rstrip() + "\n\n" + receipt
                    updated = self.api(f"releases/{current['id']}", "-X", "PATCH", data={"tag_name": self.tag, "body": body})
                    if updated["body"] != body:
                        raise ValueError(f"Could not save successful push receipt for {package.name}.")

        self.ancestry()
        if self.remote_tag() != tag_attempt_number:
            raise ValueError("Release tag changed before publishing GitHub release.")
        current = self.verified_release(tag_attempt_number)
        if not current["draft"] or current["id"] != release["id"]:
            raise ValueError("GitHub draft changed before final publication.")
        result = run("gh", "release", "edit", self.tag, "--repo", self.repo, "--tag", self.tag, "--verify-tag", "--draft=false",
                     "--latest=" + str(latest).lower(), check=False)
        if (self.remote_tag() != tag_attempt_number or self.verified_release(tag_attempt_number)["draft"]):
            raise ValueError(f"Could not confirm publication of {self.tag}. {result.stdout.strip()}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["stage", "publish"])
    phase = parser.parse_args().phase
    publisher = Publisher(os.environ)
    if phase == "stage":
        published = publisher.stage()
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("published=" + str(published).lower(), file=output)
    else:
        publisher.publish()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as error:
        message = str(error)
        for secret in ("GH_TOKEN", "NUGET_API_KEY"):
            if os.environ.get(secret):
                message = message.replace(os.environ[secret], "[redacted]")
        print(message, file=sys.stderr)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                print("### Release stopped\n", message, file=summary)
        sys.exit(1)
