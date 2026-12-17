"""Offline native-stage regressions: python -B tests/test_native.py [-v].

All fixtures/caches stay below this tests directory and are removed at exit.
No Xcode, Git mutation, Unity, network, account or device access.
"""
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_support as n

SHA = 'f' * 40
ARM, INTEL = 0x0100000c, 0x01000007
TEST_EVIDENCE = {}


def macho(platform=2, cpu=ARM, filetype=6, endian='<', subtype=0):
    return struct.pack(endian + 'IIIIIIII', 0xfeedfacf, cpu, subtype, filetype, 1, 24, 0, 0) + struct.pack(endian + 'IIIIII', 0x32, 24, platform, 15 << 16, 27 << 16, 0)


def ar(members, bsd=False):
    result = b'!<arch>\n'
    for name, data in members:
        if bsd:
            encoded = name.encode() + b'\0'
            header_name = '#1/' + str(len(encoded))
            data = encoded + data
        else:
            header_name = name
        header = f'{header_name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n'.encode()
        if len(header) != 60:
            raise ValueError('bad fixture name')
        result += header + data + (b'\n' if len(data) % 2 else b'')
    return result


def fat(slices, wide=False, endian='>'):
    width, magic = (32, 0xcafebabf) if wide else (20, 0xcafebabe)
    pos = 8 + width * len(slices)
    result = struct.pack(endian + 'II', magic, len(slices))
    payload = b''
    for cpu, data in slices:
        fields = (cpu, 0, pos, len(data), 0, 0) if wide else (cpu, 0, pos, len(data), 0)
        result += struct.pack(endian + ('IIQQII' if wide else 'IIIII'), *fields)
        pos += len(data)
        payload += data
    return result + payload


def fixture(src, core='9.2.0', game='10.4.0'):
    for plugin, version in [('Core', core), ('GameKit', game)]:
        root = n.package_root(src, plugin)
        (root / 'Demos' / 'Example').mkdir(parents=True)
        info = dict(name='com.apple.unityplugin.' + plugin.lower(), version=version, unity='2022.3',
                    author={'name': 'Apple, Inc'}, samples=[{'displayName': 'Example', 'path': 'Demos/Example'}])
        if plugin == 'GameKit':
            info['dependencies'] = {'com.apple.unityplugin.core': core}
        n.dump(root / 'package.json', info)
        (root / 'LICENSE.txt').write_text('fixture vendor license\n')
        (root / 'LICENSE.txt.meta').write_text('guid: retained-license\n')
        (root / 'Demos.meta').write_text('guid: remove-sample-root-only\n')
        (root / 'Demos' / 'Example.meta').write_text('guid: retained-sample\n')
        (root / 'Demos' / 'Example' / 'Example.cs').write_text('// fixture\n')
        (root / 'Demos' / 'Example' / 'Example.cs.meta').write_text('guid: retained-code\n')
    for cell in n.cells(src):
        cell['binary'].parent.mkdir(parents=True)
        cell['binary'].write_bytes(macho(n.PLATFORMS[cell['platform']], filetype=8 if cell['platform'] == 'macOS' else 6))
    return src


class NativeBytesTests(unittest.TestCase):
    def test_mixed_cpu_thin_archive_rejected(self):
        data = ar([('arm.o', macho(filetype=1)), ('intel.o', macho(cpu=INTEL, filetype=1))])
        with self.assertRaisesRegex(ValueError, 'Mixed CPU'):
            n.native_records(data)

    def test_thin_endianness_and_actual_platform(self):
        for platform in (1, 2, 7):
            for endian in ('<', '>'):
                row, = n.native_records(macho(platform, endian=endian))
                self.assertEqual((row['platform'], row['arch']), (platform, 'arm64'))

    def test_all_fat_layouts(self):
        for wide in (False, True):
            for endian in ('<', '>'):
                rows = n.native_records(fat([(ARM, macho()), (INTEL, macho(cpu=INTEL))], wide, endian))
                self.assertEqual([r['arch'] for r in rows], ['arm64', 'x86_64'])

    def test_static_duplicate_names_and_bsd_long_names(self):
        for bsd in (False, True):
            data = ar([('__.SYMDEF', b'index'), ('same.o', macho(filetype=1)), ('same.o', macho(filetype=1))], bsd)
            rows = n.native_records(data)
            self.assertEqual(len(rows), 2)
            self.assertNotEqual(rows[0]['member'], rows[1]['member'])
            self.assertTrue(all(r['archived'] for r in rows))

    def test_gnu_long_name_and_symbol_tables(self):
        data = ar([('/', b'index'), ('//', b'a-very-long-member-name.o/\n'), ('/0', macho(filetype=1))])
        row, = n.native_records(data)
        self.assertIn('a-very-long-member-name.o', row['member'])

    def test_fat_static_archive(self):
        data = fat([(ARM, ar([('a.o', macho(filetype=1))])),
                    (INTEL, ar([('a.o', macho(cpu=INTEL, filetype=1))]))])
        self.assertEqual({r['arch'] for r in n.native_records(data)}, {'arm64', 'x86_64'})

    def test_every_member_including_wrong_second_member(self):
        rows = n.native_records(ar([('a.o', macho(2, filetype=1)), ('a.o', macho(7, filetype=1))]))
        self.assertEqual([r['platform'] for r in rows], [2, 7])

    def test_malformed_unknown_empty_and_truncated_rejected(self):
        invalid = [b'!<thin>\n', b'!<arch>\n', b'not MachO!!', macho()[:40],
                   ar([('bad.o', b'BC\xc0\xde' + bytes(64))]),
                   ar([('image', macho())]), ar([('x.o', macho(filetype=1))])[:-1],
                   ar([('x.o', macho(filetype=1))]).replace(b'`\n', b'XX', 1)]
        bad = bytearray(macho())
        struct.pack_into('<I', bad, 36, 4)  # undersized LC_BUILD_VERSION
        invalid.append(bytes(bad))
        for data in invalid:
            with self.subTest(prefix=data[:12]), self.assertRaises(ValueError):
                n.native_records(data)

    def test_fat_cpu_mismatch_overlap_and_duplicate_rejected(self):
        invalid = [fat([(INTEL, macho())]), fat([(ARM, macho()), (ARM, macho())])]
        data = bytearray(fat([(ARM, macho()), (INTEL, macho(cpu=INTEL))]))
        struct.pack_into('>I', data, 8 + 20 + 8, 48)
        invalid.append(bytes(data))
        for data in invalid:
            with self.assertRaises(ValueError):
                n.native_records(data)

    def test_platform_cannot_be_inferred_from_old_minimum_command(self):
        data = bytearray(macho())
        struct.pack_into('<I', data, 32, 0x25)  # LC_VERSION_MIN_IPHONEOS is ambiguous for arm64 simulator.
        with self.assertRaisesRegex(ValueError, 'LC_BUILD_VERSION'):
            n.native_records(bytes(data))


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='_native_', dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.src = fixture(self.base / 'src')
        self.env = patch.dict(os.environ, APPLE_SHA=SHA)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_dynamic_versions_and_exact_dependency(self):
        self.assertEqual(n.metadata(self.src)['Core'][1]['version'], '9.2.0')
        path = n.package_root(self.src, 'GameKit') / 'package.json'
        info = json.loads(path.read_text())
        for dependency in ({'com.apple.unityplugin.core': '^9.2.0'}, {'com.apple.unityplugin.core': '9.1.0'},
                           {'com.apple.unityplugin.core': '9.2.0', 'unexpected': '1.0.0'}):
            info['dependencies'] = dependency
            n.dump(path, info)
            with self.assertRaisesRegex(ValueError, 'exact current Core'):
                n.metadata(self.src)

    def test_invalid_semver_and_output_parent_alias(self):
        path = n.package_root(self.src, 'Core') / 'package.json'
        info = json.loads(path.read_text())
        for version in ('01.2.3', '1.2.3-01', '1.2.3-..', '1.2.3+.', '../../unsafe'):
            info['version'] = version
            n.dump(path, info)
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, 'version'):
                n.metadata(self.src)
        info['version'] = '9.2.0'
        n.dump(path, info)
        output = self.src / '..' / 'normalized-output'
        with patch.object(n, 'verify_source', return_value=SHA):
            receipt = n.pack(self.src, output)
        self.assertEqual(receipt['status'], 'PASS')
        self.assertTrue(all('/../' not in path for path in receipt['adoption'].values()))

    def test_all_twelve_cells_and_wrong_platform_after_good_member(self):
        self.assertEqual(len(n.inspect_payload(self.src)['cells']), 12)
        cell = next(n.cells(self.src))
        cell['binary'].write_bytes(ar([('same.o', macho(2, filetype=1)), ('same.o', macho(7, filetype=1))]))
        with self.assertRaisesRegex(ValueError, 'Wrong executable platform'):
            n.inspect_payload(self.src)

    def test_native_static_and_universal_static_validation(self):
        for cell in n.cells(self.src):
            platform = n.PLATFORMS[cell['platform']]
            cell['binary'].write_bytes(fat([(ARM, ar([('a.o', macho(platform, filetype=1))])),
                                            (INTEL, ar([('a.o', macho(platform, cpu=INTEL, filetype=1))]))]))
        rows = n.inspect_payload(self.src)['cells']
        self.assertEqual(len(rows), 12)
        self.assertTrue(all(c['arches'] == ['arm64', 'x86_64'] for c in rows))

    def test_missing_empty_bare_object_and_intel_only_rejected(self):
        cell = next(n.cells(self.src))
        for data in (b'', macho(cpu=INTEL), macho(filetype=1)):
            cell['binary'].write_bytes(data)
            with self.assertRaises(ValueError):
                n.inspect_payload(self.src)
        cell['binary'].unlink()
        with self.assertRaisesRegex(ValueError, 'Missing'):
            n.inspect_payload(self.src)

    def test_samples_licenses_metadata_and_deterministic_archives(self):
        before = {p.relative_to(self.src).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.src.rglob('*') if p.is_file()}
        with patch.object(n, 'verify_source', return_value=SHA):
            first = n.pack(self.src, self.base / 'one')
            for p in self.src.rglob('*'):
                os.utime(p, (1234567890, 1234567890))
            second = n.pack(self.src, self.base / 'two')
        self.assertEqual([r['sha256'] for r in first['archives']], [r['sha256'] for r in second['archives']])
        TEST_EVIDENCE['determinism'] = dict(synthetic=True,
            first=[{k: r[k] for k in ('filename', 'sha256', 'bytes')} for r in first['archives']],
            second=[{k: r[k] for k in ('filename', 'sha256', 'bytes')} for r in second['archives']],
            changed_input_mtime=True, native_cells=len(first['inspection']['cells']))
        self.assertEqual(len(first['archives']), 2)
        self.assertEqual(first['status'], 'PASS')
        for row in first['archives']:
            raw = (self.base / 'one' / row['filename']).read_bytes()
            self.assertEqual(raw[4:8], bytes(4))  # gzip mtime
            with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as tar:
                members = tar.getmembers()
                self.assertTrue(all(m.isreg() and not m.issym() and not m.islnk() for m in members))
                self.assertTrue(all(m.mtime == 0 and m.uid == 0 and m.gid == 0 for m in members))
                names = [m.name for m in members]
                self.assertEqual(names, sorted(names))
                self.assertIn('package/LICENSE.txt.meta', names)
                self.assertIn('package/Demos~/Example.meta', names)
                self.assertNotIn('package/Demos.meta', names)
                info = json.load(tar.extractfile('package/package.json'))
                self.assertEqual(info['samples'][0]['path'], 'Demos~/Example')
                self.assertEqual(info['unity'], '2022.3')  # Preserve vendor facts; Main owns minimum policy.
                native = [m for m in members if m.name.endswith(('AppleCoreNative', 'AppleCoreNativeMac', 'GameKitWrapper'))]
                self.assertEqual(len(native), 6)
                self.assertTrue(all(m.mode == 0o755 for m in native))
        after = {p.relative_to(self.src).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.src.rglob('*') if p.is_file()}
        self.assertEqual(before, after)
        TEST_EVIDENCE['determinism']['source_bytes_unchanged'] = before == after

    def test_reject_existing_nested_output_and_bad_payload_before_output(self):
        with patch.object(n, 'verify_source', return_value=SHA):
            for output in (self.base, self.src / 'out'):
                with self.assertRaises(ValueError):
                    n.pack(self.src, output)
            next(n.cells(self.src))['binary'].write_bytes(b'not native bytes')
            output = self.base / 'out'
            with self.assertRaises(ValueError):
                n.pack(self.src, output)
            self.assertFalse(output.exists())

    def test_unsafe_paths_and_unsafe_samples(self):
        for value in ('../x', '/x', 'D:/x', 'a\\b', 'a//b', 'a/./b', 'a/../b', 'a\nx', 'NUL.txt', 'a.'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                n.safe_parts(value)
        path = n.package_root(self.src, 'Core') / 'package.json'
        info = json.loads(path.read_text())
        info['samples'][0]['path'] = '../escape'
        n.dump(path, info)
        with self.assertRaises(ValueError):
            n.metadata(self.src)

    def test_remap_collision_is_rejected(self):
        root = n.package_root(self.src, 'Core')
        (root / 'Demos~' / 'Example').mkdir(parents=True)
        (root / 'Demos~' / 'Example' / 'Example.cs').write_text('collision')
        _, info, files = n.metadata(self.src)['Core']
        with self.assertRaisesRegex(ValueError, 'collision'):
            n.stage_entries(info, files)

    def test_remap_cannot_merge_existing_destination(self):
        root = n.package_root(self.src, 'Core')
        (root / 'Demos~').mkdir()
        (root / 'Demos~' / 'Other.txt').write_text('existing different sample')
        _, info, files = n.metadata(self.src)['Core']
        with self.assertRaisesRegex(ValueError, 'collision'):
            n.stage_entries(info, files)

    def test_changed_native_bytes_after_inspection_fail_pack_with_receipt(self):
        original = n.stage_entries
        changed = False
        def mutate(info, files):
            nonlocal changed
            result = original(info, files)
            if not changed:
                next(n.cells(self.src))['binary'].write_bytes(macho(7))
                changed = True
            return result
        output = self.base / 'raced'
        with patch.object(n, 'verify_source', return_value=SHA), patch.object(n, 'stage_entries', side_effect=mutate):
            with self.assertRaisesRegex(ValueError, 'changed after inspection'):
                n.pack(self.src, output)
        receipt = json.loads((output / 'archives.json').read_text())
        self.assertEqual(receipt['status'], 'FAIL')
        self.assertEqual(receipt['archives'], [])

    def test_product_type_must_match_bundle_or_framework(self):
        for cell in (list(n.cells(self.src))[0], list(n.cells(self.src))[2]):
            cell['binary'].write_bytes(macho(n.PLATFORMS[cell['platform']], filetype=8 if cell['platform'] == 'iOS' else 6))
            with self.assertRaisesRegex(ValueError, 'file type'):
                n.inspect_payload(self.src)
            cell['binary'].write_bytes(macho(n.PLATFORMS[cell['platform']], filetype=8 if cell['platform'] == 'macOS' else 6))

    def test_contained_links_flatten_external_and_cycle_rejected(self):
        root = n.package_root(self.src, 'Core')
        link = root / 'LicenseAlias.txt'
        try:
            link.symlink_to('LICENSE.txt')
        except OSError:
            # Windows without symlink permission: exercise resolution with an
            # ordinary fixture alias; do not enable privileges or skip the test.
            link.write_text('alias')
            original = Path.resolve
            def resolution(path, *args, **kwargs):
                if path == link:
                    return original(root / 'LICENSE.txt', *args, **kwargs)
                return original(path, *args, **kwargs)
            with patch.object(Path, 'resolve', resolution):
                self.assertEqual(n.regular_tree(root)['LicenseAlias.txt'], (root / 'LICENSE.txt').resolve())
            def escape(path, *args, **kwargs):
                return self.base if path == link else original(path, *args, **kwargs)
            with patch.object(Path, 'resolve', escape), self.assertRaisesRegex(ValueError, 'escapes'):
                n.regular_tree(root)
            def cycle(path, *args, **kwargs):
                return root if path == link else original(path, *args, **kwargs)
            with patch.object(Path, 'resolve', cycle), self.assertRaisesRegex(ValueError, 'cycle'):
                n.regular_tree(root)
            return
        files = n.regular_tree(root)
        self.assertEqual(files['LicenseAlias.txt'], (root / 'LICENSE.txt').resolve())
        with patch.object(n, 'verify_source', return_value=SHA):
            result = n.pack(self.src, self.base / 'linked')
        with tarfile.open(self.base / 'linked' / result['archives'][0]['filename']) as tar:
            self.assertTrue(tar.getmember('package/LicenseAlias.txt').isreg())
        link.unlink()
        link.symlink_to(self.base)
        with self.assertRaisesRegex(ValueError, 'escapes'):
            n.regular_tree(root)
        link.unlink()
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'cycle'):
            n.regular_tree(root)

    def test_special_entry_rejected(self):
        target = n.package_root(self.src, 'Core') / 'LICENSE.txt'
        original = Path.stat
        def special(path, *args, **kwargs):
            if path == target:
                values = list(original(path, *args, **kwargs))
                values[0] = 0o010600  # FIFO; no actual named pipe, works on Windows.
                return os.stat_result(values)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'stat', special), self.assertRaisesRegex(ValueError, 'Nonregular'):
            n.regular_tree(n.package_root(self.src, 'Core'))


class SourceAndBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='_native_', dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.src = self.base / 'src'
        self.src.mkdir()
        patcher = patch.dict(os.environ, APPLE_SHA=SHA)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_git(self, src, *args):
        if args == ('rev-parse', '--show-toplevel'):
            return str(src).encode()
        if args == ('rev-parse', 'HEAD'):
            return SHA.encode()
        return b''

    def test_full_sha_required_and_head_matches(self):
        for value in ('', 'ffe61740', 'G' * 40, 'F' * 40, SHA + '\n'):
            with patch.dict(os.environ, APPLE_SHA=value), patch.object(n, 'git', side_effect=AssertionError('must not run Git')):
                with self.assertRaisesRegex(ValueError, 'APPLE_SHA'):
                    n.verify_source(self.src)
        with patch.object(n, 'git', side_effect=self.fake_git):
            self.assertEqual(n.verify_source(self.src), SHA)
        def wrong_head(src, *args):
            return b'0' * 40 if args == ('rev-parse', 'HEAD') else self.fake_git(src, *args)
        with patch.object(n, 'git', side_effect=wrong_head), self.assertRaisesRegex(ValueError, 'HEAD'):
            n.verify_source(self.src)

    def test_tracked_and_staged_changes_and_untracked_source_rejected(self):
        for changed in ('diff', 'cached', 'untracked'):
            def fake(src, *args):
                if changed in ('diff', 'cached') and args[0] == 'diff' and (('--cached' in args) == (changed == 'cached')):
                    raise ValueError('dirty source')
                if args[0] == 'ls-files' and changed == 'untracked':
                    return b'evil.py\0'
                return self.fake_git(src, *args)
            with patch.object(n, 'git', side_effect=fake), self.assertRaises(ValueError):
                n.verify_source(self.src)

    def test_only_expected_untracked_native_outputs_allowed_after_build(self):
        name = (n.package_root(self.src, 'Core') / 'NativeLibraries~' / 'Debug' / 'iOS' / 'file').relative_to(self.src).as_posix()
        def fake(src, *args):
            return name.encode() + b'\0' if args[0] == 'ls-files' else self.fake_git(src, *args)
        with patch.object(n, 'git', side_effect=fake):
            n.verify_source(self.src)
            with self.assertRaisesRegex(ValueError, 'untracked'):
                n.verify_source(self.src, pristine=True)

    def test_build_matrix_and_no_provisioning_or_credentials(self):
        matrix = list(n.cells(self.src))
        self.assertEqual(len(matrix), 12)
        self.assertEqual(len({n.cell_id(c) for c in matrix}), 12)
        self.assertEqual(matrix[0]['scheme'], 'AppleCoreNative - iOS - Debug')
        self.assertEqual(matrix[1]['scheme'], 'AppleCoreNative - iOS - Debug')
        for cell in matrix:
            args = n.build_command(self.src, self.base / 'work', cell)
            self.assertIn('CODE_SIGNING_ALLOWED=NO', args)
            self.assertIn('ARCHS=arm64', args)
            self.assertNotIn('-allowProvisioningUpdates', args)
            self.assertEqual(args[-2:], ['clean', 'build'])
            signed = n.build_command(self.src, self.base / 'work', cell, adhoc=True)
            self.assertIn('CODE_SIGN_IDENTITY=-' if cell['platform'] == 'macOS' else 'CODE_SIGNING_ALLOWED=NO', signed)

    def test_build_failure_retains_red_receipt_logs_and_removes_cache(self):
        # Exercise real orchestration with controlled subprocess results, no Mac tools.
        for cell in n.cells(self.src):
            project = self.src / 'plug-ins' / ('Apple.' + cell['plugin']) / 'Native' / (cell['project'] + '.xcodeproj')
            schemes = project / 'xcshareddata' / 'xcschemes'
            schemes.mkdir(parents=True, exist_ok=True)
            (project / 'project.pbxproj').write_text('// fixture')
            (schemes / (cell['scheme'] + '.xcscheme')).write_text('<Scheme><ActionContent scriptText="copy_native_libraries.sh" /></Scheme>')
        work = self.base / 'work'
        def fake_run(args, **kwargs):
            if args == ['xcodebuild', '-version']:
                return subprocess.CompletedProcess(args, 0, b'Xcode 27.0\nBuild version 1\n')
            if args[-2:] == ['clean', 'build']:
                (work / 'DerivedData').mkdir()
                (work / 'DerivedData' / 'cache').write_text('generated')
                kwargs['stdout'].write(b'controlled native compiler failure\n')
                return subprocess.CompletedProcess(args, 65)
            return subprocess.CompletedProcess(args, 0, b'fixture SDK\n')
        with patch.object(n.sys, 'platform', 'darwin'), patch.dict(os.environ, DEVELOPER_DIR=str(self.base), APPLE_ADHOC_SIGN='0'), \
             patch.object(n, 'verify_source', return_value=SHA), patch.object(n, 'metadata', return_value={}), patch.object(n, 'run', side_effect=fake_run):
            with self.assertRaisesRegex(ValueError, 'Native build failed'):
                n.build(self.src, work)
        receipt = json.loads((work / 'native-build.json').read_text())
        self.assertEqual(receipt['status'], 'FAIL')
        self.assertEqual(receipt['cells'][0]['exit_code'], 65)
        self.assertTrue(receipt['derived_data_removed'])
        self.assertIn('controlled', (work / 'logs' / receipt['cells'][0]['log']).read_text())

    def test_build_success_executes_twelve_cells_and_retains_inspection(self):
        fixture(self.src)
        self.prepare_projects()
        work = self.base / 'work'
        commands = []
        def fake_run(args, **kwargs):
            commands.append(args)
            if args == ['xcodebuild', '-version']:
                return subprocess.CompletedProcess(args, 0, b'Xcode 28.1\nBuild version future\n')
            return subprocess.CompletedProcess(args, 0, b'fixture SDK\n')
        with patch.object(n.sys, 'platform', 'darwin'), patch.dict(os.environ, DEVELOPER_DIR=str(self.base), APPLE_ADHOC_SIGN='0'), \
             patch.object(n, 'verify_source', return_value=SHA), patch.object(n, 'run', side_effect=fake_run):
            receipt = n.build(self.src, work)
        self.assertEqual(receipt['status'], 'PASS')
        self.assertEqual(len(receipt['cells']), 12)
        self.assertTrue(all(c['exit_code'] == 0 for c in receipt['cells']))
        self.assertEqual(len(json.loads((work / 'native-inspection.json').read_text())['cells']), 12)
        self.assertEqual(len([c for c in commands if c[-2:] == ['clean', 'build']]), 12)

    def prepare_projects(self):
        for cell in n.cells(self.src):
            project = self.src / 'plug-ins' / ('Apple.' + cell['plugin']) / 'Native' / (cell['project'] + '.xcodeproj')
            schemes = project / 'xcshareddata' / 'xcschemes'
            schemes.mkdir(parents=True, exist_ok=True)
            (project / 'project.pbxproj').write_text('// fixture')
            (schemes / (cell['scheme'] + '.xcscheme')).write_text('<Scheme><ActionContent scriptText="copy_native_libraries.sh" /></Scheme>')

    def test_xcode_older_than_27_is_red_before_build(self):
        self.prepare_projects()
        work = self.base / 'old-xcode'
        result = subprocess.CompletedProcess([], 0, b'Xcode 26.3\nBuild version old\n')
        with patch.object(n.sys, 'platform', 'darwin'), patch.dict(os.environ, DEVELOPER_DIR=str(self.base), APPLE_ADHOC_SIGN='0'), \
             patch.object(n, 'verify_source', return_value=SHA), patch.object(n, 'metadata', return_value={}), patch.object(n, 'run', return_value=result):
            with self.assertRaisesRegex(ValueError, 'Xcode 27'):
                n.build(self.src, work)
        receipt = json.loads((work / 'native-build.json').read_text())
        self.assertEqual((receipt['status'], receipt['cells']), ('FAIL', []))


if __name__ == '__main__':
    unittest.main()
