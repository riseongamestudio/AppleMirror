"""Offline adversarial adapter tests. All native images are inert synthetic data."""
from contextlib import redirect_stderr
import copy
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import apple_publish as app
import mirror

TOOLING = None
LICENSE = None


def setUpModule():
    global TOOLING, LICENSE
    previous_path = sys.path.copy()
    TOOLING = app.trusted_tooling()
    def restore_tooling_imports():
        # The shared producer refuses an already imported tooling package.
        # Release just this module's private, verified imports for the next suite.
        sys.path[:] = previous_path
        for name in tuple(sys.modules):
            if name == "riseon" or name.startswith("riseon."):
                del sys.modules[name]
    unittest.addModuleCleanup(restore_tooling_imports)
    LICENSE = (Path(__file__).resolve().parent/'fixtures/LICENSE.apple-unityplugins.txt').read_bytes()
    assert app.digest(LICENSE) == app.LICENSE_HASH


def macho(platform, symbols, cpu=0x100000C, kind=6):
    strings = b'\0'
    rows = []
    for symbol in sorted(symbols):
        rows.append(struct.pack('<IBBHQ', len(strings), 0x0F, 1, 0, 1))
        strings += ('_'+symbol).encode()+b'\0'
    commands = struct.pack('<6I', 0x32, 24, platform, 0x120000, 0x1B0000, 0)
    commands += struct.pack('<6I', 2, 24, 80, len(rows), 80+len(rows)*16, len(strings))
    return struct.pack('<8I', 0xFEEDFACF, cpu, 0, kind, 2, len(commands), 0, 0)+commands+b''.join(rows)+strings


def fat(images, wide=False):
    offset = 8 + len(images)*(32 if wide else 20)
    header = struct.pack('>2I', 0xCAFEBABF if wide else 0xCAFEBABE, len(images))
    payload = b''
    for cpu, data in images:
        header += struct.pack('>IIQQII' if wide else '>IIIII', cpu, 0, offset, len(data), 0, *([0] if wide else []))
        offset += len(data)
        payload += data
    return header+payload


def package_files(name, versions=None):
    versions = app.VERSIONS if versions is None else versions
    core = name.endswith('.core')
    manifest = dict(name=name, version=versions[name], unity='2022.3')
    if not core:
        manifest['dependencies'] = {'com.apple.unityplugin.core':versions['com.apple.unityplugin.core']}
    files = {'package.json': json.dumps(manifest).encode(), 'LICENSE.txt': LICENSE,
             'Runtime/Inert.cs':b'// Synthetic offline fixture only.\n'}
    for configuration in ('Debug','Release'):
        for target, platform in (('iOS',2),('iPhoneSimulator',7),('macOS',1)):
            product = 'AppleCoreNative' if core else 'GameKitWrapper'
            binary = product+'.framework/'+product
            if target == 'macOS':
                product = 'AppleCoreNativeMac' if core else product
                binary = product+'.bundle/Contents/MacOS/'+product
            files[f'NativeLibraries~/{configuration}/{target}/{binary}'] = macho(platform, app.SYMBOLS[name], kind=8 if target=='macOS' else 6)
    return files


def archive(files, extra=None):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode='w:') as output:
        for name, data in files.items():
            info = tarfile.TarInfo('package/'+name)
            info.size = len(data)
            output.addfile(info, io.BytesIO(data))
        if extra:
            info = tarfile.TarInfo(extra[0]); info.type = extra[1]; info.linkname = extra[2]
            output.addfile(info)
    return gzip.compress(result.getvalue(), mtime=0)


class MemoryGitHub:
    repository = app.REPOSITORY

    def __init__(self):
        self.releases, self.blobs, self.writes, self.reads = {}, {}, [], []

    def release(self, version):
        self.reads.append(version)
        return self.releases.get(version)

    def create(self, package):
        self.writes.append(('create',package.version))
        self.releases[package.version] = dict(id=len(self.releases)+1, tag_name=package.version, draft=False, assets=[])

    def upload(self, version, path):
        self.writes.append(('upload',version,path.name))
        data = path.read_bytes()
        url = f'https://github.com/{self.repository}/releases/download/{version}/{path.name}'
        self.blobs[url] = data
        self.releases[version]['assets'].append(dict(id=len(self.blobs),name=path.name,state='uploaded',
            size=len(data),browser_download_url=url,digest='sha256:'+app.digest(data)))


class MemoryHttp:
    def __init__(self, github):
        self.github = github

    def get(self, url, *, limit):
        data = self.github.blobs[url]
        assert len(data) <= limit
        return mirror.ReadResult(data,url,200)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='apple-adapter-tests-')
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.input = self.folder/'input'; self.input.mkdir()
        self.plan = self.folder/'plan.json'
        self.write_plan(dict(sha=app.UPSTREAM_SHA, tag=app.UPSTREAM_TAG, versions=app.VERSIONS, needed=True))
        self.files = {name:package_files(name) for name in app.VERSIONS}
        self.write_inputs()
        self.github = MemoryGitHub()
        self.validator = app.AppleValidator(TOOLING)
        self.producer = mirror.Producer((*TOOLING[:2], self.validator),self.github,MemoryHttp(self.github))
        self.receipt = self.folder/'receipt.json'; self.summary = self.folder/'summary.md'
        # A future accidental network connection fails loudly rather than using accounts.
        self.addCleanup(patch.stopall)
        patch.object(socket,'create_connection',side_effect=AssertionError('Network prohibited')).start()

    def write_plan(self, plan):
        self.plan.write_text(json.dumps(plan), encoding='utf-8')

    def write_inputs(self):
        for name, version in app.VERSIONS.items():
            (self.input/f'{name}-{version}.tgz').write_bytes(archive(self.files[name]))

    def run_adapter(self, mode='publish'):
        self.producer.mode = mode
        with redirect_stderr(io.StringIO()):
            code = app.execute(self.input,self.plan,self.producer,self.receipt,self.summary)
        return code,json.loads(self.receipt.read_bytes())

    def assert_rejected(self, mode='publish'):
        code, receipt = self.run_adapter(mode)
        self.assertEqual(code,1)
        self.assertTrue(receipt['partial'])
        self.assertEqual(self.github.writes,[])
        return receipt

    def test_publish_validates_pair_and_records_twelve_native_cells(self):
        code, receipt = self.run_adapter()
        self.assertEqual(code,0)
        self.assertEqual(receipt['summary']['mirrored'],2)
        self.assertEqual(receipt['appleAdapter']['validatedNativeCells'],12)
        self.assertEqual(receipt['appleAdapter']['repository'],app.REPOSITORY)
        self.assertEqual(len(self.github.writes),4)
        self.assertEqual(receipt['indexRequest'],'INDEX_NOT_REQUESTED')
        for row in receipt['packages']:
            self.assertEqual(row['provenance']['sha'],app.UPSTREAM_SHA)
            self.assertEqual(row['provenance']['ref'],'27.0')
            self.assertEqual(row['provenance']['license'],app.LICENSE_URL)
        for name,version in app.VERSIONS.items():
            url = f'https://github.com/{app.REPOSITORY}/releases/download/{version}/{name}-{version}.tgz'
            self.assertEqual(self.github.blobs[url],(self.input/f'{name}-{version}.tgz').read_bytes())

    def test_corrupt_second_archive_never_publishes_first(self):
        name = 'com.apple.unityplugin.gamekit'
        path = next(p for p in self.files[name] if p.startswith('NativeLibraries~'))
        del self.files[name][path]
        self.write_inputs()
        receipt = self.assert_rejected()
        self.assertEqual(self.github.reads,[])
        self.assertEqual(receipt['appleAdapter']['validatedNativeCells'],6)
        self.assertEqual(receipt['errors'][0]['code'],'E_NATIVE')

    def test_all_twelve_cells_are_mandatory(self):
        for name in self.files:
            for path in list(self.files[name]):
                if not path.startswith('NativeLibraries~'):
                    continue
                with self.subTest(name=name,path=path):
                    data = self.files[name][path]
                    self.files[name][path] = b''
                    self.write_inputs()
                    self.assert_rejected()
                    self.files[name][path] = data

    def test_exact_identity_dependency_and_license(self):
        name = 'com.apple.unityplugin.gamekit'
        original = copy.deepcopy(self.files[name])
        manifest = json.loads(original['package.json'])
        mutations = [dict(manifest,name='com.apple.other'),dict(manifest,version='4.2.0'),
            dict(manifest,dependencies={}),dict(manifest,dependencies={'com.apple.unityplugin.core':'^3.3.0'}),
            dict(manifest,dependencies={'com.apple.unityplugin.core':'3.3.0','com.other':'1.0.0'}),
            dict(manifest,license='MIT')]
        for changed in mutations:
            with self.subTest(manifest=changed):
                self.files[name] = dict(original,**{'package.json':json.dumps(changed).encode()})
                self.write_inputs(); self.assert_rejected()
        self.files[name] = dict(original,**{'LICENSE.txt':b'Apache-2.0 is insufficient without the pinned text'})
        self.write_inputs(); self.assert_rejected()
        self.files[name] = original
        core = 'com.apple.unityplugin.core'
        core_manifest = json.loads(self.files[core]['package.json'])
        core_manifest['dependencies'] = {'com.other':'1.0.0'}
        self.files[core]['package.json'] = json.dumps(core_manifest).encode()
        self.write_inputs(); self.assert_rejected()

    def test_plan_must_match_pinned_discovery_and_reject_duplicate_keys(self):
        valid = dict(sha=app.UPSTREAM_SHA,tag='27.0',versions=app.VERSIONS,needed=True)
        for plan in [dict(valid,sha='a'*40),dict(valid,sha=app.UPSTREAM_SHA.upper()),
            dict(valid,tag='main'),dict(valid,versions={'com.apple.unityplugin.core':'3.3.0'}),
            dict(valid,needed=1),dict(valid,needed='true'),
            {k:v for k,v in valid.items() if k != 'needed'},dict(valid,extra=True),[]]:
            with self.subTest(plan=plan):
                self.write_plan(plan); self.assert_rejected()
        self.plan.write_bytes(b'{"sha":"x","sha":"y"}')
        self.assert_rejected()

    def test_input_inventory_and_size_fail_before_archive_read(self):
        extra = self.input/'unexpected.tgz'; extra.write_bytes(b'x')
        self.assert_rejected(); extra.unlink()
        opened_paths=[]
        original_open=Path.open
        def tracked_open(path,*args,**kwargs):
            opened_paths.append(path)
            return original_open(path,*args,**kwargs)
        with patch.object(self.producer.config,'MAX_ARCHIVE_BYTES',1),patch.object(Path,'open',tracked_open):
            self.assert_rejected()
            # The plan was read, but no archive was opened.
            self.assertFalse(any(str(path).endswith('.tgz') for path in opened_paths))

    def test_bounded_read_rejects_oversize_before_open(self):
        with patch.object(Path,'open',side_effect=AssertionError('Opened oversize input')):
            with self.assertRaises(mirror.MirrorError) as caught:
                app.bounded_read(self.plan,1)
        self.assertEqual(caught.exception.code,'E_BUDGET')

    def test_archive_safety_uses_real_pinned_reader(self):
        name='com.apple.unityplugin.gamekit'
        path = self.input/f'{name}-{app.VERSIONS[name]}.tgz'
        for extra in [('package/link',tarfile.SYMTYPE,'../outside'),
                      ('package/hard',tarfile.LNKTYPE,'package/package.json'),
                      ('../escape',tarfile.DIRTYPE,''),
                      ('package/package.json',tarfile.DIRTYPE,'')]:
            with self.subTest(extra=extra):
                path.write_bytes(archive(self.files[name],extra))
                self.assert_rejected()

    def test_regenerated_archives_skip_existing_immutable_assets(self):
        code,receipt=self.run_adapter(); self.assertEqual(code,0)
        original=dict(self.github.blobs)
        for name in self.files:
            self.files[name]['Runtime/Inert.cs'] += b'// Regenerated candidate changes bytes.\n'
        self.write_inputs(); self.github.writes.clear()
        code,receipt=self.run_adapter()
        self.assertEqual(code,0)
        self.assertEqual(receipt['summary']['existing'],2)
        self.assertEqual(self.github.writes,[])
        self.assertEqual(self.github.blobs,original)
        self.assertNotEqual(receipt['appleAdapter']['preflight'][0]['digest'],receipt['packages'][0]['result']['digest'])

    def prepare_future(self, versions, tag='27.1', sha='a'*40, needed=True):
        for path in self.input.iterdir():
            path.unlink()
        self.write_plan(dict(sha=sha, tag=tag, versions=versions, needed=needed))
        self.files = {name:package_files(name, versions) for name in versions}
        for name, version in versions.items():
            (self.input/f'{name}-{version}.tgz').write_bytes(archive(self.files[name]))

    def test_new_coherent_plan_uses_dynamic_dependencies_and_provenance_without_global_mutation(self):
        baseline = copy.deepcopy(app.VERSIONS)
        versions = {'com.apple.unityplugin.core':'3.4.0','com.apple.unityplugin.gamekit':'4.2.0'}
        self.prepare_future(versions)
        code, receipt = self.run_adapter()
        self.assertEqual(code,0)
        self.assertEqual(set(self.github.releases), {'3.4.0','4.2.0'})
        self.assertNotIn('27.1', self.github.releases)
        self.assertEqual(receipt['appleAdapter']['upstreamSha'],'a'*40)
        self.assertEqual(receipt['appleAdapter']['versions'],versions)
        for row in receipt['packages']:
            self.assertEqual(row['provenance']['sha'],'a'*40)
            self.assertEqual(row['provenance']['ref'],'27.1')
            self.assertEqual(row['provenance']['url'],'https://github.com/apple/unityplugins/tree/'+'a'*40)
        self.assertEqual(app.VERSIONS,baseline)
        # Same producer can return to the pinned baseline without stale versions.
        self.prepare_future(baseline, tag=app.UPSTREAM_TAG,sha=app.UPSTREAM_SHA)
        code, receipt = self.run_adapter('dry-run')
        self.assertEqual(code,0)
        self.assertEqual(receipt['appleAdapter']['versions'],baseline)

    def test_new_vendor_tag_can_complete_unchanged_package_pair(self):
        self.prepare_future(app.VERSIONS, tag="27.1")
        code, receipt = self.run_adapter()
        self.assertEqual(code, 0)
        self.assertEqual(set(self.github.releases), {"3.3.0", "4.1.0"})
        self.assertEqual(receipt["appleAdapter"]["upstreamSha"], "a"*40)
        self.assertTrue(all(row["provenance"]["ref"] == "27.1" for row in receipt["packages"]))

    def test_future_gamekit_requires_exact_prepared_core(self):
        versions = {'com.apple.unityplugin.core':'3.4.0','com.apple.unityplugin.gamekit':'4.2.0'}
        self.prepare_future(versions)
        name='com.apple.unityplugin.gamekit'
        manifest=json.loads(self.files[name]['package.json'])
        manifest['dependencies']['com.apple.unityplugin.core']='3.3.0'
        self.files[name]['package.json']=json.dumps(manifest).encode()
        (self.input/f'{name}-4.2.0.tgz').write_bytes(archive(self.files[name]))
        self.assert_rejected()

    def test_partial_existing_core_uses_real_producer_and_only_creates_missing_package_release(self):
        code,_=self.run_adapter(); self.assertEqual(code,0)
        original=dict(self.github.blobs)
        versions={'com.apple.unityplugin.core':'3.3.0','com.apple.unityplugin.gamekit':'4.2.0'}
        self.prepare_future(versions,tag='GameKit-4.2.0')
        self.files['com.apple.unityplugin.core']['Runtime/Inert.cs'] += b'// Regenerated core.\n'
        (self.input/'com.apple.unityplugin.core-3.3.0.tgz').write_bytes(archive(self.files['com.apple.unityplugin.core']))
        self.github.writes.clear()
        code,receipt=self.run_adapter()
        self.assertEqual(code,0)
        self.assertEqual(receipt['summary']['existing'],1)
        self.assertEqual(receipt['summary']['mirrored'],1)
        self.assertEqual(self.github.writes,[('create','4.2.0'),('upload','4.2.0','com.apple.unityplugin.gamekit-4.2.0.tgz')])
        for url,data in original.items(): self.assertEqual(self.github.blobs[url],data)
        self.assertEqual(set(self.github.releases),{'3.3.0','4.1.0','4.2.0'})
        self.github.writes.clear()
        code,receipt=self.run_adapter()
        self.assertEqual(code,0)
        self.assertEqual(receipt['summary']['existing'],2)
        self.assertEqual(self.github.writes,[])

    def test_needed_false_verifies_existing_and_refuses_new_writes(self):
        plan=dict(sha=app.UPSTREAM_SHA,tag=app.UPSTREAM_TAG,versions=app.VERSIONS,needed=False)
        self.write_plan(plan)
        self.assert_rejected()
        self.assertEqual(self.producer.mode,'publish')
        self.write_plan(dict(plan,needed=True))
        code,_=self.run_adapter(); self.assertEqual(code,0)
        self.github.writes.clear()
        self.write_plan(plan)
        code,receipt=self.run_adapter()
        self.assertEqual(code,0)
        self.assertEqual(receipt['summary']['existing'],2)
        self.assertEqual(receipt['mode'],'doctor')
        self.assertEqual(self.github.writes,[])

    def test_future_plan_rejects_rollback_prerelease_unknown_and_baseline_aliases(self):
        valid=dict(sha='b'*40,tag='27.1',versions={'com.apple.unityplugin.core':'3.4.0','com.apple.unityplugin.gamekit':'4.2.0'},needed=True)
        variants=[dict(valid,tag='27.1-rc1'),dict(valid,tag='Core-3.4.0'),
            dict(valid,tag='GameKit-4.3.0'),dict(valid,tag='26.9'),
            dict(valid,sha=app.UPSTREAM_SHA),dict(valid,tag=app.UPSTREAM_TAG,versions=app.VERSIONS),
            dict(valid,versions={**valid['versions'],'com.apple.unityplugin.core':'3.2.0'}),
            dict(valid,versions={**valid['versions'],'com.apple.unityplugin.core':'3.4.0-rc.1'}),
            dict(valid,versions={**valid['versions'],'com.apple.unityplugin.core':'03.4.0'})]
        for plan in variants:
            with self.subTest(plan=plan):
                self.write_plan(plan); self.assert_rejected()

    def test_workflow_receipt_names_are_exact(self):
        self.assertEqual(app.RECEIPT,'mirror-receipt.json')
        self.assertEqual(app.SUMMARY,'mirror-summary.md')

    def test_doctor_and_dry_run_never_write(self):
        code,receipt=self.run_adapter('dry-run')
        self.assertEqual(code,0); self.assertEqual(receipt['summary']['validated'],2)
        self.assertEqual(self.github.writes,[])
        code,receipt=self.run_adapter('doctor')
        self.assertEqual(code,1); self.assertEqual(receipt['summary']['failed'],2)
        self.assertEqual(self.github.writes,[])
        self.assertEqual(receipt['packages'][0]['error']['code'],'ASSET_MISSING')
        code,_=self.run_adapter(); self.assertEqual(code,0)
        self.github.writes.clear()
        code,receipt=self.run_adapter('doctor')
        self.assertEqual(code,0); self.assertEqual(receipt['summary']['existing'],2)
        self.assertEqual(self.github.writes,[])

    def test_existing_native_payload_is_validated_and_not_replaced(self):
        code,_=self.run_adapter(); self.assertEqual(code,0)
        row=self.github.releases['4.1.0']['assets'][0]
        files=package_files('com.apple.unityplugin.gamekit')
        native=next(path for path in files if path.startswith('NativeLibraries~'))
        files[native]=b'not a native image'
        data=archive(files)
        self.github.blobs[row['browser_download_url']]=data
        row.update(size=len(data),digest='sha256:'+app.digest(data))
        self.github.writes.clear()
        receipt=self.assert_rejected('doctor')
        self.assertEqual(receipt['summary']['existing'],1)

    def test_mirror_upload_command_has_no_clobber(self):
        run=Mock(return_value=__import__('subprocess').CompletedProcess([],0,'',''))
        mirror.GitHub(app.REPOSITORY,run=run).upload('3.3.0',Path('local.tgz'))
        args=run.call_args.args[0]
        self.assertNotIn('--clobber',args)
        self.assertIn(app.REPOSITORY,args)

    def test_cli_pins_repository_and_modes_despite_environment(self):
        previous=Path.cwd()
        os.chdir(self.folder)
        self.addCleanup(os.chdir,previous)
        for flag,expected in [(None,'publish'),('--dry-run','dry-run'),('--doctor','doctor')]:
            with self.subTest(mode=expected),patch.object(app,'trusted_tooling',return_value=TOOLING), \
                 patch.object(app.mirror,'GitHub',return_value=self.github) as github, \
                 patch.object(app,'execute',return_value=0) as execute, \
                 patch.dict(os.environ,{'GITHUB_REPOSITORY':'untrusted/Other'}):
                args=[str(self.input),'--plan',str(self.plan)]+([flag] if flag else [])
                self.assertEqual(app.main(args),0)
                github.assert_called_once_with(app.REPOSITORY,run=app.hidden_run)
                self.assertEqual(execute.call_args.args[2].mode,expected)

    def test_cli_dry_run_end_to_end_with_real_verified_tooling_and_offline_service(self):
        # Fresh interpreter exercises the actual load-once verified import path.
        script='''
import socket,sys
sys.path[:0] = sys.argv[3:5]
from unittest.mock import patch
import apple_publish as app
from test_apple_publish import MemoryGitHub,MemoryHttp
github=MemoryGitHub()
with patch.object(socket,'create_connection',side_effect=AssertionError('Network prohibited')), \\
     patch.object(app.mirror,'GitHub',return_value=github), \\
     patch.object(app.mirror,'Http',return_value=MemoryHttp(github)):
    code=app.main([sys.argv[1],'--plan',sys.argv[2],'--dry-run'])
assert github.writes==[], 'Dry run wrote remotely'
raise SystemExit(code)
'''
        result=app.hidden_run([sys.executable,'-B','-c',script,str(self.input),str(self.plan),
                               str(mirror.ROOT), str(Path(__file__).resolve().parent)],
            cwd=self.folder,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        receipt=json.loads((self.folder/app.RECEIPT).read_bytes())
        self.assertEqual(receipt['summary']['validated'],2)
        self.assertEqual(receipt['appleAdapter']['validatedNativeCells'],12)
        self.assertEqual(receipt['mode'],'dry-run')
        if os.environ.get('APPLE_TEST_RECEIPTS'):
            destination=Path(os.environ['APPLE_TEST_RECEIPTS'])
            destination.mkdir(parents=True,exist_ok=True)
            for filename in (app.RECEIPT,app.SUMMARY):
                shutil.copyfile(self.folder/filename,destination/('offline-cli-'+filename))

    def test_initialization_failure_keeps_receipt_without_exception_secret(self):
        previous=Path.cwd(); os.chdir(self.folder); self.addCleanup(os.chdir,previous)
        with patch.object(app,'trusted_tooling',side_effect=RuntimeError('sensitive-fixture-value')),redirect_stderr(io.StringIO()):
            self.assertEqual(app.main([str(self.input),'--plan',str(self.plan)]),1)
        text=(self.folder/app.RECEIPT).read_text()
        self.assertNotIn('sensitive-fixture-value',text)
        self.assertTrue(json.loads(text)['partial'])
        diagnostic = json.loads(text)['errors'][0]
        self.assertEqual(diagnostic['stage'], 'load-tooling')
        self.assertEqual(diagnostic['exception'], 'RuntimeError')
        self.assertTrue(diagnostic['frames'])
        self.assertTrue(all('/' not in name and chr(92) not in name for name, _ in diagnostic['frames']))

    def test_tooling_identity_rejected_before_loading_modules(self):
        with patch.object(app,'MIRROR_HASH','0'*64),patch.object(mirror,'load_tooling') as loader:
            with self.assertRaises(mirror.MirrorError) as caught:
                app.trusted_tooling()
        self.assertEqual(caught.exception.code,'E_TOOLING_PIN')
        loader.assert_not_called()


class NativeTests(unittest.TestCase):
    def test_private_symbols_do_not_count_and_long_unrelated_swift_exports_are_allowed(self):
        symbols=app.SYMBOLS['com.apple.unityplugin.core']
        data=macho(2,symbols|{'$s'+('LongSwiftMangledSymbol'*80)})
        self.assertEqual(app.native_image(data,2,symbols),['arm64'])
        private=bytearray(macho(2,symbols))
        private[84]=0x1F  # Defined private external is not public interop.
        with self.assertRaises(mirror.MirrorError):
            app.native_image(bytes(private),2,symbols)

    def test_bundled_license_fixture_is_exact_pinned_upstream_text(self):
        self.assertEqual(app.digest(LICENSE),app.LICENSE_HASH)

    def test_thin_universal_and_fat64_all_slices_checked(self):
        symbols=app.SYMBOLS['com.apple.unityplugin.core']
        for platform in (1,2,7):
            arm=macho(platform,symbols)
            self.assertEqual(app.native_image(arm,platform,symbols),['arm64'])
            if platform!=2:
                intel=macho(platform,symbols,cpu=0x1000007)
                for wide in (False,True):
                    self.assertEqual(app.native_image(fat([(0x100000C,arm),(0x1000007,intel)],wide),platform,symbols),['arm64','x86_64'])

    def test_platform_symbols_architecture_and_structure_reject(self):
        symbols=app.SYMBOLS['com.apple.unityplugin.core']; good=macho(2,symbols)
        malformed=[b'',b'not-a-binary',good[:40],macho(7,symbols),macho(2,set()),
            macho(2,symbols,cpu=0x1000007),macho(2,symbols,kind=2),
            fat([(0x100000C,good),(0x100000C,good)]),
            fat([(0x100000C,good),(0x1000007,macho(7,symbols,cpu=0x1000007))])]
        for data in malformed:
            with self.subTest(size=len(data)),self.assertRaises(mirror.MirrorError):
                app.native_image(data,2,symbols)
        # Undefined symbols, even with matching names, are not accepted.
        undefined=bytearray(good); undefined[84]=1
        with self.assertRaises(mirror.MirrorError): app.native_image(bytes(undefined),2,symbols)
        # Overlapping slices and corrupt nlist offsets must fail without shell tools.
        overlapping=bytearray(fat([(0x100000C,good)])); struct.pack_into('>I',overlapping,16,4)
        with self.assertRaises(mirror.MirrorError): app.native_image(bytes(overlapping),2,symbols)
        broken=bytearray(good); struct.pack_into('<I',broken,80,0xFFFFFFFF)
        with self.assertRaises(mirror.MirrorError): app.native_image(bytes(broken),2,symbols)


if __name__=='__main__':
    unittest.main()
