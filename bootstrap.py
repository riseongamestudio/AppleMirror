"""Prepare the exact reviewed UPM bundle; source copies are also digest-checked."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile

import mirror


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Local UPM clone or existing tooling bundle; no network when set")
    parser.add_argument("--tooling-dir", type=Path, default=mirror.ROOT / ".riseon-tooling")
    args = parser.parse_args()
    pin = json.loads((mirror.ROOT / "tooling-pin.json").read_bytes())
    if pin.get("repository") != "riseongamestudio/upm" or not re.fullmatch(r"[0-9a-f]{40}", pin.get("sha", "")):
        raise mirror.MirrorError("E_TOOLING_PIN", "Invalid tooling repository/revision")
    destination = args.tooling_dir.resolve()
    if destination.exists():
        mirror.verify_tooling(destination)
        print("Existing tooling bundle matches the reviewed pin")
        return 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    http = mirror.Http()
    with tempfile.TemporaryDirectory(prefix="mirror-tooling-", dir=destination.parent) as folder:
        staging = Path(folder) / "bundle"
        for rel, digest in pin["files"].items():
            parts = PurePosixPath(rel).parts
            if (len(parts) != 3 or parts[:2] != ("tools", "riseon") or "\\" in rel
                    or not (rel.endswith(".py") or rel == "tools/riseon/requirements.txt")
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise mirror.MirrorError("E_TOOLING_PIN", "Invalid pinned module path/digest")
            if args.source is not None:
                source = args.source / rel
                if source.is_symlink():
                    raise mirror.MirrorError("E_TOOLING_PIN", f"Symlink source is not allowed: {rel}")
                raw = source.read_bytes()
            else:
                url = f"https://raw.githubusercontent.com/{pin['repository']}/{pin['sha']}/{rel}"
                raw = http.get(url, limit=2 * 1024 * 1024).data
            if hashlib.sha256(raw).hexdigest() != digest:
                raise mirror.MirrorError("E_TOOLING_PIN", f"Tooling digest differs: {rel}")
            path = staging / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        mirror.verify_tooling(staging)
        staging.rename(destination)
    print("Prepared reviewed tooling bundle")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(json.dumps(mirror.error_info(error)), file=sys.stderr)
        sys.exit(1)
