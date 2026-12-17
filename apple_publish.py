"""Trusted Apple discovery-plan publisher; no build or vendor execution.

Place beside the reviewed mirror.py and its own verified tooling-pin.json bundle.
Receipt files are written in the current working directory. Regenerated candidates
never replace an existing validated immutable release asset.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys

import mirror

REPOSITORY = "riseongamestudio/AppleMirror"
UPSTREAM_SHA = "ffe61740e2fad5015948b14d41dbc0486664aed0"
UPSTREAM_TAG = "27.0"
VERSIONS = {"com.apple.unityplugin.core": "3.3.0", "com.apple.unityplugin.gamekit": "4.1.0"}
MIRROR_HASH = "ddfc2821584415a3d34ae8f456f7980fc01d1625f245f3c8ff4bd1633cbb37a9"
PIN_HASH = "d21f2e3dbbabd1f32e698ffb4c8b007b0af6e0e94f2df597f5280cff47ea6b53"
LICENSE_HASH = "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"
SOURCE_URL = "https://github.com/apple/unityplugins/tree/" + UPSTREAM_SHA
LICENSE_URL = "https://github.com/apple/unityplugins/blob/" + UPSTREAM_SHA + "/LICENSE.txt"
SYMBOLS = {
    "com.apple.unityplugin.core": {"NSObject_Free", "NSObject_As", "NSObject_Is", "NSObject_IsEqual", "NSObject_Hash"},
    "com.apple.unityplugin.gamekit": {"GKLocalPlayer_GetLocal", "GKLocalPlayer_GetIsAuthenticated", "GKLocalPlayer_SetAuthenticateHandler"},
}
RECEIPT = "mirror-receipt.json"
SUMMARY = "mirror-summary.md"
NUMBER = r"(?:0|[1-9][0-9]*)"
STABLE = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}\Z")


def stable_version(value):
    if not isinstance(value, str) or not STABLE.fullmatch(value):
        fail("E_PLAN", "Expected an exact stable package version")
    return tuple(map(int, value.split(".")))


def fail(code, message):
    raise mirror.MirrorError(code, message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def bounded_read(path, limit):
    """Reject links/special files and oversize inputs before any content read."""
    path = Path(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        fail("E_INPUT", "Input must be a regular non-link file")
    if not 0 < before.st_size <= limit:
        fail("E_BUDGET", "Input size is outside the permitted byte budget")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size) != (before.st_dev, before.st_ino, before.st_size):
            fail("E_INPUT", "Input changed while opening")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (len(data) != before.st_size or len(data) > limit or
            (after.st_size, after.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns)):
        fail("E_INPUT", "Input changed while reading")
    return data


def plan_from(path, config):
    plan = config.json_object(bounded_read(path, 16384))
    if (set(plan) != {"sha", "tag", "versions", "needed"} or
            not isinstance(plan.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", plan["sha"]) or
            type(plan.get("needed")) is not bool or not isinstance(plan.get("versions"), dict) or
            set(plan["versions"]) != set(VERSIONS) or not isinstance(plan.get("tag"), str)):
        fail("E_PLAN", "Expected the exact trusted discovery plan schema")
    versions = plan["versions"]
    if any(stable_version(versions[name]) < stable_version(baseline) for name, baseline in VERSIONS.items()):
        fail("E_PLAN", "Plan rolls back the pinned Apple 27.0 baseline")
    tag = plan["tag"]
    full = re.fullmatch(rf"v?({NUMBER}(?:\.{NUMBER}){{1,2}})", tag)
    historic = re.fullmatch(rf"GamePlugins-({NUMBER}(?:\.{NUMBER}){{0,2}})", tag)
    component = tag == "GameKit-" + versions["com.apple.unityplugin.gamekit"]
    if not ((full and tuple(map(int, full[1].split("."))) >= (27, 0)) or historic or component):
        fail("E_PLAN", "Plan tag is not a coherent stable discovery tag")
    if plan["sha"] == UPSTREAM_SHA:
        if tag != UPSTREAM_TAG or versions != VERSIONS:
            fail("E_PLAN", "Pinned baseline SHA/tag/version inventory differs")
    elif tag == UPSTREAM_TAG:
        fail("E_PLAN", "The baseline tag cannot point at a different source")
    # Discovery verifies ancestry and package tree equality when a later
    # vendor-wide tag leaves both package versions unchanged.
    return plan


def unpack(fmt, data, offset):
    size = struct.calcsize(fmt)
    if offset < 0 or offset + size > len(data):
        fail("E_NATIVE", "Truncated Mach-O structure")
    return struct.unpack_from(fmt, data, offset)


def thin_macho(data, platform, required):
    """Read 64-bit Mach-O load commands/nlist; never load or run the image."""
    magic, cpu, subtype, kind, count, command_bytes, flags, reserved = unpack("<8I", data, 0)
    if magic != 0xFEEDFACF or cpu not in (0x100000C, 0x1000007) or kind not in ((6, 8) if platform == 1 else (6,)):
        fail("E_NATIVE", "Expected a supported 64-bit native dylib/bundle")
    end = 32 + command_bytes
    if end > len(data) or count > 8192:
        fail("E_NATIVE", "Invalid Mach-O command budget")
    offset, builds, symtabs = 32, [], []
    for _ in range(count):
        cmd, size = unpack("<2I", data, offset)
        if size < 8 or size % 8 or offset + size > end:
            fail("E_NATIVE", "Invalid Mach-O load command size")
        if cmd == 0x32:  # LC_BUILD_VERSION distinguishes iOS arm64 from simulator arm64.
            if size < 24:
                fail("E_NATIVE", "Truncated LC_BUILD_VERSION")
            target, minimum, sdk, tools = unpack("<4I", data, offset + 8)
            if 24 + tools * 8 > size:
                fail("E_NATIVE", "Invalid LC_BUILD_VERSION tool count")
            builds.append(target)
        elif cmd == 0x2:
            if size != 24:
                fail("E_NATIVE", "Invalid LC_SYMTAB")
            symtabs.append(unpack("<4I", data, offset + 8))
        offset += size
    if offset != end or builds != [platform] or len(symtabs) != 1:
        fail("E_NATIVE", "Missing, duplicate or wrong Mach-O platform/symbol table")
    symoff, nsyms, stroff, strsize = symtabs[0]
    if (symoff < end or stroff < end or nsyms > 2000000 or
            symoff + nsyms * 16 > len(data) or stroff + strsize > len(data) or
            not (symoff + nsyms * 16 <= stroff or stroff + strsize <= symoff)):
        fail("E_NATIVE", "Invalid Mach-O symbol/string table bounds")
    found = set()
    # Compare only required exported, defined symbols. Do not retain arbitrary strings.
    expected = {("_" + name).encode(): name for name in required}
    for i in range(nsyms):
        index, ntype, section, desc, value = unpack("<IBBHQ", data, symoff + 16 * i)
        if index >= strsize:
            fail("E_NATIVE", "Symbol string offset exceeds string table")
        if ntype & 0xF0 or ntype & 0x0F != 0x0F or not section:  # Exclude N_STAB/N_PEXT; require N_EXT|N_SECT.
            continue
        start = stroff + index
        # Swift may export long mangled names. Only the fixed interop inventory
        # matters here; skip longer unrelated names without scanning/copying them.
        stop = data.find(b"\0", start, min(stroff + strsize, start + max(map(len, expected)) + 1))
        if stop < 0:
            continue
        symbol = data[start:stop]
        if symbol in expected:
            found.add(expected[symbol])
    if found != required:
        fail("E_NATIVE", "Native binary lacks required defined public interop symbols")
    return cpu


def native_image(data, platform, required):
    if not data:
        fail("E_NATIVE", "Empty native cell")
    magic = data[:4]
    formats = {b"\xca\xfe\xba\xbe": (">", False), b"\xbe\xba\xfe\xca": ("<", False),
               b"\xca\xfe\xba\xbf": (">", True), b"\xbf\xba\xfe\xca": ("<", True)}
    if magic not in formats:
        cpus = [thin_macho(data, platform, required)]
    else:
        endian, wide = formats[magic]
        count, = unpack(endian + "I", data, 4)
        stride = 32 if wide else 20
        if not 1 <= count <= 8:
            fail("E_NATIVE", "Invalid universal architecture count")
        ranges, cpus = [], []
        for i in range(count):
            entry = unpack(endian + ("IIQQII" if wide else "IIIII"), data, 8 + stride * i)
            cpu, subtype, offset, size, align = entry[:5]
            if (offset < 8 + stride * count or not size or offset + size > len(data) or
                    align > 30 or offset % (1 << align) or
                    any(offset < b and a < offset + size for a, b in ranges)):
                fail("E_NATIVE", "Invalid or overlapping universal slices")
            ranges.append((offset, offset + size))
            actual = thin_macho(data[offset:offset+size], platform, required)
            if actual != cpu or cpu in cpus:
                fail("E_NATIVE", "Duplicate or inconsistent universal CPU")
            cpus.append(cpu)
    if 0x100000C not in cpus or (platform == 2 and cpus != [0x100000C]):
        fail("E_NATIVE", "Native cell requires arm64; device cannot contain simulator/Intel slices")
    return ["arm64" if cpu == 0x100000C else "x86_64" for cpu in cpus]


class AppleValidator:
    """Extend the pinned read_archive, including downloaded existing assets."""
    def __init__(self, tooling, versions=None):
        self.config, _, self.base = tooling
        self.valid_dependencies = self.base.valid_dependencies
        self.checked = {}
        self.versions = dict(VERSIONS if versions is None else versions)

    def read_archive(self, path):
        files = self.base.read_archive(path)
        manifest = self.config.json_object(files["package.json"])
        name = manifest.get("name")
        if name not in self.versions or manifest.get("version") != self.versions[name]:
            fail("E_ARCHIVE", "Unexpected Apple package identity/version")
        dependencies = {} if name.endswith(".core") else {"com.apple.unityplugin.core": self.versions["com.apple.unityplugin.core"]}
        if manifest.get("dependencies", {}) != dependencies or not self.valid_dependencies(dependencies):
            fail("E_ARCHIVE", "Apple dependencies differ from the exact trusted inventory")
        if (digest(files.get("LICENSE.txt", b"")) != LICENSE_HASH or
                manifest.get("license") not in (None, "Apache-2.0")):
            fail("E_ARCHIVE", "Missing or altered pinned Apache-2.0 license")
        cells = []
        core = name.endswith(".core")
        for configuration in ("Debug", "Release"):
            for target, platform in (("iOS", 2), ("iPhoneSimulator", 7), ("macOS", 1)):
                product = "AppleCoreNative" if core else "GameKitWrapper"
                binary = (product + ".framework/" + product)
                if target == "macOS":
                    product = "AppleCoreNativeMac" if core else product
                    binary = product + ".bundle/Contents/MacOS/" + product
                path = f"NativeLibraries~/{configuration}/{target}/{binary}"
                data = files.get(path, b"")
                architectures = native_image(data, platform, SYMBOLS[name])
                cells.append(dict(path=path, bytes=len(data), sha256=digest(data),
                                  platform=target, architectures=architectures,
                                  requiredSymbols=sorted(SYMBOLS[name])))
        self.checked[name] = cells
        return files


def local_inventory(inputdir, plan, producer, evidence):
    folder = Path(inputdir)
    if folder.is_symlink() or not folder.is_dir() or getattr(folder, "is_junction", lambda: False)():
        fail("E_INPUT", "Input directory must be an ordinary directory")
    names = {f"{name}-{version}.tgz" for name, version in plan["versions"].items()}
    actual = {path.name for path in folder.iterdir()}
    if actual not in (names, names | {"archives.json"}):
        fail("E_INPUT", "Input directory must contain exactly the two expected archives (optional archives.json)")
    # Stat every candidate first, before reading any archive content.
    for filename in sorted(names):
        info = (folder / filename).lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= producer.config.MAX_ARCHIVE_BYTES:
            fail("E_BUDGET", "Archive is not a regular file within the compressed budget")
    inventory = []
    source_url = "https://github.com/apple/unityplugins/tree/" + plan["sha"]
    license_url = "https://github.com/apple/unityplugins/blob/" + plan["sha"] + "/LICENSE.txt"
    for name, version in plan["versions"].items():
        data = bounded_read(folder / f"{name}-{version}.tgz", producer.config.MAX_ARCHIVE_BYTES)
        # Digest is deliberately absent from provenance: a regenerated candidate must
        # not force replacement or equality with an existing valid immutable asset.
        provenance = mirror.Provenance(source_url, license_url, ref=plan["tag"], sha=plan["sha"])
        item = mirror.Package(name, version, f"{name} {version}",
            f"Apple Unity plug-ins {plan['tag']}; source {plan['sha']}; Apache-2.0. "
            "Trusted local native candidate. Unity consumer minimum 6000.7.0f1. "
            "Build/import/runtime acceptance is separate from archive validation.",
            lambda data=data: mirror.ReadResult(data, source_url, 200), provenance)
        mirror.validate_package(item, producer.semver)
        info = producer.archive(data, item)
        evidence.append(dict(name=name, version=version, **info,
                             nativeCells=producer.validator.checked[name]))
        inventory.append(item)
    return inventory


def hidden_run(args, **kwargs):
    """All inherited gh invocations stay noninteractive and hidden on Windows."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               GCM_INTERACTIVE="Never", GIT_ASKPASS="", GH_PROMPT_DISABLED="1",
               GH_HOST="github.com")
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(args, env=env, **kwargs)


def trusted_tooling():
    for path, expected in ((Path(mirror.__file__), MIRROR_HASH),
                           (mirror.ROOT / "tooling-pin.json", PIN_HASH)):
        if path.is_symlink() or digest(bounded_read(path, 1024 * 1024)) != expected:
            fail("E_TOOLING_PIN", "Mirror contract or own tooling pin differs from the reviewed bytes")
    # load_tooling calls verify_tooling BEFORE importing any pinned tooling module.
    return mirror.load_tooling(mirror.ROOT / ".riseon-tooling")


def execute(inputdir, planpath, producer, receipt=RECEIPT, summary=SUMMARY):
    preflight = []
    selected = {}
    original_mode = producer.mode
    preparation_error = None
    try:
        plan = plan_from(planpath, producer.config)
        selected.update(plan)
        # Each invocation owns its prepared inventory; module baseline constants
        # remain immutable, including when execute is reused with another plan.
        producer.validator.versions = dict(plan["versions"])
        producer.validator.checked = {}
        if not plan["needed"]:
            producer.mode = "doctor"  # Reconcile a no-op plan without any write.
    except Exception as error:
        preparation_error = error

    def inventory():
        if preparation_error is not None:
            raise preparation_error
        # This function completes both archive validations before returning an iterable.
        return local_inventory(inputdir, selected, producer, preflight)

    try:
        code = mirror.run(inventory, producer, receipt, summary)
    finally:
        producer.mode = original_mode
    result = json.loads(Path(receipt).read_bytes())
    result["appleAdapter"] = dict(repository=REPOSITORY, upstreamSha=selected.get("sha"),
        upstreamTag=selected.get("tag"), versions=selected.get("versions"), needed=selected.get("needed"),
        preflight=preflight, validatedNativeCells=sum(
            len(row["nativeCells"]) for row in preflight),
        acceptance="Archive structure, exact dependencies/license, arm64 platforms and listed public symbols only; no native build, signature, Unity import or runtime proof")
    mirror.save(result, receipt, summary)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputdir")
    parser.add_argument("--plan", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--doctor", action="store_true")
    args = parser.parse_args(argv)
    stage = "load-tooling"
    try:
        tooling = trusted_tooling()
        stage = "create-producer"
        validator = AppleValidator(tooling)
        producer = mirror.Producer((*tooling[:2], validator),
            mirror.GitHub(REPOSITORY, run=hidden_run), mirror.Http())
        producer.mode = "doctor" if args.doctor else "dry-run" if args.dry_run else "publish"
        stage = "verify-and-publish"
        return execute(args.inputdir, args.plan, producer)
    except Exception as error:
        # Do not copy untrusted input bytes/paths or arbitrary exception strings into logs.
        # Never serialize exception messages, environment values or file paths.
        frames = []
        tb = error.__traceback__
        while tb:
            frames.append((Path(tb.tb_frame.f_code.co_filename).name, tb.tb_lineno))
            tb = tb.tb_next
        receipt = dict(schemaVersion=1, partial=True, indexRequest="INDEX_NOT_REQUESTED",
            summary=dict(discovered=0, existing=0, mirrored=0, rejected=0, failed=1, **{"404": 0}),
            packages=[], errors=[dict(code=getattr(error, "code", "E_INPUT"),
                stage=stage, exception=type(error).__name__, frames=frames[-6:],
                message="Apple validation failed. See stage and code locations.")])
        mirror.save(receipt, RECEIPT, SUMMARY)
        print(json.dumps(receipt["errors"][0]), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
