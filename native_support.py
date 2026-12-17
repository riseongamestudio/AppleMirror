"""AppleMirror native stage. Python 3.9+, standard library only.

No execution of package code during inspect/pack. LC_BUILD_VERSION is read from
the actual Mach-O bytes, never inferred from a directory or file(1) description.
"""
import argparse
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET

PLUGINS = ('Core', 'GameKit')
CONFIGS = ('Debug', 'Release')
PLATFORMS = {'iOS': 2, 'iPhoneSimulator': 7, 'macOS': 1}
ARCHES = {0x0100000c: 'arm64', 0x01000007: 'x86_64'}
MAX_BINARY = 512 * 1024 * 1024
SEMVER = re.compile(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)'
                    r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
                    r'(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def run(args, **kwargs):
    env = os.environ.copy()
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='Never')
    if os.name == 'nt':
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    timeout = kwargs.pop('timeout', 600)
    if os.name == 'posix':
        kwargs['start_new_session'] = True
    with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, **kwargs) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            if os.name == 'posix':
                # This process group was created above; never stop by process name.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.communicate()
            raise
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def git(src, *args):
    result = run(['git', '-c', 'core.fsmonitor=false', '-C', str(src), *args],
                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    require(result.returncode == 0, 'Git source validation failed: ' + ' '.join(args))
    return result.stdout


def package_root(src, plugin):
    return src / 'plug-ins' / ('Apple.' + plugin) / ('Apple.' + plugin + '_Unity') / 'Assets' / ('Apple.' + plugin)


def verify_source(src, pristine=False):
    expected = os.environ.get('APPLE_SHA', '')
    require(re.fullmatch('[0-9a-f]{40}', expected) is not None,
            'APPLE_SHA must be the expected full lowercase 40-character source commit')
    require(src.is_dir(), 'SRC must be an existing Git checkout')
    top = Path(os.fsdecode(git(src, 'rev-parse', '--show-toplevel')).strip()).resolve()
    require(top == src, 'SRC must be the checkout root')
    require(git(src, 'rev-parse', 'HEAD').decode().strip() == expected, 'APPLE_SHA does not match HEAD')
    git(src, 'diff', '--quiet', '--no-ext-diff', '--no-textconv')
    git(src, 'diff', '--cached', '--quiet', '--no-ext-diff', '--no-textconv')
    allowed = [str((package_root(src, p) / 'NativeLibraries~').relative_to(src)).replace('\\', '/') + '/' for p in PLUGINS]
    for raw in git(src, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0'):
        if raw:
            name = os.fsdecode(raw).replace('\\', '/')
            require(not pristine and any(name.startswith(a) for a in allowed),
                    'Unexpected untracked source entry: ' + name)
    if pristine:
        for p in PLUGINS:
            require(not os.path.lexists(package_root(src, p) / 'NativeLibraries~'),
                    'NativeLibraries~ already exists; use a new disposable checkout')
    return expected


def safe_parts(value):
    require(isinstance(value, str) and value and '\\' not in value and not re.search(r'[<>:"|?*]', value)
            and not any(ord(c) < 32 or ord(c) == 127 for c in value), 'Unsafe package path')
    parts = value.split('/')
    require(all(p not in ('', '.', '..') and not p.endswith((' ', '.')) for p in parts),
            'Unsafe package path: ' + value)
    require(all(not re.fullmatch(r'(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', p) for p in parts),
            'Windows reserved package path: ' + value)
    return tuple(parts)


def inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def regular_tree(root):
    """Flatten only contained symlinks; never emit links or special entries.

    Framework aliases are ordinary intra-package links on macOS. Their targets
    are duplicated as regular files, with cycles/external targets rejected.
    """
    root = root.resolve(strict=True)
    files = {}
    seen = set()

    def walk(path, rel, ancestors):
        if rel:
            safe_parts(rel)
            folded = rel.casefold()
            require(folded not in seen, 'Case-colliding package paths: ' + rel)
            seen.add(folded)
        resolved = path.resolve(strict=True)
        require(inside(resolved, root), 'Package symlink escapes root: ' + rel)
        mode = resolved.stat().st_mode
        if stat.S_ISDIR(mode):
            require(resolved not in ancestors, 'Package symlink directory cycle: ' + rel)
            for child in sorted(resolved.iterdir(), key=lambda p: p.name):
                walk(child, '/'.join(x for x in (rel, child.name) if x), ancestors + (resolved,))
        else:
            require(stat.S_ISREG(mode), 'Nonregular package entry: ' + rel)
            files[rel] = resolved
    walk(root, '', ())
    return files


def metadata(src):
    result = {}
    for plugin in PLUGINS:
        root = package_root(src, plugin)
        require(root.is_dir() and not root.is_symlink(), 'Missing/linked package root: ' + plugin)
        require(inside(root.resolve(), src), 'Package root escapes SRC')
        files = regular_tree(root)
        require('package.json' in files and files['package.json'].stat().st_size < 1024 * 1024,
                'Missing/oversized package.json: ' + plugin)
        info = json.loads(files['package.json'].read_text(encoding='utf-8'))
        require(info['name'] == 'com.apple.unityplugin.' + plugin.lower(), 'Unexpected package ID')
        version = info['version']
        match = SEMVER.fullmatch(version) if isinstance(version, str) else None
        require(match and all(not (part.isdigit() and len(part) > 1 and part[0] == '0')
                              for part in (match[1] or '').split('.')), 'Invalid package version')
        require('LICENSE.txt' in files and files['LICENSE.txt'].stat().st_size > 0, 'Missing package license')
        require(isinstance(info.get('samples', []), list), 'Invalid samples metadata')
        for sample in info.get('samples', []):
            parts = safe_parts(sample['path'])
            prefix = '/'.join(parts) + '/'
            require(any(k.startswith(prefix) for k in files), 'Declared sample is missing: ' + sample['path'])
        result[plugin] = (root, info, files)
    core = result['Core'][1]
    require(core.get('dependencies', {}) == {}, 'Core must have no external dependencies')
    require(result['GameKit'][1].get('dependencies') == {core['name']: core['version']},
            'GameKit must depend on the exact current Core version, with no additional dependencies')
    return result


def cells(src):
    for plugin in PLUGINS:
        project = 'AppleCoreNative' if plugin == 'Core' else 'GameKitWrapper'
        for config in CONFIGS:
            for platform in PLATFORMS:
                product = 'AppleCoreNativeMac' if plugin == 'Core' and platform == 'macOS' else project
                suffix = '.bundle' if platform == 'macOS' else '.framework'
                base = package_root(src, plugin) / 'NativeLibraries~' / config / platform / (product + suffix)
                binary = base / 'Contents' / 'MacOS' / product if platform == 'macOS' else base / product
                scheme = ('AppleCoreNative - ' if plugin == 'Core' else '') + ('macOS' if platform == 'macOS' else 'iOS') + ' - ' + config
                yield dict(plugin=plugin, configuration=config, platform=platform, project=project,
                           scheme=scheme, binary=binary, bundle=base,
                           destination='generic/platform=' + {'iOS': 'iOS', 'iPhoneSimulator': 'iOS Simulator', 'macOS': 'macOS'}[platform])


def native_records(data, label='binary', depth=0):
    """Read Mach-O thin/fat and BSD/GNU ar. Unknown non-index members fail closed.

    Duplicate ar names are visited by position (not extracted by name). BSD #1/N
    names, symbol tables and GNU // long names are understood. Thin archives,
    bitcode and missing LC_BUILD_VERSION fail rather than guessing a platform.
    """
    require(depth < 8, 'Excessive native nesting')
    require(len(data) >= 8, 'Truncated native file: ' + label)
    if data[:8] == b'!<arch>\n':
        result, pos, longnames = [], 8, b''
        while pos < len(data):
            require(pos + 60 <= len(data), 'Truncated ar header: ' + label)
            header = data[pos:pos + 60]
            require(header[58:60] == b'`\n', 'Invalid ar member header')
            try:
                size = int(header[48:58].decode('ascii').strip())
            except (ValueError, UnicodeError):
                raise ValueError('Invalid ar member size') from None
            require(size >= 0 and pos + 60 + size <= len(data), 'Truncated ar member')
            body = data[pos + 60:pos + 60 + size]
            name = header[:16].decode('ascii').strip()
            if name.startswith('#1/'):
                n = int(name[3:])
                require(0 < n <= len(body), 'Invalid BSD ar long name')
                name = body[:n].rstrip(b'\0').decode('utf-8')
                body = body[n:]
            elif name.startswith('/') and name[1:].isdigit():
                offset = int(name[1:])
                require(offset < len(longnames), 'Invalid GNU ar long name')
                end = longnames.find(b'/\n', offset)
                require(end >= offset, 'Unterminated GNU ar long name')
                name = longnames[offset:end].decode('utf-8')
            if name not in ('/', '//', '/SYM64/'):
                name = name.rstrip('/')
            if name == '//':
                longnames = body
            elif name in ('/', '/SYM64/', '__.SYMDEF', '__.SYMDEF SORTED', '__.SYMDEF_64', '__.SYMDEF_64 SORTED'):
                pass
            else:
                result.extend(native_records(body, label + ':' + str(pos) + ':' + name, depth + 1))
            pos += 60 + size
            if size % 2:
                require(pos < len(data) and data[pos:pos + 1] == b'\n', 'Missing ar alignment byte')
                pos += 1
        require(result, 'Empty static archive: ' + label)
        require(all(r['filetype'] == 1 for r in result), 'Static archive member is not MH_OBJECT')
        require(len({r['cpu'] for r in result}) == 1, 'Mixed CPU types in a thin static archive')
        for record in result:
            record['archived'] = True
        return result
    magic = data[:4]
    if magic in (b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca', b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca'):
        endian = '>' if magic[:1] == b'\xca' else '<'
        wide = magic in (b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca')
        count = struct.unpack_from(endian + 'I', data, 4)[0]
        width = 32 if wide else 20
        require(0 < count <= 32 and 8 + count * width <= len(data), 'Invalid fat header')
        result, ranges, cpus = [], [], set()
        for i in range(count):
            fields = struct.unpack_from(endian + ('IIQQII' if wide else 'IIIII'), data, 8 + i * width)
            cpu, subtype, offset, size, align = fields[:5]
            require(cpu not in cpus, 'Duplicate fat architecture')
            cpus.add(cpu)
            require(align <= 30 and offset % (1 << align) == 0, 'Invalid fat alignment')
            require(size > 0 and offset >= 8 + count * width and offset + size <= len(data), 'Invalid fat slice')
            require(all(offset + size <= a or offset >= b for a, b in ranges), 'Overlapping fat slices')
            ranges.append((offset, offset + size))
            records = native_records(data[offset:offset + size], label + ':fat' + str(i), depth + 1)
            require(all(r['cpu'] == cpu and r['subtype'] == subtype for r in records), 'Fat header/member CPU mismatch')
            result.extend(records)
        return result
    require(magic in (b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xce\xfa\xed\xfe', b'\xfe\xed\xfa\xce'),
            'Unsupported native/member format: ' + label)
    endian = '<' if magic[0] in (0xcf, 0xce) else '>'
    wide = magic in (b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf')
    hsize = 32 if wide else 28
    require(len(data) >= hsize, 'Truncated Mach-O header')
    cpu, subtype, filetype, ncmds, sizeofcmds = struct.unpack_from(endian + 'IIIII', data, 4)
    require(cpu in ARCHES, 'Unsupported native CPU: ' + hex(cpu))
    require(wide, '64-bit CPU requires a 64-bit Mach-O header')
    require(0 < ncmds <= 65536 and hsize + sizeofcmds <= len(data), 'Invalid Mach-O commands')
    pos, platforms = hsize, []
    for _ in range(ncmds):
        require(pos + 8 <= hsize + sizeofcmds, 'Truncated load command')
        cmd, size = struct.unpack_from(endian + 'II', data, pos)
        require(size >= 8 and size % 4 == 0 and pos + size <= hsize + sizeofcmds, 'Invalid load command size')
        if cmd == 0x32:  # LC_BUILD_VERSION
            require(size >= 24, 'Truncated LC_BUILD_VERSION')
            platform, minos, sdk, ntools = struct.unpack_from(endian + 'IIII', data, pos + 8)
            require(size == 24 + ntools * 8, 'Invalid LC_BUILD_VERSION tool list')
            platforms.append(dict(platform=platform, minos=minos, sdk=sdk))
        pos += size
    require(pos == hsize + sizeofcmds and len(platforms) == 1, 'Need exactly one LC_BUILD_VERSION per Mach-O member')
    return [dict(member=label, cpu=cpu, subtype=subtype, arch=ARCHES[cpu], filetype=filetype, **platforms[0])]


def inspect_payload(src):
    packages = metadata(src)
    result = []
    for cell in cells(src):
        binary = cell['binary']
        require(binary.is_file() and 0 < binary.stat().st_size <= MAX_BINARY, 'Missing/oversized executable: ' + str(binary))
        require(inside(binary.resolve(strict=True), packages[cell['plugin']][0].resolve()), 'Executable escapes package')
        payload = binary.read_bytes()
        records = native_records(payload)
        require(all(r['platform'] == PLATFORMS[cell['platform']] for r in records), 'Wrong executable platform: ' + str(binary))
        require('arm64' in {r['arch'] for r in records}, 'arm64 executable slice required: ' + str(binary))
        # A native bundle/framework is either its linked image, or an ar of MH_OBJECTs.
        expected_type = 8 if cell['platform'] == 'macOS' else 6
        require(all(r['filetype'] in (1, expected_type) for r in records), 'Unexpected Mach-O file type')
        require(all(r['filetype'] != 1 or r.get('archived') for r in records),
                'Bare object file is not a built product')
        row = {k: v for k, v in cell.items() if k not in ('binary', 'bundle')}
        row.update(path=binary.relative_to(src).as_posix(), bytes=len(payload), sha256=sha256(payload),
                   arches=sorted({r['arch'] for r in records}), members=records, status='PASS')
        result.append(row)
    return dict(source_sha=os.environ['APPLE_SHA'], minimum_consumer_unity='6000.7.0f1',
                cells=result, packages={v[1]['name']: v[1]['version'] for v in packages.values()},
                acceptance='bytes/platform/arm64 only; no load, link, Unity or device execution')


def new_output(src, output):
    require(not os.path.lexists(output), 'Output must be new: ' + str(output))
    require(not inside(output.resolve(), src), 'Output must be outside SRC')
    require(output.parent.is_dir(), 'Output parent must already exist')


def stage_entries(info, files):
    info = copy.deepcopy(info)
    demos = set()
    for sample in info.get('samples', []):
        parts = list(safe_parts(sample['path']))
        if 'Demos' in parts:
            i = parts.index('Demos')
            demos.add(tuple(parts[:i + 1]))
            parts[i] = 'Demos~'
            sample['path'] = '/'.join(parts)
    entries, folded = {}, set()
    for d in demos:
        target = '/'.join(d[:-1] + ('Demos~',))
        require(not any(k == target or k.startswith(target + '/') for k in files),
                'Sample remap collision: ' + target)
    for name, path in sorted(files.items()):
        parts = tuple(name.split('/'))
        if any(parts == d[:-1] + ('Demos.meta',) for d in demos):
            continue  # Same sample-root .meta removal as the vendor packer.
        for d in sorted(demos):
            if parts[:len(d)] == d:
                parts = d[:-1] + ('Demos~',) + parts[len(d):]
                break
        name = '/'.join(parts)
        safe_parts(name)
        require(name.casefold() not in folded, 'Sample remap collision: ' + name)
        folded.add(name.casefold())
        entries[name] = (path, None)
    if demos:
        entries['package.json'] = (None, (json.dumps(info, indent=4, ensure_ascii=False) + '\n').encode('utf-8'))
    return info, entries


def pack(src, output):
    verify_source(src)
    new_output(src, output)
    output = output.resolve()
    inspection = inspect_payload(src)  # Revalidate bytes; no receipt trust or external tools.
    prepared = []
    executables = {c['binary'].relative_to(package_root(src, c['plugin'])).as_posix() for c in cells(src)}
    native_hashes = {}
    for cell in inspection['cells']:
        relative = Path(cell['path']).relative_to(package_root(src, cell['plugin']).relative_to(src)).as_posix()
        native_hashes[('com.apple.unityplugin.' + cell['plugin'].lower(), relative)] = cell['sha256']
    for root, info, files in metadata(src).values():
        modified, entries = stage_entries(info, files)
        for rel in entries:
            tarfile.TarInfo('package/' + rel).tobuf(format=tarfile.USTAR_FORMAT)
        prepared.append((modified, entries))
    output.mkdir()
    receipt = dict(status='RUNNING', source_sha=os.environ['APPLE_SHA'], archives=[], inspection=inspection)
    try:
        for info, entries in prepared:
            name = info['name'] + '-' + info['version'] + '.tgz'
            target = output / name
            members = []
            with target.open('xb') as raw:
                with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0, compresslevel=9) as zipped:
                    with tarfile.open(fileobj=zipped, mode='w|', format=tarfile.USTAR_FORMAT) as tar:
                        for rel, (path, override) in sorted(entries.items()):
                            data = override if override is not None else path.read_bytes()
                            expected_native_hash = native_hashes.get((info['name'], rel))
                            require(expected_native_hash is None or sha256(data) == expected_native_hash,
                                    'Native bytes changed after inspection: ' + rel)
                            member = tarfile.TarInfo('package/' + rel)
                            member.size = len(data)
                            # Uniform modes avoid checkout/platform umask dependence.
                            member.mode, member.mtime = (0o755 if rel in executables else 0o644), 0
                            member.uid = member.gid = 0
                            member.uname = member.gname = ''
                            tar.addfile(member, io.BytesIO(data))
                            members.append(dict(path=member.name, sha256=sha256(data), bytes=len(data)))
            receipt['archives'].append(dict(filename=name, sha256=sha256(target.read_bytes()),
                                            bytes=target.stat().st_size, members=members))
        # Re-open the final archives: exactly regular package/ members, no links.
        for item in receipt['archives']:
            with tarfile.open(output / item['filename'], 'r:gz') as tar:
                actual = tar.getmembers()
                require([m.name for m in actual] == [m['path'] for m in item['members']], 'Archive member mismatch')
                for member, expected in zip(actual, item['members']):
                    require(member.isreg() and sha256(tar.extractfile(member).read()) == expected['sha256'],
                            'Archive bytes/type mismatch')
        verify_source(src)
        receipt['status'] = 'PASS'
        receipt['adoption'] = {i['name']: 'file:' + (output / (i['name'] + '-' + i['version'] + '.tgz')).as_posix() for i, _ in prepared}
        return receipt
    except Exception as error:
        receipt.update(status='FAIL', error=str(error))
        raise
    finally:
        dump(output / 'archives.json', receipt)


def build_command(src, work, cell, adhoc=False):
    native = src / 'plug-ins' / ('Apple.' + cell['plugin']) / 'Native'
    args = ['xcodebuild', '-project', str(native / (cell['project'] + '.xcodeproj')),
            '-scheme', cell['scheme'], '-configuration', cell['configuration'],
            '-destination', cell['destination'], '-derivedDataPath', str(work / 'DerivedData' / cell_id(cell)),
            'ONLY_ACTIVE_ARCH=NO', 'ARCHS=arm64', 'DEVELOPMENT_TEAM=', 'PROVISIONING_PROFILE_SPECIFIER=']
    if adhoc and cell['platform'] == 'macOS':
        args += ['CODE_SIGNING_ALLOWED=YES', 'CODE_SIGNING_REQUIRED=YES', 'CODE_SIGN_STYLE=Manual',
                 'CODE_SIGN_IDENTITY=-', 'OTHER_CODE_SIGN_FLAGS=--timestamp=none']
    else:
        args += ['CODE_SIGNING_ALLOWED=NO', 'CODE_SIGNING_REQUIRED=NO', 'CODE_SIGN_IDENTITY=']
    return args + ['clean', 'build']


def cell_id(cell):
    return '-'.join(cell[k] for k in ('plugin', 'configuration', 'platform'))


def build(src, work):
    require(sys.platform == 'darwin', 'Native compilation requires macOS with full Xcode 27 or newer')
    verify_source(src, pristine=True)
    new_output(src, work)
    work = work.resolve()
    metadata(src)
    require(os.environ.get('DEVELOPER_DIR') and Path(os.environ['DEVELOPER_DIR']).is_dir(),
            'Set process-local DEVELOPER_DIR to an installed full Xcode')
    adhoc_value = os.environ.get('APPLE_ADHOC_SIGN', '0')
    require(adhoc_value in ('0', '1'), 'APPLE_ADHOC_SIGN must be 0 or 1')
    matrix = list(cells(src))
    for cell in matrix:
        project = src / 'plug-ins' / ('Apple.' + cell['plugin']) / 'Native' / (cell['project'] + '.xcodeproj')
        scheme = project / 'xcshareddata' / 'xcschemes' / (cell['scheme'] + '.xcscheme')
        tree = ET.parse(scheme)
        scripts = [s.get('scriptText', '') for s in tree.iter('ActionContent')]
        require(any('copy_native_libraries.sh' in s for s in scripts), 'Missing upstream native copy post-action')
        require((project / 'project.pbxproj').is_file(), 'Missing Xcode project')
    work.mkdir()
    (work / 'logs').mkdir()
    receipt = dict(status='RUNNING', source_sha=os.environ['APPLE_SHA'], cells=[], adhoc_mac=adhoc_value == '1')
    try:
        for name, args in [('xcode-version', ['xcodebuild', '-version']), ('sdks', ['xcodebuild', '-showsdks'])]:
            result = run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            (work / 'logs' / (name + '.txt')).write_bytes(result.stdout)
            require(result.returncode == 0, 'Xcode preflight failed: ' + name)
            if name == 'xcode-version':
                match = re.search(rb'^Xcode ([0-9]+)(?:\.|\s)', result.stdout)
                require(match and int(match[1]) >= 27, 'Xcode 27 or newer is required')
        for sdk in ('iphoneos', 'iphonesimulator', 'macosx'):
            result = run(['xcrun', '--sdk', sdk, '--show-sdk-path'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            (work / 'logs' / (sdk + '.txt')).write_bytes(result.stdout)
            require(result.returncode == 0, 'Missing required SDK: ' + sdk)
        for cell in matrix:
            command = build_command(src, work, cell, adhoc_value == '1')
            log = work / 'logs' / (cell_id(cell) + '.log')
            row = dict(id=cell_id(cell), command=command, exit_code=None, log=log.name)
            receipt['cells'].append(row)
            dump(work / 'native-build.json', receipt)
            with log.open('xb') as stream:
                result = run(command, cwd=src / 'plug-ins' / ('Apple.' + cell['plugin']) / 'Native',
                             stdout=stream, stderr=subprocess.STDOUT, timeout=1800)
            row['exit_code'] = result.returncode
            dump(work / 'native-build.json', receipt)
            require(result.returncode == 0, 'Native build failed: ' + cell_id(cell) + '; retain ' + str(log))
            require(cell['binary'].is_file(), 'Xcode post-action did not produce: ' + str(cell['binary']))
        verify_source(src)
        dump(work / 'native-inspection.json', inspect_payload(src))
        receipt['status'] = 'PASS'
        return receipt
    except Exception as error:
        receipt.update(status='FAIL', error=str(error))
        raise
    finally:
        # Only the cache owned by this newly-created WORK; logs/receipts/products remain.
        cache = work / 'DerivedData'
        require(inside(cache.resolve(), work) and not cache.is_symlink(), 'Unsafe owned cache path')
        if cache.exists():
            shutil.rmtree(cache)
        receipt['derived_data_removed'] = not cache.exists()
        dump(work / 'native-build.json', receipt)


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('build', 'inspect', 'pack'):
        p = sub.add_parser(command)
        p.add_argument('src', type=Path)
        if command != 'inspect':
            p.add_argument('output', type=Path)
    args = parser.parse_args(argv)
    try:
        src = args.src.resolve(strict=True)
        if args.command == 'inspect':
            verify_source(src)
            receipt = inspect_payload(src)
            verify_source(src)
        elif args.command == 'pack':
            receipt = pack(src, args.output.absolute())
        else:
            receipt = build(src, args.output.absolute())
        print(json.dumps(receipt, sort_keys=True))
        return 0
    except (ValueError, KeyError, TypeError, OSError, struct.error, ET.ParseError, subprocess.SubprocessError) as error:
        print(json.dumps(dict(status='FAIL', stage=args.command, error=str(error))), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    raise SystemExit(cli())
