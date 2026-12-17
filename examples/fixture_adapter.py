"""Offline vendor adapter and fake release service. Never invokes gh or the network."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mirror


def archive_bytes(name="com.example.sdk", version="1.0.0", *, root="package", extra=None, manifest=None):
    files = {"package.json": json.dumps(manifest if manifest is not None else {
        "name": name, "version": version, "license": "MIT", "dependencies": {}}).encode(),
        "LICENSE.md": b"MIT fixture license\n", "Runtime/Vendor.cs": b"// Vendor bytes stay unchanged.\n"}
    files.update(extra or {})
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:") as archive:
        for path, data in files.items():
            info = tarfile.TarInfo(f"{root}/{path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return gzip.compress(output.getvalue(), mtime=0)


def package(name="com.example.sdk", version="1.0.0", *, data=None, status=200):
    data = archive_bytes(name, version) if data is None and status == 200 else data
    url = f"https://vendor.example/{name}/{version}.tgz"
    return mirror.Package(name, version, f"SDK {version}", "Vendor SDK; keep upstream license.",
        lambda: mirror.ReadResult(data, url, status),
        mirror.Provenance(url, "MIT", ref="upm", sha="a" * 40,
            digest="sha256:" + hashlib.sha256(data).hexdigest() if data else None))


def packages():
    # Enumerate all versions and modules, including unavailable upstream artifacts.
    for version in ("1.0.0", "1.1.0"):
        for name in ("com.example.sdk", "com.example.analytics"):
            yield package(name, version, status=404 if (name, version) == ("com.example.analytics", "1.0.0") else 200)


class MemoryGitHub:
    repository = "example/OfflineMirror"

    def __init__(self):
        self.releases, self.blobs, self.writes = {}, {}, []
        self.next_id = 1

    def release(self, version):
        return self.releases.get(version)

    def create(self, package):
        self.writes.append(("create", package.version))
        self.releases[package.version] = {"id": self.next_id, "tag_name": package.version,
                                         "draft": False, "assets": []}
        self.next_id += 1

    def upload(self, version, path):
        self.writes.append(("upload", version, path.name))
        data = path.read_bytes()
        url = f"https://github.com/{self.repository}/releases/download/{version}/{path.name}"
        self.blobs[url] = data
        self.releases[version]["assets"].append({"id": self.next_id, "name": path.name,
            "state": "uploaded", "size": len(data), "browser_download_url": url,
            "digest": "sha256:" + hashlib.sha256(data).hexdigest()})
        self.next_id += 1


class MemoryHttp:
    def __init__(self, github):
        self.github = github

    def get(self, url, *, limit, optional404=False):
        data = self.github.blobs[url]
        if len(data) > limit:
            raise mirror.MirrorError("E_BUDGET", "Fixture download exceeds budget")
        return mirror.ReadResult(data, url, 200)


def seed(github, item):
    if github.release(item.version) is None:
        github.create(item)
    with tempfile.TemporaryDirectory(prefix="mirror-fixture-") as folder:
        path = Path(folder) / f"{item.name}-{item.version}.tgz"
        path.write_bytes(item.read().data)
        github.upload(item.version, path)
    github.writes.clear()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tooling-dir", default=str(mirror.ROOT / ".riseon-tooling"))
    parser.add_argument("--receipt", default="fixture-receipt.json")
    parser.add_argument("--summary", default="fixture-summary.md")
    args = parser.parse_args()
    tooling = mirror.load_tooling(args.tooling_dir)
    github = MemoryGitHub()
    seed(github, package())
    producer = mirror.Producer(tooling, github, MemoryHttp(github))
    code = mirror.run(packages, producer, args.receipt, args.summary)
    receipt = json.loads(Path(args.receipt).read_bytes())
    assert receipt["summary"] == {"discovered": 4, "existing": 1, "mirrored": 2, "404": 1, "rejected": 0, "failed": 0}
    assert code == 0
    print(json.dumps(receipt["summary"]))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(mirror.redact(error), file=sys.stderr)
        sys.exit(1)
