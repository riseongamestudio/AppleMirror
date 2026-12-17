"""Read-only Apple Core/GameKit discovery. No build, Git mutation or publishing.

Hosted use: python -B discover.py --plan plan.json
The default gh transport lets gh alone consume the workflow's GH_TOKEN.
Unauthenticated public use: add --transport urllib. Every HTTP error is fatal.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

UPSTREAM = "apple/unityplugins"
MIRROR = "riseongamestudio/AppleMirror"
BASE_TAG = "27.0"
BASE_SHA = "ffe61740e2fad5015948b14d41dbc0486664aed0"
CORE = "com.apple.unityplugin.core"
GAMEKIT = "com.apple.unityplugin.gamekit"
BASE_VERSIONS = {CORE: "3.3.0", GAMEKIT: "4.1.0"}
MANIFEST_PATHS = {
    CORE: "plug-ins/Apple.Core/Apple.Core_Unity/Assets/Apple.Core/package.json",
    GAMEKIT: "plug-ins/Apple.GameKit/Apple.GameKit_Unity/Assets/Apple.GameKit/package.json",
}
NUMBER = r"(?:0|[1-9][0-9]*)"
SEMVER = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}\Z")
FULL_TAG = re.compile(rf"v?({NUMBER}(?:\.{NUMBER}){{1,2}})\Z")
GAMEPLUGINS_TAG = re.compile(rf"GamePlugins-({NUMBER}(?:\.{NUMBER}){{0,2}})\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")


class DiscoveryError(Exception):
    """Unsafe, incomplete or unavailable discovery; never a successful no-op."""


def version(value):
    if not isinstance(value, str) or not SEMVER.fullmatch(value):
        raise DiscoveryError("Expected an exact stable x.y.z package version")
    return tuple(map(int, value.split(".")))


def commit_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise DiscoveryError("Expected a full resolved 40-character commit SHA")
    return value


def full_tag_version(tag):
    match = FULL_TAG.fullmatch(tag) or GAMEPLUGINS_TAG.fullmatch(tag)
    return tuple(map(int, match[1].split(".")))


def object_json(data):
    try:
        return json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise DiscoveryError("Invalid JSON from public GitHub GET") from error


class GitHub:
    """Only fixed-host GETs. Never reads tokens, auth files or Git configuration."""

    def __init__(self, transport="gh"):
        self.transport = transport
        self.receipts = []

    def get(self, endpoint):
        if not endpoint.startswith("repos/") or any(c in endpoint for c in "\r\n#"):
            raise DiscoveryError("Invalid GitHub GET endpoint")
        url = "https://api.github.com/" + endpoint
        receipt = {"method": "GET", "url": url, "transport": self.transport}
        self.receipts.append(receipt)
        try:
            if self.transport == "gh":
                result = subprocess.run(
                    ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint],
                    capture_output=True, timeout=45,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                receipt["exit_code"] = result.returncode
                if result.returncode:
                    # Do not echo gh stderr/environment: an external tool owns authentication.
                    raise DiscoveryError("gh GET failed; check Actions read permission/rate limit")
                data = result.stdout
            else:
                request = urllib.request.Request(url, headers={
                    "User-Agent": "AppleMirror-discovery", "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28"}, method="GET")
                with urllib.request.urlopen(request, timeout=30) as response:
                    receipt["status"] = response.status
                    data = response.read(8_000_001)
            if len(data) > 8_000_000:
                raise DiscoveryError("GitHub GET exceeded the response budget")
            receipt["sha256"] = hashlib.sha256(data).hexdigest()
            answer = object_json(data)
            receipt["response"] = answer
            return answer
        except urllib.error.HTTPError as error:
            receipt["status"] = error.code
            raise DiscoveryError(f"GitHub GET HTTP {error.code}; no empty-list fallback") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            receipt["error"] = type(error).__name__
            raise DiscoveryError("Public GitHub GET unavailable") from error

    def pages(self, endpoint):
        if "?" in endpoint:
            raise DiscoveryError("Pagination endpoint must not contain a query")
        items = []
        for page in range(1, 101):
            batch = self.get(f"{endpoint}?per_page=100&page={page}")
            if not isinstance(batch, list) or len(batch) > 100:
                raise DiscoveryError("Invalid GitHub paginated-list schema")
            if any(not isinstance(item, dict) for item in batch):
                raise DiscoveryError("Invalid GitHub list entry")
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise DiscoveryError("GitHub pagination exceeded the page budget")

    def manifest(self, sha, path):
        # The Contents API provides base64 bytes at an immutable commit ref.
        import base64
        data = self.get(f"repos/{UPSTREAM}/contents/{path}?ref={commit_sha(sha)}")
        if not isinstance(data, dict) or data.get("encoding") != "base64" or data.get("type") != "file":
            raise DiscoveryError("Invalid SHA-bound manifest response")
        if not isinstance(data.get("content"), str):
            raise DiscoveryError("Invalid manifest content encoding")
        try:
            raw = base64.b64decode("".join(data["content"].split()), validate=True)
        except (KeyError, ValueError, TypeError) as error:
            raise DiscoveryError("Invalid manifest content encoding") from error
        if len(raw) > 100_000:
            raise DiscoveryError("Manifest exceeded the size budget")
        return object_json(raw)

    def package_tree(self, sha, package):
        parent, _ = MANIFEST_PATHS[package].rsplit("/", 1)
        directory, leaf = parent.rsplit("/", 1)
        entries = self.get(f"repos/{UPSTREAM}/contents/{directory}?ref={commit_sha(sha)}")
        if not isinstance(entries, list):
            raise DiscoveryError("Invalid fixed-path package directory response")
        matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("name") == leaf]
        if len(matches) != 1 or matches[0].get("type") != "dir":
            raise DiscoveryError("Missing exact package source directory")
        return commit_sha(matches[0].get("sha"))


def resolve_tag(api, tag):
    endpoint = f"repos/{UPSTREAM}/git/ref/tags/{urllib.parse.quote(tag, safe='')}"
    data = api.get(endpoint)
    if not isinstance(data, dict) or data.get("ref") != "refs/tags/" + tag:
        raise DiscoveryError("GitHub did not return the exact requested tag ref")
    obj = data.get("object", {})
    seen = set()
    for _ in range(10):
        if not isinstance(obj, dict):
            raise DiscoveryError("Invalid tag object")
        sha = commit_sha(obj.get("sha"))
        if obj.get("type") == "commit":
            return sha
        if obj.get("type") != "tag" or sha in seen:
            raise DiscoveryError("Tag does not resolve to a commit")
        seen.add(sha)
        data = api.get(f"repos/{UPSTREAM}/git/tags/{sha}")
        if not isinstance(data, dict) or data.get("sha") != sha:
            raise DiscoveryError("Invalid annotated tag response")
        obj = data.get("object", {})
    raise DiscoveryError("Annotated tag chain exceeded the depth budget")


@dataclass(frozen=True)
class Candidate:
    sha: str
    tag: str
    core: str
    gamekit: str

    @property
    def versions(self):
        return {CORE: self.core, GAMEKIT: self.gamekit}

    @property
    def vector(self):
        return version(self.core), version(self.gamekit)


def read_versions(api, sha):
    manifests = {name: api.manifest(sha, path) for name, path in MANIFEST_PATHS.items()}
    versions = {}
    for name, manifest in manifests.items():
        if not isinstance(manifest, dict) or manifest.get("name") != name:
            raise DiscoveryError("Manifest package identity mismatch")
        versions[name] = manifest.get("version")
        version(versions[name])
    for name, manifest in manifests.items():
        dependencies = manifest.get("dependencies", {})
        if not isinstance(dependencies, dict):
            raise DiscoveryError("Invalid manifest dependencies")
        for dependency, requirement in dependencies.items():
            if dependency.startswith("com.apple.") and versions.get(dependency) != requirement:
                raise DiscoveryError("Apple package dependency mismatch or unsupported dependency")
        if name == GAMEKIT and dependencies.get(CORE) != versions[CORE]:
            raise DiscoveryError("GameKit must depend on the exact selected Core version")
    return versions


def select_candidate(api):
    tags = api.pages(f"repos/{UPSTREAM}/tags")
    releases = api.pages(f"repos/{UPSTREAM}/releases")
    unstable = set()
    for release in releases:
        if not isinstance(release.get("tag_name"), str):
            raise DiscoveryError("Invalid upstream release tag")
        if type(release.get("draft")) is not bool or type(release.get("prerelease")) is not bool:
            raise DiscoveryError("Missing upstream release stability metadata")
        if release.get("draft") or release.get("prerelease"):
            unstable.add(release["tag_name"])
    by_name = {}
    for tag in tags:
        name = tag.get("name")
        if not isinstance(name, str) or name in by_name:
            raise DiscoveryError("Invalid or duplicate upstream tag")
        target = tag.get("commit")
        if not isinstance(target, dict):
            raise DiscoveryError("Invalid upstream tag commit")
        by_name[name] = commit_sha(target.get("sha"))
    if BASE_TAG not in by_name or BASE_TAG in unstable:
        raise DiscoveryError("Required stable 27.0 baseline tag is missing")
    relevant = {BASE_TAG}
    full = set()
    components = {}
    for tag in by_name:
        if tag in unstable:
            continue
        match = FULL_TAG.fullmatch(tag)
        if (match and full_tag_version(tag) >= (27, 0)) or GAMEPLUGINS_TAG.fullmatch(tag):
            full.add(tag)
            relevant.add(tag)
        for prefix, package in (("Core-", CORE), ("GameKit-", GAMEKIT)):
            if tag.startswith(prefix) and SEMVER.fullmatch(tag[len(prefix):]):
                value = tag[len(prefix):]
                if version(value) >= version(BASE_VERSIONS[package]):
                    relevant.add(tag)
                    components[tag] = (package, value)
    resolved = {}
    for tag in sorted(relevant):
        resolved[tag] = resolve_tag(api, tag)
        if resolved[tag] != by_name[tag]:
            raise DiscoveryError("Tag changed during discovery; retry a fresh read")
    if resolved[BASE_TAG] != BASE_SHA:
        raise DiscoveryError("The immutable 27.0 baseline tag was moved")
    groups = {}
    for tag, sha in resolved.items():
        groups.setdefault(sha, set()).add(tag)
    candidates = []
    version_cache = {}
    def versions_at(sha):
        if sha not in version_cache:
            version_cache[sha] = read_versions(api, sha)
        return version_cache[sha]

    tree_cache = {}
    def package_tree(sha, package):
        key = sha, package
        if key not in tree_cache:
            tree_cache[key] = api.package_tree(sha, package)
        return tree_cache[key]

    comparisons = {}
    def comparison_at(sha):
        if sha not in comparisons:
            comparisons[sha] = api.get(f"repos/{UPSTREAM}/compare/{BASE_SHA}...{sha}")
        comparison = comparisons[sha]
        if not isinstance(comparison, dict):
            raise DiscoveryError("Invalid stable candidate ancestry response")
        return comparison

    for sha, names in groups.items():
        full_names = names & full
        core_tags = [t for t in names if components.get(t, (None,))[0] == CORE]
        kit_tags = [t for t in names if components.get(t, (None,))[0] == GAMEKIT]
        if sha != BASE_SHA and full_names and all(GAMEPLUGINS_TAG.fullmatch(t) for t in full_names):
            status = comparison_at(sha).get("status")
            if status in {"behind", "diverged"}:
                continue  # Historical GamePlugins release lines are outside the 27.0 lineage.
            if status != "ahead":
                raise DiscoveryError("Invalid historical full-release ancestry proof")
        if not full_names and not (core_tags and kit_tags):
            if not kit_tags:
                continue
            # A separately tagged Core is allowed only when its *whole package
            # tree* equals the Core tree at the GameKit tag. Equal manifests
            # alone do not authorize building an untagged development sibling.
            versions = versions_at(sha)
            matching = [t for t, (p, v) in components.items()
                        if p == CORE and v == versions[CORE]]
            if not matching:
                continue
            matched = False
            for core_tag in matching:
                core_sha = resolved[core_tag]
                core_manifest = api.manifest(core_sha, MANIFEST_PATHS[CORE])
                if not isinstance(core_manifest, dict) or core_manifest.get("name") != CORE or core_manifest.get("version") != components[core_tag][1]:
                    raise DiscoveryError("Core tag disagrees with its SHA-bound manifest")
                if package_tree(sha, CORE) == package_tree(core_sha, CORE):
                    matched = True
            if not matched:
                raise DiscoveryError("Component tags contain different Core package trees")
        versions = versions_at(sha)
        for tag in names & components.keys():
            package, expected = components[tag]
            if versions[package] != expected:
                raise DiscoveryError("Component tag disagrees with its SHA-bound manifest")
        if sha == BASE_SHA and versions != BASE_VERSIONS:
            raise DiscoveryError("Baseline manifests disagree with the required versions")
        if any(version(versions[p]) < version(BASE_VERSIONS[p]) for p in BASE_VERSIONS):
            raise DiscoveryError("Stable candidate would roll back a baseline package")
        if sha != BASE_SHA:
            comparison = comparison_at(sha)
            if comparison.get("status") != "ahead":
                raise DiscoveryError("Stable candidate is not a descendant of 27.0")
            merge_base = comparison.get("merge_base_commit")
            if not isinstance(merge_base, dict) or merge_base.get("sha") != BASE_SHA:
                raise DiscoveryError("Stable candidate ancestry proof is incomplete")
        if full_names:
            tag = max(full_names, key=lambda t: (full_tag_version(t), t))
        else:
            tag = sorted(kit_tags)[0]  # All package bytes belong to verified stable tags.
        candidates.append(Candidate(sha, tag, versions[CORE], versions[GAMEKIT]))
    winners = [c for c in candidates if all(
        c.vector[0] >= other.vector[0] and c.vector[1] >= other.vector[1] for other in candidates)]
    if not winners:
        raise DiscoveryError("No unique coherent latest package pair; conflicting versions/commits require review")
    # A vendor-wide release may change unrelated plugins without bumping Core
    # or GameKit. Reuse is safe only if the complete package tree is identical
    # at every eligible stable origin for that package/version.
    origins = {}
    for candidate in candidates:
        for package, value in candidate.versions.items():
            tree = package_tree(candidate.sha, package)
            key = package, value
            if key in origins and origins[key] != tree:
                raise DiscoveryError("Immutable package version has conflicting source trees")
            origins[key] = tree
    # Equal version vectors still need an unambiguous ordered source lineage.
    # Do not choose lexically between divergent commits, even for equal bytes.
    for winner in winners:
        ordered = True
        for other in winners:
            if winner.sha == other.sha:
                continue
            proof = api.get(f"repos/{UPSTREAM}/compare/{other.sha}...{winner.sha}")
            if (not isinstance(proof, dict) or proof.get("status") != "ahead"
                    or not isinstance(proof.get("merge_base_commit"), dict)
                    or proof["merge_base_commit"].get("sha") != other.sha):
                ordered = False
                break
        if ordered:
            return winner
    raise DiscoveryError("No unique coherent latest package pair; unordered origins require review")


def mirror_needed(api, candidate):
    # A 404 here is an error, including for a not-yet-created dry-run destination.
    releases = api.pages(f"repos/{MIRROR}/releases")
    expected = {f"{name}-{value}.tgz": value for name, value in candidate.versions.items()}
    found = {}
    release_tags = set()
    for release in releases:
        tag, release_id = release.get("tag_name"), release.get("id")
        if not isinstance(tag, str) or type(release_id) is not int or release_id <= 0:
            raise DiscoveryError("Invalid mirror release schema")
        if type(release.get("draft")) is not bool or type(release.get("prerelease")) is not bool:
            raise DiscoveryError("Missing mirror release stability metadata")
        if tag in release_tags:
            raise DiscoveryError("Duplicate immutable mirror release tag")
        release_tags.add(tag)
        if tag in candidate.versions.values():
            if release.get("draft") or release.get("prerelease"):
                raise DiscoveryError("Target mirror tag is occupied by a draft/prerelease")
        if release.get("draft") or release.get("prerelease"):
            continue
        assets = api.pages(f"repos/{MIRROR}/releases/{release_id}/assets")
        for asset in assets:
            name = asset.get("name")
            if not isinstance(name, str):
                raise DiscoveryError("Invalid release asset name")
            for package in candidate.versions:
                prefix = package + "-"
                if not name.startswith(prefix) or not name.endswith(".tgz"):
                    continue
                asset_version = name[len(prefix):-4]
                version(asset_version)
                if tag != asset_version:
                    raise DiscoveryError("Package asset must be under its exact package-version release tag")
                if version(asset_version) > version(candidate.versions[package]):
                    raise DiscoveryError("Mirror contains a newer package; refusing rollback")
                if name in expected:
                    if name in found:
                        raise DiscoveryError("Duplicate immutable package asset")
                    if asset.get("state") != "uploaded" or type(asset.get("size")) is not int or asset["size"] <= 0:
                        raise DiscoveryError("Existing exact-name asset is incomplete")
                    expected_url = f"https://github.com/{MIRROR}/releases/download/{tag}/{name}"
                    if (type(asset.get("id")) is not int or asset["id"] <= 0
                            or asset.get("browser_download_url") != expected_url):
                        raise DiscoveryError("Existing asset has an ambiguous repository/tag/name origin")
                    found[name] = release_id
    if set(found) == set(expected):
        return False
    # Producer resumes an existing stable version release if its package asset
    # is absent. Present immutable assets are reused, never replaced; Core and
    # GameKit can legitimately live in separate package-version releases.
    return True


def discover(api):
    candidate = select_candidate(api)
    return {"sha": candidate.sha, "tag": candidate.tag,
            "versions": candidate.versions, "needed": mirror_needed(api, candidate)}


def main(argv=None, api=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path, help="New output JSON path; existing files are refused")
    parser.add_argument("--transport", choices=("gh", "urllib"), default="gh")
    parser.add_argument("--evidence", type=Path, help="Optional new public GET receipt JSON path")
    args = parser.parse_args(argv)
    api = api if api is not None else GitHub(args.transport)
    error_message = None
    receipt_allowed = False
    plan = None
    try:
        if args.plan.exists() or (args.evidence and args.evidence.exists()):
            raise DiscoveryError("Output path already exists; use a new receipt/plan path")
        if args.evidence and args.plan.resolve() == args.evidence.resolve():
            raise DiscoveryError("Plan and evidence paths must differ")
        if not args.plan.parent.is_dir() or (args.evidence and not args.evidence.parent.is_dir()):
            raise DiscoveryError("Output parent directory must already exist")
        receipt_allowed = True
        plan = discover(api)
    except (DiscoveryError, OSError) as error:
        error_message = str(error)
    if receipt_allowed and args.evidence:
        try:
            with args.evidence.open("x", encoding="utf-8", newline="\n") as output:
                json.dump({"read_only": True, "selection_ok": error_message is None,
                           "error": error_message, "requests": getattr(api, "receipts", [])}, output, indent=2)
                output.write("\n")
        except OSError:
            error_message = "Could not write public GET receipt"
    if error_message is None:
        try:
            with args.plan.open("x", encoding="utf-8", newline="\n") as output:
                output.write(json.dumps(plan, indent=2) + "\n")
        except OSError as error:
            error_message = str(error)
    if error_message:
        print(f"Discovery failed: {error_message}", file=sys.stderr)
        return 1
    print(json.dumps(plan, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
