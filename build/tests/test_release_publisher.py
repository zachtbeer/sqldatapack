import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
spec = importlib.util.spec_from_file_location("release_publisher", BUILD / "publish-release.py")
publisher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = publisher
spec.loader.exec_module(publisher)


class PackageComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.candidate = self.package("candidate.nupkg", b"candidate")

    def package(self, name, contents, *, signed=False, version="1.2.3"):
        path = self.base / name
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("SqlDataPack.nuspec",
                             f'<package xmlns="urn:test"><metadata><id>SqlDataPack</id>'
                             f'<version>{version}</version></metadata></package>')
            archive.writestr("lib/payload.dll", contents)
            if signed:
                archive.writestr(".signature.p7s", "checked separately by NuGet")
        return path

    def test_registry_archive_may_add_only_the_signature(self):
        signed = self.package("registry.nupkg", b"candidate", signed=True)
        publisher.compare_entries(self.candidate, signed, "SqlDataPack", "1.2.3")

    def test_different_registry_contents_leave_release_in_draft(self):
        signed = self.package("registry.nupkg", b"another build", signed=True)
        with self.assertRaisesRegex(ValueError, "contents"):
            publisher.compare_entries(self.candidate, signed, "SqlDataPack", "1.2.3")

    def test_checks_embedded_identity_even_when_both_archives_match(self):
        signed = self.package("registry.nupkg", b"candidate", signed=True)
        with self.assertRaisesRegex(ValueError, "identity"):
            publisher.compare_entries(self.candidate, signed, "SqlDataPack.Cli", "1.2.3")

    def test_absent_signature_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "signature"):
            publisher.compare_entries(self.candidate, self.candidate, "SqlDataPack", "1.2.3")

    def test_duplicate_requires_official_signer_and_successful_verification(self):
        registry = self.package("signed.nupkg", b"candidate", signed=True).read_bytes()
        cert = "5a" * 32
        source = "https://api.nuget.org/v3/index.json"
        signing = "https://api.nuget.org/v3-index/repository-signatures/5.0.0/index.json"
        responses = {
            source: json.dumps({"resources": [{"@type": "RepositorySignatures/5.0.0", "@id": signing}]}).encode(),
            signing: json.dumps({"allRepositorySigned": True, "signingCertificates": [
                {"fingerprints": {"2.16.840.1.101.3.4.2.1": cert}}]}).encode(),
            "https://api.nuget.org/v3-flatcontainer/sqldatapack/1.2.3/sqldatapack.1.2.3.nupkg": registry
        }
        def fake_response(url, timeout):
            return io.BytesIO(responses[url])

        with patch.object(publisher.urllib.request, "urlopen", side_effect=fake_response), \
                patch.object(publisher, "run") as verify:
            publisher.verify_registry_package(self.candidate, "SqlDataPack", "1.2.3")
            args = verify.call_args.args
            self.assertEqual(("dotnet", "nuget", "verify"), args[:3])
            self.assertEqual(("--all", "--certificate-fingerprint", cert), args[4:])
            verify.side_effect = ValueError("untrusted signature")
            with self.assertRaisesRegex(ValueError, "untrusted signature"):
                publisher.verify_registry_package(self.candidate, "SqlDataPack", "1.2.3")


class ReleaseStateTests(unittest.TestCase):
    def setUp(self):
        self.owner = {"version": "1.2.3", "commit": "a" * 40, "run_id": "80",
                      "prepared_id": "90", "provenance_id": "91",
                      "manifest_sha256": "b" * 64, "provenance_sha256": "c" * 64}
        self.tag = "v1.2.3"

    def test_exact_tag_accepts_same_artifacts_only(self):
        message = publisher.annotation(self.owner, 2)
        self.assertEqual(2, publisher.tag_attempt(message, self.owner))
        for key in self.owner:
            with self.subTest(key=key), self.assertRaises(ValueError):
                publisher.tag_attempt(message, {**self.owner, key: "different"})

    def test_prerelease_integer_overflow_uses_nuget_ordinal_label_order(self):
        # NuGet.Versioning 7.6.0 treats a label outside Int32 as text.
        for smaller, larger in [("2147483647", "2147483648"), ("10000000000", "9999999999"),
                                ("3", "2147483648"), ("-2147483648", "-2147483649")]:
            with self.subTest(smaller=smaller, larger=larger):
                self.assertLess(publisher.version_key("v1.2.3-" + smaller),
                                publisher.version_key("v1.2.3-" + larger))

    def test_unrelated_automation_draft_blocks_a_new_version(self):
        releases = [{"tag_name": "v1.2.2", "draft": True,
                     "body": publisher.marker(publisher.annotation(self.owner, 1))}]
        with self.assertRaisesRegex(ValueError, "pending"):
            publisher.select_release(releases, self.tag)

    def test_published_retry_can_verify_its_release_when_a_new_draft_exists(self):
        finished = {"tag_name": self.tag, "draft": False, "body": "published"}
        pending = {"tag_name": "v1.2.4", "draft": True,
                   "body": publisher.marker(publisher.annotation(self.owner, 1))}
        self.assertEqual(finished, publisher.select_release([pending, finished], self.tag))

    def test_partial_uploads_can_resume_but_mismatches_block(self):
        expected = {"a": "ab", "b": "cd"}
        existing = [{"name": "a", "digest": "sha256:ab", "state": "uploaded"}]
        self.assertEqual((["b"], []), publisher.inspect_assets(existing, expected))
        for name, digest in (("a", "sha256:00"), ("extra", "sha256:ab"), ("a", None)):
            with self.subTest(name=name, digest=digest), self.assertRaises(ValueError):
                publisher.inspect_assets([{"name": name, "digest": digest, "state": "uploaded"}],
                                         expected)

    def test_duplicate_push_requires_retry_and_registry_verification(self):
        package = Path("SqlDataPack.1.2.3.nupkg")
        conflict = subprocess.CompletedProcess([], 1, "error: Response status code does not indicate success: 409 (A package with this ID and version already exists).")
        with patch.object(publisher, "nuget_push", return_value=conflict), \
                patch.object(publisher, "verify_registry_package") as verify:
            with self.assertRaisesRegex(ValueError, "fresh"):
                publisher.push_package(package, "SqlDataPack", "1.2.3", recovery=False)
            verify.assert_not_called()
            publisher.push_package(package, "SqlDataPack", "1.2.3", recovery=True)
            verify.assert_called_once_with(package, "SqlDataPack", "1.2.3")
            verify.side_effect = ValueError("contents differ")
            with self.assertRaisesRegex(ValueError, "contents"):
                publisher.push_package(package, "SqlDataPack", "1.2.3", recovery=True)


class RemoteTagTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        self.remote = str(root / "remote.git")
        subprocess.run(["git", "init", "--bare", "-q", self.remote], check=True)
        subprocess.run(["git", "init", "-b", "main", "-q", repo], check=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(repo)
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.test")
        self.git("commit", "--allow-empty", "-qm", "candidate")
        self.commit = self.git("rev-parse", "HEAD")
        self.git("push", "-q", self.remote, "main")
        self.pub = publisher.Publisher.__new__(publisher.Publisher)
        self.pub.remote = self.remote
        self.pub.commit = self.commit
        self.pub.tag = "v1.2.3"
        self.pub.attempt = 1
        self.pub.owner = {"commit": self.commit, "run_id": "111", "prepared_id": "222"}

    @staticmethod
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    def test_main_can_advance_before_an_annotated_tag_push(self):
        self.git("tag", "-a", "unrelated", "-m", "do not push")
        self.git("config", "push.followTags", "true")
        self.git("commit", "--allow-empty", "-qm", "new main")
        self.git("-c", "push.followTags=false", "push", "-q", self.remote, "main")
        self.git("checkout", "-q", self.commit)
        self.pub.ancestry()
        self.pub.create_tag()
        self.assertEqual(1, self.pub.remote_tag())
        self.assertEqual("", self.git("ls-remote", self.remote, "refs/tags/unrelated"))
        self.pub.attempt = 2
        self.assertEqual(1, self.pub.remote_tag())
        self.pub.owner["prepared_id"] = "333"
        with self.assertRaisesRegex(ValueError, "ownership"):
            self.pub.remote_tag()

    def test_lightweight_tag_and_unrelated_annotated_tag_are_rejected(self):
        self.git("tag", self.pub.tag)
        self.git("push", "-q", self.remote, self.pub.tag)
        with self.assertRaisesRegex(ValueError, "lightweight"):
            self.pub.remote_tag()
        self.git("tag", "-f", "-a", self.pub.tag, "-m", "manual tag")
        self.git("push", "-q", "--force", self.remote, self.pub.tag)
        with self.assertRaisesRegex(ValueError, "ownership"):
            self.pub.remote_tag()

    def test_server_rejection_keeps_remote_tag_absent(self):
        hook = Path(self.remote) / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "declined"):
            self.pub.create_tag()
        self.assertIsNone(self.pub.remote_tag())


class PublishFlowTests(unittest.TestCase):
    def setUp(self):
        self.pub = publisher.Publisher.__new__(publisher.Publisher)
        self.pub.repo = "owner/repo"
        self.pub.version = "1.2.3"
        self.pub.tag = "v1.2.3"
        self.pub.commit = "a" * 40
        self.pub.previous = ""
        self.pub.prerelease = False
        self.pub.attempt = 1
        self.pub.owner = {"commit": self.pub.commit, "run_id": "1"}
        self.pub.files = {}
        for package_id in ("SqlDataPack", "SqlDataPack.Cli"):
            for ext in ("nupkg", "snupkg"):
                path = Path(f"prepared/release-packages/{package_id}.1.2.3.{ext}")
                self.pub.files[path] = "a" * 64
        self.pub.assets = {p.name: sha for p, sha in self.pub.files.items() if p.suffix == ".nupkg"}
        self.draft = dict(id=123, tag_name=self.pub.tag, draft=True, prerelease=False,
                          target_commitish="main",
                          body=publisher.marker(publisher.annotation(self.pub.owner, 1)))
        self.history = []
        self.deleted = []
        self.assets = []
        self.pushes = []
        self.received = []
        self.cut_upload = False
        self.cut_library = False
        self.cut_symbol = False
        self.latest = "v1.2.2"
        for target, name, opts in [
            (publisher, "run", {"side_effect": self.command}),
            (self.pub, "ancestry", {}),
            (self.pub, "remote_tag", {"return_value": 1}),
            (self.pub, "api", {"side_effect": self.api}),
            (publisher, "nuget_push", {"side_effect": self.push}),
        ]:
            mocking = patch.object(target, name, **opts)
            mocking.start()
            self.addCleanup(mocking.stop)
        key = patch.dict(os.environ, NUGET_API_KEY="fixture")
        key.start()
        self.addCleanup(key.stop)

    def api(self, path, *args, pages=False, data=None):
        if path == "releases?per_page=100":
            return list(self.history) + ([dict(self.draft)] if self.draft else [])
        if path == "releases/123/assets?per_page=100":
            return list(self.assets)
        if path == "releases/123" and args == ("-X", "PATCH"):
            self.assertEqual(self.pub.tag, data["tag_name"])
            self.draft.update(data)
            return self.draft
        self.fail(f"unexpected GitHub endpoint {path}")

    def command(self, *args, **kwargs):
        if args == ("gh", "api", "repos/owner/repo/releases/assets/700", "-X", "DELETE"):
            self.deleted.append(700)
            self.assets = [asset for asset in self.assets if asset.get("id") != 700]
        elif args[:3] == ("gh", "release", "upload"):
            for p in args[4:args.index("--repo")]:
                self.assets.append({"name": p.name, "digest": "sha256:" + self.pub.assets[p.name],
                                    "state": "uploaded"})
                if self.cut_upload:
                    self.cut_upload = False
                    raise ValueError("interrupted attachment")
        elif args[:3] == ("gh", "release", "edit"):
            self.assertIn("--tag", args)
            self.assertIn("--verify-tag", args)
            self.assertIn("--latest=true", args)
            self.draft["draft"] = False
            self.latest = self.pub.tag
            return subprocess.CompletedProcess(args, 1, "response lost after publication")
        elif args[:3] == ("gh", "api", "graphql"):
            return subprocess.CompletedProcess(args, 0, json.dumps({"data": {"repository": {
                "latestRelease": {"tagName": self.latest}}}}))
        else:
            self.fail(f"unexpected command {args}")
        return subprocess.CompletedProcess(args, 0, "")

    def push(self, package):
        self.pushes.append(package.name)
        if self.cut_library and package.name == "SqlDataPack.1.2.3.nupkg":
            self.cut_library = False
            return subprocess.CompletedProcess([], 1, "unavailable")
        if self.cut_symbol and package.name == "SqlDataPack.1.2.3.snupkg":
            self.cut_symbol = False
            return subprocess.CompletedProcess([], 1, "unavailable")
        if package.name in self.received:
            return subprocess.CompletedProcess([], 1, "error: Response status code does not indicate success: 409 (Conflict).")
        self.received.append(package.name)
        return subprocess.CompletedProcess([], 0, "")

    def test_stage_waits_for_new_draft_to_appear_in_release_list(self):
        self.pub.attempt = 2
        draft = self.draft
        queries = iter((None, None, draft, draft))

        def command(*args, **kwargs):
            if args[:3] == ("gh", "release", "create"):
                self.assertIn("--verify-tag", args)
                return subprocess.CompletedProcess(args, 0, "")
            return self.command(*args, **kwargs)

        with patch.object(self.pub, "release", side_effect=lambda: next(queries)), \
                patch.object(self.pub, "notes", return_value="release notes"), \
                patch.object(publisher, "run", side_effect=command) as run, \
                patch.object(publisher.time, "sleep") as wait:
            self.assertFalse(self.pub.stage())

        creates = [call for call in run.call_args_list if call.args[:3] == ("gh", "release", "create")]
        self.assertEqual(1, len(creates))
        self.assertEqual(1, wait.call_count)
        self.assertEqual(set(self.pub.assets), {asset["name"] for asset in self.assets})
        self.assertEqual([], self.pushes)

    def test_invisible_draft_reports_timeout_without_creating_another(self):
        with patch.object(self.pub, "release", return_value=None), patch.object(publisher.time, "sleep") as wait:
            with self.assertRaisesRegex(ValueError, "GitHub did not list the new draft.*Re-run failed jobs"):
                self.pub.wait_for_created_draft()

        self.assertEqual(30, sum(call.args[0] for call in wait.call_args_list))
        publisher.run.assert_not_called()

    def test_older_reserved_tag_cannot_resume_after_newer_release(self):
        self.pub.attempt = 2
        self.draft = None
        self.history.append({"tag_name": "v1.2.4-preview.1", "draft": False})
        with self.assertRaisesRegex(ValueError, "v1.2.4-preview.1"):
            self.pub.stage()
        self.assertEqual([], self.pushes)

    def test_newer_completed_release_after_staging_blocks_first_nuget_push(self):
        self.pub.attempt = 2
        self.pub.stage()
        self.history.append({"tag_name": "v1.3.0", "draft": False})
        with self.assertRaisesRegex(ValueError, "v1.3.0"):
            self.pub.publish()
        self.assertEqual([], self.pushes)

    def test_latest_lookup_failure_precedes_nuget_pushes(self):
        self.pub.attempt = 2
        self.pub.stage()
        with patch.object(self.pub, "mark_latest", side_effect=ValueError("cannot read latest")):
            with self.assertRaisesRegex(ValueError, "cannot read latest"):
                self.pub.publish()
        self.assertEqual([], self.pushes)

    def test_completed_tag_order_matches_nuget_and_ignores_noncanonical_tags(self):
        def completed(tag):
            return [{"tag_name": tag, "draft": False}]
        candidate = "v1.2.3-Preview.9"
        for tag in ("v1.2.3-preview.9", "v1.2.3-PREVIEW.10", "v1.2.3", "v1.2.4-0"):
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "completed"):
                publisher.select_release(completed(tag), candidate)
        for tag in ("v1.2.3-preview.2", "v1.2.3-preview.09", "v1.2.3+ignored", "v01.2.4"):
            with self.subTest(tag=tag):
                self.assertIsNone(publisher.select_release(completed(tag), candidate))
        self.draft["draft"] = False
        self.assertEqual(self.draft, publisher.select_release([self.draft, *completed("v2.0.0")], self.pub.tag))

    def test_latest_applies_to_newer_stable_versions_only(self):
        self.latest = "v1.10.0"
        self.assertFalse(self.pub.mark_latest())
        self.latest = "v1.2.2"
        self.assertTrue(self.pub.mark_latest())
        self.pub.prerelease = True
        self.assertFalse(self.pub.mark_latest())

    def test_retry_replaces_only_an_empty_expected_upload_placeholder(self):
        self.pub.attempt = 2
        known, failed = self.pub.assets.keys()
        uploaded = {"name": known, "state": "uploaded", "digest": "sha256:" + self.pub.assets[known], "id": 600}
        self.assets = [uploaded, {"name": failed, "state": "starter", "size": 0, "id": 700,
                                  "uploader": {"login": "github-actions[bot]"}, "digest": None}]
        self.assertFalse(self.pub.stage())
        self.assertEqual([700], self.deleted)
        self.assertEqual(uploaded, self.assets[0])
        self.assertEqual([(failed, "uploaded")], [(a["name"], a["state"]) for a in self.assets[1:]])

    def test_upload_completed_during_retry_is_preserved(self):
        self.pub.attempt = 2
        name = next(iter(self.pub.assets))
        self.assets = [{"name": name, "state": "starter", "size": 0, "id": 700,
                        "uploader": {"login": "github-actions[bot]"}}]
        def complete_after_inventory(path, *args, **kwargs):
            result = self.api(path, *args, **kwargs)
            if path == "releases/123/assets?per_page=100" and self.assets[0]["state"] == "starter":
                self.assets[0] = {"name": name, "state": "uploaded", "id": 700, "digest": "sha256:" + self.pub.assets[name]}
            return result
        self.pub.api.side_effect = complete_after_inventory
        self.assertFalse(self.pub.stage())
        self.assertEqual([], self.deleted)
        self.assertEqual(700, self.assets[0]["id"])

    def test_retry_preserves_invalid_placeholders_and_other_mismatched_assets(self):
        self.pub.attempt = 2
        first, second = self.pub.assets.keys()
        starter = {"name": first, "state": "starter", "size": 0, "id": 700,
                   "uploader": {"login": "github-actions[bot]"}, "digest": None}
        for extra in [
            {"name": first, "state": "uploaded", "digest": "sha256:" + self.pub.assets[first]},
            {"name": second, "state": "uploaded", "digest": "sha256:bad"},
            {**starter, "id": 701, "name": "unexpected"},
            {**starter, "id": 701, "name": second, "size": 32},
            {**starter, "id": 701, "name": second, "uploader": {"login": "another-uploader"}},
            {**starter, "id": 701, "name": second, "digest": "sha256:bad"},
        ]:
            with self.subTest(extra=extra):
                self.assets = [starter, extra]
                with self.assertRaises(ValueError):
                    self.pub.stage()
                self.assertEqual([starter, extra], self.assets)
                self.assertEqual([], self.deleted)

        for fields in ({"draft": False}, {"body": "another run"}):
            with self.subTest(fields=fields), patch.dict(self.draft, fields):
                self.assets = [starter]
                with self.assertRaises(ValueError):
                    self.pub.stage()
                self.assertEqual([starter], self.assets)
                self.assertEqual([], self.deleted)

    def test_draft_retry_uploads_only_missing_assets(self):
        self.pub.attempt = 2
        self.cut_upload = True
        with self.assertRaisesRegex(ValueError, "interrupted"):
            self.pub.stage()
        self.pub.attempt = 3
        self.assertFalse(self.pub.stage())
        self.assertEqual(set(self.pub.assets), {asset["name"] for asset in self.assets})
        self.assertEqual([], self.pushes)

    def test_retry_after_cli_and_symbols_preserves_push_order_and_verifies_publication(self):
        self.pub.attempt = 2
        self.pub.stage()
        self.cut_library = True
        with self.assertRaisesRegex(ValueError, "SqlDataPack.1.2.3.nupkg"):
            self.pub.publish()
        self.assertEqual(["SqlDataPack.Cli.1.2.3.nupkg"], self.received)
        self.assertTrue(self.draft["draft"])
        with patch.object(publisher, "verify_registry_package") as verify:
            self.pub.attempt = 3
            self.cut_symbol = True
            with self.assertRaisesRegex(ValueError, "SqlDataPack.1.2.3.snupkg"):
                self.pub.publish()
            verify.assert_called_once()
            self.pub.attempt = 4
            self.pub.publish()
            self.assertEqual(3, verify.call_count)
        self.assertEqual(["SqlDataPack.Cli.1.2.3.nupkg", "SqlDataPack.1.2.3.nupkg",
                          "SqlDataPack.Cli.1.2.3.snupkg", "SqlDataPack.1.2.3.snupkg"], self.received)
        self.assertEqual(1, self.pushes.count("SqlDataPack.Cli.1.2.3.snupkg"))
        self.assertTrue(self.pub.stage())


if __name__ == "__main__":
    unittest.main()
