"""Mirror producer contract, revision 1. Vendor adapters implement packages()."""
import argparse
from dataclasses import asdict, dataclass
import hashlib
import http.client
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent
ATTEMPTS = 3
HTTP_TIMEOUT = 60
COMMAND_TIMEOUT = 120
MAX_RETRY_DELAY = 10
MAX_DISCOVERED = 20000


class MirrorError(Exception):
    def __init__(self, code, message, *, status=None, stderr="", headers=None):
        self.code, self.status = code, status
        self.stderr, self.headers = redact(stderr), dict(headers or {})
        super().__init__(redact(message))


def redact(value):
    text = str(value)
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "UPM_INDEX_TOKEN"):
        secret = os.environ.get(name)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(authorization[:=]\s*(?:bearer|token)\s+)\S+", r"\1[REDACTED]", text)
    return text[:4000]


def verify_tooling(folder):
    """Hash the pinned first-party module bundle before installing or importing it."""
    pin = json.loads((ROOT / "tooling-pin.json").read_bytes())
    folder = Path(folder).resolve()
    expected_modules = {str(Path(rel).relative_to("tools/riseon"))
                        for rel in pin["files"] if rel.endswith(".py")}
    actual_modules = {path.relative_to(folder / "tools/riseon").as_posix()
                      for path in (folder / "tools/riseon").rglob("*.py")}
    if actual_modules != expected_modules:
        raise MirrorError("E_TOOLING_PIN", "Pinned module inventory differs")
    for rel, expected in pin["files"].items():
        path = folder / rel
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise MirrorError("E_TOOLING_PIN", f"Pinned tooling bytes differ: {rel}")
    return folder


def load_tooling(folder):
    folder = verify_tooling(folder)
    if any(name == "riseon" or name.startswith("riseon.") for name in sys.modules):
        raise MirrorError("E_TOOLING_IMPORT", "Load pinned tooling once, before any riseon import")
    sys.path.insert(0, str(folder / "tools"))
    modules = tuple(importlib.import_module("riseon." + name) for name in ("config", "semver", "validate"))
    for module in modules:
        if not Path(module.__file__).resolve().is_relative_to(folder / "tools/riseon"):
            raise MirrorError("E_TOOLING_IMPORT", "Imported tooling outside the pinned directory")
    return modules


def public_url(value):
    parsed = urllib.parse.urlsplit(value) if isinstance(value, str) else None
    if (not parsed or parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        raise MirrorError("E_SOURCE_SCHEMA", "Provenance needs a public HTTPS URL without credentials/query/fragment")
    return value


@dataclass(frozen=True)
class Provenance:
    url: str
    license: str
    ref: str | None = None
    sha: str | None = None
    digest: str | None = None


@dataclass(frozen=True)
class ReadResult:
    data: bytes | None
    url: str
    status: int


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    title: str
    notes: str
    read: object
    provenance: Provenance


def packages():
    """Yield every served package/version as Package; see examples/fixture_adapter.py."""
    raise MirrorError("E_ADAPTER_REQUIRED", "Implement packages() for the vendor; the offline adapter is under examples/")


def retry_delay(headers, attempt):
    value = headers.get("retry-after")
    if value is not None:
        try:
            delay = float(value)
        except ValueError:
            return None
        return delay if 0 <= delay <= MAX_RETRY_DELAY else None
    return min(2 ** attempt, MAX_RETRY_DELAY)


def transient(status, headers):
    return status in (429, 500, 502, 503, 504) or (
        status == 403 and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers))


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise MirrorError("E_REDIRECT", "Download redirected outside HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Http:
    def __init__(self, *, sleep=time.sleep, opener=None):
        self.sleep = sleep
        self.opener = opener or urllib.request.build_opener(_Redirect()).open

    def get(self, url, *, limit, optional404=False):
        public_url(url)
        for attempt in range(ATTEMPTS):
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "riseon-mirror/1"})
                with self.opener(request, timeout=HTTP_TIMEOUT) as response:
                    status = response.status
                    if status != 200:
                        raise MirrorError("E_HTTP", "Unexpected download status", status=status)
                    length = response.headers.get("Content-Length")
                    if length is not None and (not length.isdigit() or int(length) > limit):
                        raise MirrorError("E_BUDGET", "Download Content-Length exceeds budget or is invalid")
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise MirrorError("E_BUDGET", "Download exceeds byte budget")
                    if length is not None and len(data) != int(length):
                        raise MirrorError("E_TRUNCATED", "Download bytes differ from Content-Length")
                    return ReadResult(data, url, 200)
            except urllib.error.HTTPError as error:
                status = error.code
                headers = {key.lower(): value for key, value in error.headers.items()}
                # Preserve a bounded diagnostic, never the request's authorization.
                body = error.read(2048).decode("utf-8", errors="replace")
                error.close()
                if status == 404 and optional404:
                    return ReadResult(None, url, 404)
                delay = retry_delay(headers, attempt)
                if transient(status, headers) and attempt + 1 < ATTEMPTS and delay is not None:
                    self.sleep(delay)
                    continue
                raise MirrorError("E_HTTP", f"GET failed: HTTP {status}", status=status,
                                  stderr=body, headers=headers) from error
            except (urllib.error.URLError, OSError, http.client.IncompleteRead) as error:
                if attempt + 1 < ATTEMPTS:
                    self.sleep(2 ** attempt)
                    continue
                raise MirrorError("E_TRANSPORT", str(error)) from error
        raise AssertionError("unreachable")


class GitHub:
    """GETs retry boundedly. Writes reconcile observed state instead of blind retries."""
    def __init__(self, repository, *, run=subprocess.run, sleep=time.sleep):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
            raise MirrorError("E_REPOSITORY", "Set GITHUB_REPOSITORY to owner/repository")
        self.repository, self.run, self.sleep = repository, run, sleep

    def command(self, args):
        try:
            return self.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                            timeout=COMMAND_TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            stderr = getattr(error, "stderr", "") or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            raise MirrorError("E_GH_TRANSPORT", str(error), stderr=stderr) from error

    def api(self, endpoint, *, absent404=False):
        for attempt in range(ATTEMPTS):
            result = self.command(["api", "--hostname", "github.com", "--include", endpoint])
            # gh --include emits HTTP headers before the JSON, also on HTTP errors.
            match = re.match(r"HTTP/\S+\s+(\d{3})[^\r\n]*\r?\n(.*?)\r?\n\r?\n(.*)\Z",
                             result.stdout, flags=re.S)
            if not match:
                raise MirrorError("E_GH_RESPONSE", "Missing HTTP status/headers from gh api", stderr=result.stderr)
            status = int(match[1])
            headers = {}
            for line in match[2].splitlines():
                key, sep, value = line.partition(":")
                if not sep:
                    raise MirrorError("E_GH_RESPONSE", "Malformed HTTP header", status=status, stderr=result.stderr)
                headers[key.lower()] = value.strip()
            if status == 404 and absent404 and result.returncode != 0:
                return None
            if status == 200 and result.returncode == 0:
                try:
                    return json.loads(match[3])
                except ValueError as error:
                    raise MirrorError("E_GH_SCHEMA", "Invalid JSON response", status=status) from error
            delay = retry_delay(headers, attempt)
            if transient(status, headers) and attempt + 1 < ATTEMPTS and delay is not None:
                self.sleep(delay)
                continue
            raise MirrorError("E_GH_HTTP", f"gh api failed: HTTP {status}, exit {result.returncode}",
                              status=status, stderr=result.stderr, headers=headers)
        raise AssertionError("unreachable")

    def release(self, version):
        endpoint = f"repos/{self.repository}/releases/tags/{urllib.parse.quote(version, safe='')}"
        release = self.api(endpoint, absent404=True)
        if release is None:
            return None
        if (not isinstance(release, dict) or type(release.get("id")) is not int
                or release.get("id", 0) <= 0 or release.get("tag_name") != version
                or release.get("draft") is not False):
            raise MirrorError("E_GH_SCHEMA", "Release identity/draft state is invalid")
        assets = []
        for page in range(1, 102):
            rows = self.api(f"repos/{self.repository}/releases/{release['id']}/assets?per_page=100&page={page}")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise MirrorError("E_GH_SCHEMA", "Expected a list of release assets")
            assets.extend(rows)
            if len(rows) < 100:
                release["assets"] = assets
                return release
        raise MirrorError("E_BUDGET", "Release asset pagination exceeds budget")

    def create(self, package):
        return self.write(["release", "create", package.version, "--repo", self.repository,
                           "--title", package.title, "--notes", package.notes])

    def upload(self, version, path):
        return self.write(["release", "upload", version, str(path), "--repo", self.repository])

    def write(self, args):
        result = self.command(args)
        if result.returncode:
            match = re.search(r"HTTP\s+(\d{3})", result.stderr)
            raise MirrorError("E_GH_WRITE", f"gh {args[1]} failed: exit {result.returncode}",
                              status=int(match[1]) if match else None, stderr=result.stderr)


def validate_package(package, semver):
    if not isinstance(package, Package) or not isinstance(package.provenance, Provenance):
        raise MirrorError("E_SOURCE_SCHEMA", "Adapter must yield Package with Provenance")
    try:
        identity = semver.asset_identity(f"{package.name}-{package.version}.tgz")
    except ValueError as error:
        raise MirrorError("E_SOURCE_SCHEMA", str(error)) from error
    if identity != (package.name, package.version) or not callable(package.read):
        raise MirrorError("E_SOURCE_SCHEMA", "Invalid identity/read callback")
    if not all(isinstance(x, str) and x.strip() and len(x) <= 100000 for x in (package.title, package.notes)):
        raise MirrorError("E_SOURCE_SCHEMA", "Release title and notes must be nonempty strings")
    p = package.provenance
    public_url(p.url)
    if not isinstance(p.license, str) or not p.license.strip():
        raise MirrorError("E_SOURCE_SCHEMA", "Adapter must state the upstream license or terms URL")
    if p.ref is not None and (not isinstance(p.ref, str) or not p.ref):
        raise MirrorError("E_SOURCE_SCHEMA", "Source ref must be nonempty when present")
    if p.sha is not None and not re.fullmatch(r"[0-9a-f]{40}", p.sha):
        raise MirrorError("E_SOURCE_SCHEMA", "Source SHA must be a resolved full commit SHA")
    if p.digest is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", p.digest):
        raise MirrorError("E_SOURCE_SCHEMA", "Source digest must be sha256:<hex> of the returned archive")


class Producer:
    def __init__(self, tooling, github, http):
        self.config, self.semver, self.validator = tooling
        self.github, self.http = github, http
        self.mode = "publish"

    def archive(self, data, package):
        if not isinstance(data, bytes) or not data or len(data) > self.config.MAX_ARCHIVE_BYTES:
            raise MirrorError("E_ARCHIVE", "Expected nonempty archive bytes within compressed budget")
        try:
            with tempfile.TemporaryDirectory(prefix="riseon-mirror-") as temp:
                path = Path(temp) / "package.tgz"
                path.write_bytes(data)
                files = self.validator.read_archive(path)
            manifest = self.config.json_object(files["package.json"])
            self.semver.parse(manifest.get("version"))
            if not self.validator.valid_dependencies(manifest.get("dependencies", {})):
                raise ValueError("Dependency versions must be exact UPM versions")
            if (manifest.get("name"), manifest.get("version")) != (package.name, package.version):
                raise ValueError("Manifest identity differs from discovered name/version")
        except (ValueError, UnicodeError, EOFError, OSError, tarfile.TarError) as error:
            raise MirrorError("E_ARCHIVE", str(error)) from error
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if package.provenance.digest is not None and digest != package.provenance.digest:
            raise MirrorError("E_DIGEST", "Archive differs from the adapter's expected digest")
        licenses = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()
                    if Path(name).name.lower().startswith(("license", "licence", "notice", "copying"))}
        return {"digest": digest, "size": len(data), "license": manifest.get("license"), "licenseFiles": licenses}

    def present(self, release, package):
        if release is None:
            return None
        filename = f"{package.name}-{package.version}.tgz"
        matches = [row for row in release["assets"] if row.get("name") == filename]
        if len(matches) > 1:
            raise MirrorError("E_GH_SCHEMA", "Duplicate asset name")
        if not matches:
            return None
        asset = matches[0]
        size = asset.get("size")
        if asset.get("state") != "uploaded" or type(size) is not int or size <= 0:
            raise MirrorError("ASSET_PENDING", f"Asset ID {asset.get('id')} is incomplete; maintainer must inspect before remediation")
        if size > self.config.MAX_ARCHIVE_BYTES:
            raise MirrorError("E_BUDGET", "Existing asset exceeds compressed budget")
        if type(asset.get("id")) is not int or asset["id"] <= 0:
            raise MirrorError("E_GH_SCHEMA", "Missing asset ID")
        url = asset.get("browser_download_url")
        expected = f"https://github.com/{self.github.repository}/releases/download/{package.version}/{filename}"
        if url != expected:
            raise MirrorError("E_GH_SCHEMA", "Asset download URL differs from repository/tag/name")
        data = self.http.get(url, limit=self.config.MAX_ARCHIVE_BYTES).data
        if len(data) != size:
            raise MirrorError("E_TRUNCATED", "Existing asset size differs from downloaded bytes")
        info = self.archive(data, package)
        if asset.get("digest") is not None and asset["digest"] != info["digest"]:
            raise MirrorError("E_DIGEST", "GitHub digest differs from downloaded asset")
        return dict(info, assetId=asset["id"], url=url)

    def publish(self, package):
        validate_package(package, self.semver)
        release = self.github.release(package.version)
        present = self.present(release, package)
        if present:
            return "existing", present
        if self.mode == "doctor":
            raise MirrorError("ASSET_MISSING", "No asset for this discovered package/version; rerun publisher to resume")
        result = package.read()
        if not isinstance(result, ReadResult) or result.url != package.provenance.url:
            raise MirrorError("E_SOURCE_SCHEMA", "read() must return ReadResult for the declared source URL")
        if result.data is None:
            if result.status != 404:
                raise MirrorError("E_SOURCE_SCHEMA", "None requires a confirmed source HTTP 404")
            return "404", {"status": 404, "url": result.url}
        if result.status != 200:
            raise MirrorError("E_SOURCE_SCHEMA", "Archive bytes require source status 200")
        info = self.archive(result.data, package)
        if self.mode == "dry-run":
            return "validated", info
        create_failure = None
        if release is None:
            failure = None
            try:
                self.github.create(package)
            except MirrorError as error:
                failure = error
            create_failure = failure
            try:
                release = self.github.release(package.version)
                present = self.present(release, package)
            except MirrorError as error:
                if failure:
                    error.write_error = error_info(failure)
                raise
            if release is None:
                raise failure or MirrorError("E_GH_WRITE", "Created release is not observable; rerun to resume")
            if present:
                if present["digest"] != info["digest"]:
                    raise MirrorError("E_IMMUTABLE", "Concurrent asset differs from validated bytes")
                if failure:
                    present["reconciledWriteError"] = error_info(failure)
                return "existing", present
        with tempfile.TemporaryDirectory(prefix="riseon-mirror-upload-") as temp:
            path = Path(temp) / f"{package.name}-{package.version}.tgz"
            path.write_bytes(result.data)
            failure = None
            try:
                self.github.upload(package.version, path)
            except MirrorError as error:
                failure = error
            try:
                present = self.present(self.github.release(package.version), package)
            except MirrorError as error:
                if failure:
                    error.write_error = error_info(failure)
                raise
            if not present:
                raise failure or MirrorError("E_UPLOAD_UNVERIFIED", "Uploaded asset is not observable; rerun to resume")
            if present["digest"] != info["digest"]:
                raise MirrorError("E_IMMUTABLE", "Uploaded asset differs from validated bytes")
        if failure:
            present["reconciledWriteError"] = error_info(failure)
        if create_failure:
            present["reconciledCreateError"] = error_info(create_failure)
        return "mirrored", present


def error_info(error):
    result = {"code": getattr(error, "code", "E_UNEXPECTED"), "message": redact(error),
            "status": getattr(error, "status", None), "stderr": getattr(error, "stderr", ""),
            "headers": {key: value for key, value in getattr(error, "headers", {}).items()
                        if key in ("retry-after", "x-ratelimit-remaining", "x-ratelimit-reset", "x-github-request-id")}}
    if hasattr(error, "write_error"):
        result["writeError"] = error.write_error
    return result


def run(packages, producer, receipt_path, summary_path):
    receipt = {"schemaVersion": 1, "contract": "riseon-mirror/1", "toolingSha": json.loads(
        (ROOT / "tooling-pin.json").read_bytes())["sha"], "indexRequest": "INDEX_NOT_REQUESTED", "mode": producer.mode, "partial": False,
        "summary": {key: 0 for key in ("discovered", "existing", "mirrored", "404", "rejected", "failed")},
        "packages": [], "errors": []}
    if producer.mode == "dry-run":
        receipt["summary"]["validated"] = 0
    seen = set()
    try:
        # Discover fully before any writes: a broken parser must not produce a partial inventory silently.
        inventory = []
        for package in packages():
            if len(inventory) >= MAX_DISCOVERED:
                raise MirrorError("E_BUDGET", "Discovery count exceeds budget")
            inventory.append(package)
        if not inventory:
            raise MirrorError("E_SOURCE_SCHEMA", "Source unexpectedly yielded no packages")
        receipt["summary"]["discovered"] = len(inventory)
        for package in inventory:
            validate_package(package, producer.semver)
            identity = package.name, package.version
            if identity in seen:
                raise MirrorError("E_SOURCE_SCHEMA", "Duplicate discovered package/version")
            seen.add(identity)
        for package in inventory:
            row = {"name": package.name, "version": package.version, "provenance": asdict(package.provenance)}
            try:
                state, result = producer.publish(package)
                row.update(state=state, result=result)
            except Exception as error:
                code = getattr(error, "code", "E_UNEXPECTED")
                state = "rejected" if code in ("E_ARCHIVE", "E_DIGEST", "E_SOURCE_SCHEMA", "E_BUDGET", "E_IMMUTABLE") else "failed"
                row.update(state=state, error=error_info(error))
                print(json.dumps(dict(package=package.name, version=package.version, **error_info(error))), file=sys.stderr)
            receipt["summary"][row["state"]] += 1
            receipt["packages"].append(row)
            receipt["partial"] = bool(receipt["summary"]["failed"] or receipt["summary"]["rejected"])
            save(receipt, receipt_path, summary_path)
    except Exception as error:
        receipt["errors"].append(error_info(error))
        print(json.dumps(error_info(error)), file=sys.stderr)
        receipt["summary"]["failed"] += 1
    receipt["partial"] = bool(receipt["summary"]["failed"] or receipt["summary"]["rejected"])
    save(receipt, receipt_path, summary_path)
    return 1 if receipt["partial"] else 0


def save(receipt, receipt_path, summary_path):
    receipt_path = Path(receipt_path)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temporary = receipt_path.with_name(receipt_path.name + ".tmp")
    temporary.write_bytes(payload)
    temporary.replace(receipt_path)
    lines = ["# Mirror", "", "| State | Count |", "|---|---:|"]
    lines += [f"| {key} | {value} |" for key, value in receipt["summary"].items()]
    lines += ["", "Index request: " + receipt["indexRequest"], "", "See the receipt artifact for per-package diagnostics."]
    lines += ["", "| Package | Version | State | Diagnostic |", "|---|---|---|---|"]
    for row in receipt["packages"]:
        diagnostic = row.get("error", {}).get("code", "")
        lines.append(f"| {row['name']} | {row['version']} | {row['state']} | {diagnostic} |")
    for error in receipt["errors"]:
        lines.append("\nError: " + error["code"])
    summary_path = Path(summary_path)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tooling-dir", default=str(ROOT / ".riseon-tooling"))
    parser.add_argument("--receipt", default="mirror-receipt.json")
    parser.add_argument("--summary", default="mirror-summary.md")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-tooling", action="store_true", help="Check bundle bytes without importing third-party dependencies")
    mode.add_argument("--doctor", action="store_true", help="Inspect assets without any writes")
    mode.add_argument("--dry-run", action="store_true", help="Validate missing upstream archives without any writes")
    mode.add_argument("--record-index", choices=("INDEX_NOT_REQUESTED", "INDEX_REQUESTED", "INDEX_REQUEST_FAILED"))
    args = parser.parse_args()
    if args.record_index:
        try:
            receipt = json.loads(Path(args.receipt).read_bytes())
            receipt["indexRequest"] = args.record_index
            save(receipt, args.receipt, args.summary)
            return 0
        except Exception as error:
            print(json.dumps(error_info(error)), file=sys.stderr)
            return 1
    try:
        if args.verify_tooling:
            verify_tooling(args.tooling_dir)
            print("Pinned tooling bytes verified")
            return 0
        tooling = load_tooling(args.tooling_dir)
        producer = Producer(tooling, GitHub(os.environ.get("GITHUB_REPOSITORY")), Http())
        producer.mode = "doctor" if args.doctor else "dry-run" if args.dry_run else "publish"
        return run(packages, producer, args.receipt, args.summary)
    except Exception as error:
        receipt = {"schemaVersion": 1, "partial": True, "indexRequest": "INDEX_NOT_REQUESTED",
                   "summary": {"discovered": 0, "existing": 0, "mirrored": 0, "404": 0, "rejected": 0, "failed": 1},
                   "packages": [], "errors": [error_info(error)]}
        save(receipt, args.receipt, args.summary)
        print(json.dumps(error_info(error)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(redact(error), file=sys.stderr)
        sys.exit(1)
