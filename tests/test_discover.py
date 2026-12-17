"""Offline regressions: all network/process boundaries are mocked."""
import base64
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import discover as d

NEXT = "a" * 40
OTHER = "b" * 40
ANNOTATED = "c" * 40


def manifests(core="3.3.0", kit="4.1.0", dependency=None):
    return {d.CORE: {"name": d.CORE, "version": core},
            d.GAMEKIT: {"name": d.GAMEKIT, "version": kit,
                        "dependencies": {d.CORE: dependency or core}}}


def release(tag="3.3.0", release_id=1, **extra):
    return dict(id=release_id, tag_name=tag, draft=False, prerelease=False, **extra)


def asset(package, value, **extra):
    name = f"{package}-{value}.tgz"
    answer = {"id": 10, "name": name, "state": "uploaded", "size": 50,
              "browser_download_url": f"https://github.com/{d.MIRROR}/releases/download/{value}/{name}"}
    answer.update(extra)
    return answer


class Fake(d.GitHub):
    def __init__(self):
        super().__init__()
        self.tags = {d.BASE_TAG: d.BASE_SHA}
        self.objects = {}
        self.packages = {d.BASE_SHA: manifests()}
        self.upstream_releases = []
        self.mirror_releases = []
        self.assets = {}
        self.comparisons = {}
        self.trees = {}
        self.called = []

    def add(self, tag="28.0", sha=NEXT, core="3.4.0", kit="4.2.0"):
        self.tags[tag] = sha
        self.packages[sha] = manifests(core, kit)
        self.comparisons[sha] = {"status": "ahead", "merge_base_commit": {"sha": d.BASE_SHA}}
        for package, value in ((d.CORE, core), (d.GAMEKIT, kit)):
            self.trees[sha, package] = self.trees.get((d.BASE_SHA, package), d.BASE_SHA) if value == d.BASE_VERSIONS[package] else sha

    def get(self, endpoint):
        self.called.append(endpoint)
        prefix = f"repos/{d.UPSTREAM}/"
        if endpoint.startswith(prefix + "git/ref/tags/"):
            tag = endpoint.split("git/ref/tags/", 1)[1]
            return {"ref": "refs/tags/" + tag,
                    "object": self.objects.get(tag, {"type": "commit", "sha": self.tags[tag]})}
        if endpoint.startswith(prefix + "git/tags/"):
            return self.objects[endpoint.rsplit("/", 1)[1]]
        if endpoint.startswith(prefix + "compare/"):
            return self.comparisons.get(endpoint.split("compare/", 1)[1], self.comparisons.get(endpoint.rsplit("...", 1)[1]))
        if endpoint.startswith(prefix + "contents/"):
            path, sha = endpoint.split("contents/", 1)[1].split("?ref=")
            for package, manifest_path in d.MANIFEST_PATHS.items():
                parent = manifest_path.rsplit("/", 1)[0]
                directory, leaf = parent.rsplit("/", 1)
                if path == directory:
                    return [{"name": leaf, "type": "dir", "sha": self.trees.get((sha, package), self.trees.get(sha, sha))}]
            name = next(n for n, p in d.MANIFEST_PATHS.items() if p == path)
            return {"type": "file", "encoding": "base64", "content": base64.b64encode(
                json.dumps(self.packages[sha][name]).encode()).decode()}
        target, pagination = endpoint.split("?")
        page = int(pagination.rsplit("=", 1)[1])
        if target == prefix + "tags":
            values = [{"name": t, "commit": {"sha": s}} for t, s in self.tags.items()]
        elif target == prefix + "releases":
            values = self.upstream_releases
        elif target == f"repos/{d.MIRROR}/releases":
            values = self.mirror_releases
        elif target.startswith(f"repos/{d.MIRROR}/releases/"):
            values = self.assets[int(target.split("/")[-2])]
        else:
            raise AssertionError("Unexpected GET " + endpoint)
        return values[(page-1)*100:page*100]


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("Unit tests must be offline"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.api = Fake()

    def test_baseline_exact_plan(self):
        self.assertEqual(d.discover(self.api), {"sha": d.BASE_SHA, "tag": "27.0",
                         "versions": d.BASE_VERSIONS, "needed": True})
        reads = [x for x in self.api.called if "/contents/" in x]
        self.assertEqual(len(reads), 4)  # Two manifests and two immutable package trees.
        self.assertTrue(all(x.endswith("?ref=" + d.BASE_SHA) for x in reads))

    def test_latest_semantic_versions_not_first_tag_or_lexical_order(self):
        self.api.add("29.0", OTHER, "3.9.0", "4.9.0")
        self.api.add("28.0", NEXT, "3.10.0", "4.10.0")
        self.assertEqual(d.discover(self.api)["sha"], NEXT)

    def test_annotated_tag_is_peeled(self):
        self.api.objects[d.BASE_TAG] = {"type": "tag", "sha": ANNOTATED}
        self.api.objects[ANNOTATED] = {"sha": ANNOTATED, "object": {"type": "commit", "sha": d.BASE_SHA}}
        self.assertEqual(d.discover(self.api)["sha"], d.BASE_SHA)

    def test_component_pair_at_exact_same_commit_is_eligible(self):
        self.api.add("GameKit-4.2.0")
        self.api.tags["Core-3.4.0"] = NEXT
        self.assertEqual(d.discover(self.api)["tag"], "GameKit-4.2.0")

    def test_lone_component_tag_does_not_release_sibling(self):
        self.api.add("GameKit-4.2.0")
        self.assertEqual(d.discover(self.api)["sha"], d.BASE_SHA)

    def test_different_commit_stable_components_require_identical_whole_core_tree(self):
        self.api.add("GameKit-4.2.0")
        self.api.tags["Core-3.4.0"] = OTHER
        self.api.packages[OTHER] = manifests("3.4.0", "4.1.0")
        self.api.packages[OTHER][d.GAMEKIT]["dependencies"][d.CORE] = "3.3.0"
        self.api.trees[NEXT, d.CORE] = self.api.trees[OTHER, d.CORE] = "d" * 40
        self.assertEqual(d.discover(self.api)["sha"], NEXT)
        self.api.trees[OTHER, d.CORE] = "e" * 40
        with self.assertRaisesRegex(d.DiscoveryError, "different Core package trees"):
            d.discover(self.api)

    def test_prerelease_and_dev_tags_are_ignored(self):
        for tag in ("29.0-beta.1", "Core-9.0.0-preview", "development", "main"):
            self.api.tags[tag] = OTHER
        self.api.add("28.0")
        self.api.upstream_releases = [dict(release("28.0"), prerelease=True)]
        self.assertEqual(d.discover(self.api)["sha"], d.BASE_SHA)

    def test_full_tag_preferred_to_component_alias_at_same_commit(self):
        self.api.add()
        self.api.tags.update({"GameKit-4.2.0": NEXT, "Core-3.4.0": NEXT})
        self.assertEqual(d.discover(self.api)["tag"], "28.0")

    def test_historical_and_future_gameplugins_full_tags_are_considered_by_ancestry(self):
        self.api.add("GamePlugins-8", OTHER, "3.1.0", "3.0.0")
        self.api.add("GamePlugins-9", NEXT)
        for status in ("behind", "diverged"):
            with self.subTest(status=status):
                self.api.comparisons[OTHER] = {"status": status}
                self.assertEqual(d.discover(self.api)["tag"], "GamePlugins-9")
                self.assertFalse(any("/contents/" in x and x.endswith(OTHER) for x in self.api.called))

    def test_release_list_pagination_finds_existing_pair_after_first_page(self):
        self.api.mirror_releases = [release(f"unrelated-{i}", i+1) for i in range(100)] + [release("3.3.0", 101), release("4.1.0", 102)]
        self.api.assets = {i+1: [] for i in range(100)}
        self.api.assets[101] = [asset(d.CORE, "3.3.0")]
        self.api.assets[102] = [asset(d.GAMEKIT, "4.1.0")]
        self.assertFalse(d.discover(self.api)["needed"])

    def test_moved_baseline_and_racing_ref_fail(self):
        self.api.tags[d.BASE_TAG] = OTHER
        with self.assertRaisesRegex(d.DiscoveryError, "baseline tag was moved"):
            d.discover(self.api)
        self.api = Fake()
        self.api.objects[d.BASE_TAG] = {"type": "commit", "sha": OTHER}
        with self.assertRaisesRegex(d.DiscoveryError, "Tag changed"):
            d.discover(self.api)

    def test_manifest_identity_dependency_and_stability_fail_closed(self):
        mutations = [(d.CORE, "name", "wrong"), (d.CORE, "version", "3.3.0-dev"),
                     (d.GAMEKIT, "dependencies", {d.CORE: "^3.3.0"}),
                     (d.GAMEKIT, "dependencies", {d.CORE: "3.3.0", "com.apple.unknown": "1.0.0"})]
        for package, field, value in mutations:
            with self.subTest(field=field, value=value):
                api = Fake()
                api.packages[d.BASE_SHA][package][field] = value
                with self.assertRaises(d.DiscoveryError):
                    d.discover(api)

    def test_tag_manifest_mismatch_fails(self):
        self.api.add("Core-3.4.1")
        self.api.tags["GameKit-4.2.0"] = NEXT
        with self.assertRaisesRegex(d.DiscoveryError, "tag disagrees"):
            d.discover(self.api)

    def test_non_descendant_and_baseline_rollback_fail(self):
        for status in ("behind", "diverged", "identical"):
            with self.subTest(status=status):
                api = Fake()
                api.add()
                api.comparisons[NEXT]["status"] = status
                with self.assertRaisesRegex(d.DiscoveryError, "descendant"):
                    d.discover(api)
        self.api.add(core="3.2.0")
        with self.assertRaisesRegex(d.DiscoveryError, "roll back"):
            d.discover(self.api)

    def test_conflicting_vectors_and_same_versions_at_distinct_commits_fail(self):
        self.api.add("28.0", NEXT, "3.5.0", "4.2.0")
        self.api.add("29.0", OTHER, "3.4.0", "4.3.0")
        with self.assertRaisesRegex(d.DiscoveryError, "unique coherent"):
            d.discover(self.api)
        self.api.packages[OTHER] = self.api.packages[NEXT]
        with self.assertRaisesRegex(d.DiscoveryError, "conflicting source trees"):
            d.discover(self.api)

    def test_new_full_release_with_identical_baseline_packages_is_safe(self):
        self.api.add(core="3.3.0", kit="4.1.0")
        self.assertEqual(d.discover(self.api)["sha"], NEXT)
        self.api.trees[NEXT, d.GAMEKIT] = OTHER
        with self.assertRaisesRegex(d.DiscoveryError, "conflicting source trees"):
            d.discover(self.api)

    def test_equal_release_pair_requires_identical_trees_and_ordered_origins(self):
        self.api.add("28.0", NEXT)
        self.api.add("29.0", OTHER)
        for package in d.BASE_VERSIONS:
            self.api.trees[OTHER, package] = NEXT
        self.api.comparisons[NEXT + "..." + OTHER] = {"status": "ahead", "merge_base_commit": {"sha": NEXT}}
        self.api.comparisons[OTHER + "..." + NEXT] = {"status": "behind", "merge_base_commit": {"sha": NEXT}}
        self.assertEqual(d.discover(self.api)["sha"], OTHER)
        self.api.comparisons[NEXT + "..." + OTHER]["status"] = "diverged"
        with self.assertRaisesRegex(d.DiscoveryError, "unordered origins"):
            d.discover(self.api)

    def existing_pair(self):
        self.api.mirror_releases = [release("3.3.0", 1), release("4.1.0", 2)]
        self.api.assets = {1: [asset(d.CORE, "3.3.0")], 2: [asset(d.GAMEKIT, "4.1.0")]}

    def test_exact_existing_assets_mean_not_needed(self):
        self.existing_pair()
        self.api.assets[1].append({"name": "unrelated.txt"})
        self.assertFalse(d.discover(self.api)["needed"])

    def test_substring_asset_names_never_count(self):
        self.api.mirror_releases = [release("unrelated")]
        self.api.assets[1] = [{"name": "prefix-com.apple.unityplugin.core-3.3.0.tgz"},
                              {"name": "com.apple.unityplugin.gamekit-4.1.0.tgz.backup"}]
        self.assertTrue(d.discover(self.api)["needed"])

    def test_existing_empty_or_partial_releases_can_resume(self):
        self.existing_pair()
        self.api.assets[2] = []
        self.assertTrue(d.discover(self.api)["needed"])
        self.api.assets[1] = []
        self.assertTrue(d.discover(self.api)["needed"])

    def test_existing_incomplete_asset_never_overwritten(self):
        self.existing_pair()
        self.api.assets[1][0]["size"] = 0
        with self.assertRaisesRegex(d.DiscoveryError, "incomplete"):
            d.discover(self.api)

    def test_existing_asset_requires_canonical_repository_tag_and_name(self):
        for mutation in ({"id": 0}, {"browser_download_url": "https://example.com/core.tgz"}):
            with self.subTest(mutation=mutation):
                self.existing_pair()
                self.api.assets[1][0].update(mutation)
                with self.assertRaisesRegex(d.DiscoveryError, "ambiguous"):
                    d.discover(self.api)

    def test_equal_package_versions_share_one_release_and_partial_pair_resumes(self):
        self.api.add(core="4.2.0", kit="4.2.0")
        self.api.mirror_releases = [release("4.2.0")]
        self.api.assets[1] = [asset(d.CORE, "4.2.0")]
        self.assertTrue(d.discover(self.api)["needed"])
        self.api.assets[1].append(asset(d.GAMEKIT, "4.2.0"))
        self.assertFalse(d.discover(self.api)["needed"])

    def test_bumping_only_gamekit_cannot_change_an_immutable_core_tree(self):
        self.api.add(core="3.3.0", kit="4.2.0")
        self.api.trees[NEXT, d.CORE] = NEXT
        with self.assertRaisesRegex(d.DiscoveryError, "conflicting source trees"):
            d.discover(self.api)

    def test_vendor_tag_asset_origin_is_rejected(self):
        self.api.mirror_releases = [release("27.0")]
        self.api.assets[1] = [asset(d.CORE, "3.3.0")]
        with self.assertRaisesRegex(d.DiscoveryError, "package-version"):
            d.discover(self.api)

    def test_previous_core_asset_can_be_reused_for_new_gamekit_without_overwrite(self):
        self.api.add(core="3.3.0", kit="4.2.0")
        self.existing_pair()
        self.assertTrue(d.discover(self.api)["needed"])

    def test_complete_versions_across_immutable_releases_mean_not_needed(self):
        self.api.add(core="3.3.0", kit="4.2.0")
        self.existing_pair()
        self.api.mirror_releases.append(release("4.2.0", 3))
        self.api.assets[3] = [asset(d.GAMEKIT, "4.2.0")]
        self.assertFalse(d.discover(self.api)["needed"])

    def test_mirror_newer_version_and_duplicate_assets_fail(self):
        self.api.mirror_releases = [release("4.10.0")]
        self.api.assets[1] = [asset(d.GAMEKIT, "4.10.0")]
        with self.assertRaisesRegex(d.DiscoveryError, "rollback"):
            d.discover(self.api)
        self.api.mirror_releases = [release("3.3.0")]
        self.api.assets[1] = [asset(d.CORE, "3.3.0"), asset(d.CORE, "3.3.0")]
        with self.assertRaisesRegex(d.DiscoveryError, "Duplicate"):
            d.discover(self.api)

    def test_draft_target_never_overwritten(self):
        self.api.mirror_releases = [dict(release(), draft=True)]
        with self.assertRaisesRegex(d.DiscoveryError, "occupied"):
            d.discover(self.api)

    def test_pagination_is_complete_including_release_assets(self):
        self.api.tags = {f"ignored-{i}": OTHER for i in range(100)} | self.api.tags
        self.existing_pair()
        self.api.assets[1] = [{"name": f"unrelated-{i}"} for i in range(100)] + [asset(d.CORE, "3.3.0")]
        self.assertFalse(d.discover(self.api)["needed"])
        self.assertIn(f"repos/{d.UPSTREAM}/tags?per_page=100&page=2", self.api.called)
        self.assertIn(f"repos/{d.MIRROR}/releases/1/assets?per_page=100&page=2", self.api.called)

    def test_http_errors_including_real_missing_destination_never_mean_needed(self):
        for status in (401, 403, 404, 429, 500):
            with self.subTest(status=status):
                with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
                        "https://api.github.com", status, "failed", {}, None)):
                    with self.assertRaisesRegex(d.DiscoveryError, str(status)):
                        d.GitHub("urllib").pages(f"repos/{d.MIRROR}/releases")

    def test_gh_transport_only_gets_and_never_prints_tool_stderr(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"DO-NOT-PRINT")) as run:
            with self.assertRaises(d.DiscoveryError) as error:
                d.GitHub("gh").get(f"repos/{d.MIRROR}/releases")
            self.assertNotIn("DO-NOT-PRINT", str(error.exception))
            self.assertIn("GET", run.call_args.args[0])
            self.assertNotIn("env", run.call_args.kwargs)
            self.assertEqual(run.call_args.args[0][:4], ["gh", "api", "--hostname", "github.com"])

    def test_cli_writes_exact_json_only_on_success_and_refuses_stale_output(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            plan = Path(folder) / "plan.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(d.main(["--plan", str(plan)], self.api), 0)
                self.assertEqual(set(json.loads(plan.read_text(encoding="utf-8"))), {"sha", "tag", "versions", "needed"})
                before = plan.read_bytes()
                self.assertEqual(d.main(["--plan", str(plan)], self.api), 1)
                self.assertEqual(plan.read_bytes(), before)
                plan.unlink()
                self.api.tags = {}
                self.assertEqual(d.main(["--plan", str(plan)], self.api), 1)
                self.assertFalse(plan.exists())

    def test_cli_plan_cannot_be_used_as_its_own_failure_receipt(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            plan = Path(folder) / "plan.json"
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(d.main(["--plan", str(plan), "--evidence", str(plan)], self.api), 1)
            self.assertFalse(plan.exists())
            self.assertEqual(self.api.called, [])

    def test_cli_api_failure_retains_receipt_without_success_plan(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            plan, receipt = Path(folder) / "plan.json", Path(folder) / "receipt.json"
            self.api.tags = {}
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(d.main(["--plan", str(plan), "--evidence", str(receipt)], self.api), 1)
            self.assertFalse(plan.exists())
            self.assertFalse(json.loads(receipt.read_text(encoding="utf-8"))["selection_ok"])

    def test_malformed_api_schema_fails_with_actionable_error(self):
        with patch.object(self.api, "pages", return_value=[{"name": "27.0", "commit": None}]):
            # The first pages call is tags, the next is releases; reject the
            # release schema too rather than exposing a Python traceback.
            with self.assertRaises(d.DiscoveryError):
                d.discover(self.api)

    def test_missing_manifest_bytes_or_release_stability_metadata_fail_closed(self):
        with patch.object(self.api, "get", return_value={"type": "file", "encoding": "base64", "content": None}):
            with self.assertRaisesRegex(d.DiscoveryError, "content encoding"):
                self.api.manifest(d.BASE_SHA, d.MANIFEST_PATHS[d.CORE])
        self.api.mirror_releases = [{"id": 1, "tag_name": "27.0"}]
        with self.assertRaisesRegex(d.DiscoveryError, "stability metadata"):
            d.discover(self.api)

    def test_annotated_tag_cycle_never_yields_a_plan(self):
        self.api.objects[d.BASE_TAG] = {"type": "tag", "sha": ANNOTATED}
        self.api.objects[ANNOTATED] = {"sha": ANNOTATED, "object": {"type": "tag", "sha": ANNOTATED}}
        with self.assertRaisesRegex(d.DiscoveryError, "does not resolve"):
            d.discover(self.api)


if __name__ == "__main__":
    unittest.main()
