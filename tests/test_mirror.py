"""Adversarial offline checks for the producer contract, without real accounts."""
from dataclasses import replace
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

import mirror
from examples.fixture_adapter import MemoryGitHub, MemoryHttp, archive_bytes, package, packages, seed

TOOLING = None


def setUpModule():
    global TOOLING
    TOOLING = mirror.load_tooling(mirror.ROOT / ".riseon-tooling")


class Response(io.BytesIO):
    status = 200

    def __init__(self, data=b"ok", headers=None):
        super().__init__(data)
        self.headers = headers or {}


def gh_result(status, body=None, *, headers=None, stderr="diagnostic", code=None):
    lines = [f"HTTP/2.0 {status} Status"] + [f"{k}: {v}" for k, v in (headers or {"Content-Type": "application/json"}).items()]
    return subprocess.CompletedProcess([], (0 if status == 200 else 1) if code is None else code,
        "\n".join(lines) + "\n\n" + json.dumps(body), stderr)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="mirror-tests-")
        self.addCleanup(self.folder.cleanup)
        self.receipt = Path(self.folder.name) / "receipt.json"
        self.summary = Path(self.folder.name) / "nested/summary.md"
        self.github = MemoryGitHub()
        self.producer = mirror.Producer(TOOLING, self.github, MemoryHttp(self.github))

    def run_inventory(self, inventory):
        with patch('sys.stderr', new_callable=io.StringIO):
            code = mirror.run(lambda: iter(inventory), self.producer, self.receipt, self.summary)
        return code, json.loads(self.receipt.read_bytes())

    def assert_error(self, code, action):
        with self.assertRaises(mirror.MirrorError) as caught:
            action()
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_all_versions_modules_and_provenance(self):
        code, receipt = self.run_inventory(list(packages()))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['summary'], dict(discovered=4, existing=0, mirrored=3, **{'404': 1}, rejected=0, failed=0))
        self.assertEqual(len({(p['name'], p['version']) for p in receipt['packages']}), 4)
        row = receipt['packages'][0]
        self.assertEqual(row['provenance']['sha'], 'a' * 40)
        self.assertEqual(row['provenance']['license'], 'MIT')
        self.assertEqual(row['result']['license'], 'MIT')
        self.assertEqual(row['result']['licenseFiles']['LICENSE.md'], hashlib.sha256(b'MIT fixture license\n').hexdigest())
        self.assertIn('INDEX_NOT_REQUESTED', self.summary.read_text())

    def test_vendor_bytes_preserved_exactly(self):
        item = package()
        original = item.read().data
        self.producer.publish(item)
        self.assertEqual(next(iter(self.github.blobs.values())), original)
        self.assertEqual(TOOLING[2].read_archive(self._write(original))['Runtime/Vendor.cs'], b'// Vendor bytes stay unchanged.\n')

    def _write(self, data):
        path = Path(self.folder.name) / 'archive.tgz'
        path.write_bytes(data)
        return path

    def test_resume_existing_never_reads_or_uploads_upstream(self):
        item = package()
        seed(self.github, item)
        state, info = self.producer.publish(replace(item, read=Mock(side_effect=AssertionError('upstream read'))))
        self.assertEqual(state, 'existing')
        self.assertTrue(info['assetId'] > 0)
        self.assertEqual(self.github.writes, [])

    def test_partial_module_and_rerun_resume(self):
        good, bad, later = package(), package('com.example.bad', data=b'broken'), package(version='2.0.0')
        code, receipt = self.run_inventory([good, bad, later])
        self.assertEqual(code, 1)
        self.assertTrue(receipt['partial'])
        self.assertEqual(receipt['summary']['mirrored'], 2)
        self.assertEqual(receipt['summary']['rejected'], 1)
        writes = len(self.github.writes)
        code, receipt = self.run_inventory([good, package('com.example.bad'), later])
        self.assertEqual(code, 0)
        self.assertEqual(receipt['summary']['existing'], 2)
        self.assertEqual(receipt['summary']['mirrored'], 1)
        self.assertEqual(len(self.github.writes) - writes, 1)

    def test_source_schema_validated_completely_before_writes(self):
        for inventory in ([], [package(), None], [package(), package()],
                          [replace(package(), version='01.0.0')], [replace(package(), notes='')]):
            with self.subTest(inventory=repr(inventory)[:60]):
                code, receipt = self.run_inventory(inventory)
                self.assertEqual(code, 1)
                self.assertEqual(receipt['errors'][0]['code'], 'E_SOURCE_SCHEMA')
                self.assertEqual(self.github.writes, [])

    def test_discovery_generator_failure_before_any_write(self):
        def discover():
            yield package()
            raise mirror.MirrorError('E_SOURCE_SCHEMA', 'Upstream layout changed')
        with patch('sys.stderr', new_callable=io.StringIO):
            code = mirror.run(discover, self.producer, self.receipt, self.summary)
        self.assertEqual(code, 1)
        self.assertEqual(self.github.writes, [])

    def test_discovery_budget(self):
        with patch.object(mirror, 'MAX_DISCOVERED', 1):
            code, receipt = self.run_inventory([package(), package(version='2.0.0')])
        self.assertEqual(code, 1)
        self.assertEqual(receipt['errors'][0]['code'], 'E_BUDGET')
        self.assertEqual(self.github.writes, [])

    def test_only_explicit_source_404_is_unavailable(self):
        state, info = self.producer.publish(package(status=404))
        self.assertEqual((state, info['status']), ('404', 404))
        for result in (None, mirror.ReadResult(None, package().provenance.url, 403),
                       mirror.ReadResult(b'foo', package().provenance.url, 502),
                       mirror.ReadResult(None, 'https://other.example/file', 404)):
            with self.subTest(result=result):
                self.assert_error('E_SOURCE_SCHEMA', lambda: self.producer.publish(replace(package(), read=lambda: result)))
        self.assertEqual(self.github.writes, [])

    def test_provenance_schema(self):
        for key, value in [('url', 'http://vendor.example/sdk'), ('url', 'https://x.example/a?key=hidden'),
                           ('url', 'https://user:pass@x.example/a'), ('url', 'https://x.example/a#secret'),
                           ('license', ''), ('sha', 'main'), ('digest', 'sha256:no'), ('ref', '')]:
            with self.subTest(key=key, value=value):
                item = package()
                self.assert_error('E_SOURCE_SCHEMA', lambda: mirror.validate_package(
                    replace(item, provenance=replace(item.provenance, **{key: value})), TOOLING[1]))

    def test_corrupt_wrong_root_name_version_and_manifest(self):
        invalid = [b'broken', b'', archive_bytes(root='other'), archive_bytes(name='com.wrong'),
            archive_bytes(version='2.0.0'), archive_bytes(manifest={'name':'com.example.sdk','version':'1.0.0','dependencies':{'x':'*'}}),
            archive_bytes(extra={'../escape':b'x'}), archive_bytes(extra={'package.json':b'{"name":"a","name":"b"}'}),
            archive_bytes(extra={'file':b'x','file/child':b'y'})]
        for data in invalid:
            with self.subTest(digest=hashlib.sha256(data).hexdigest()):
                item = replace(package(), read=lambda: mirror.ReadResult(data, package().provenance.url, 200))
                self.assert_error('E_ARCHIVE', lambda: self.producer.publish(item))
        self.assertEqual(self.github.writes, [])

    def test_missing_manifest_links_and_duplicate_members(self):
        for kind in ('missing', 'symlink', 'duplicate'):
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode='w:gz') as archive:
                if kind != 'missing':
                    data = json.dumps({'name':'com.example.sdk','version':'1.0.0'}).encode()
                    info = tarfile.TarInfo('package/package.json'); info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                if kind == 'symlink':
                    info = tarfile.TarInfo('package/link'); info.type = tarfile.SYMTYPE; info.linkname = '../file'
                    archive.addfile(info)
                if kind == 'duplicate':
                    archive.addfile(info, io.BytesIO(data))
            self.assert_error('E_ARCHIVE', lambda: self.producer.archive(output.getvalue(), package()))

    def test_compressed_file_total_member_budgets(self):
        data = archive_bytes()
        for key, limit in [('MAX_ARCHIVE_BYTES', len(data)-1), ('MAX_ARCHIVE_FILE_BYTES', 8), ('MAX_ARCHIVE_TOTAL_BYTES', 10), ('MAX_FILES', 1)]:
            with self.subTest(key=key), patch.object(TOOLING[0], key, limit):
                self.assert_error('E_ARCHIVE', lambda: self.producer.archive(data, package()))

    def test_expected_digest_mismatch(self):
        item = package()
        item = replace(item, provenance=replace(item.provenance, digest='sha256:'+'0'*64))
        self.assert_error('E_DIGEST', lambda: self.producer.publish(item))
        self.assertEqual(self.github.writes, [])

    def test_starter_zero_size_never_written(self):
        seed(self.github, package())
        asset = self.github.release('1.0.0')['assets'][0]
        for state, size in [('starter', 0), ('uploaded', 0), ('starter', 100)]:
            with self.subTest(state=state, size=size):
                asset.update(state=state, size=size)
                error = self.assert_error('ASSET_PENDING', lambda: self.producer.publish(package()))
                self.assertIn(str(asset['id']), str(error))
        self.assertEqual(self.github.writes, [])

    def test_existing_bad_digest_size_url_duplicate_are_rejected(self):
        item = package()
        seed(self.github, item)
        release = self.github.release(item.version)
        asset = release['assets'][0]
        for key, value, code in [('digest', 'sha256:'+'0'*64, 'E_DIGEST'),
                                 ('size', asset['size']+1, 'E_TRUNCATED'),
                                 ('browser_download_url', 'https://wrong.example/a', 'E_GH_SCHEMA'),
                                 ('id', None, 'E_GH_SCHEMA')]:
            old = asset[key]; asset[key] = value
            try:
                self.assert_error(code, lambda: self.producer.publish(item))
            finally:
                asset[key] = old
        release['assets'].append(dict(asset))
        self.assert_error('E_GH_SCHEMA', lambda: self.producer.publish(item))
        self.assertEqual(self.github.writes, [])

    def test_upload_502_but_completed_is_reconciled(self):
        upload = self.github.upload
        def fail_after(version, path):
            upload(version, path)
            raise mirror.MirrorError('E_GH_WRITE', 'failed HTTP 502', status=502, stderr='upstream timeout')
        self.github.upload = fail_after
        state, info = self.producer.publish(package())
        self.assertEqual(state, 'mirrored')
        self.assertEqual(info['reconciledWriteError']['status'], 502)
        self.assertEqual(info['reconciledWriteError']['stderr'], 'upstream timeout')
        self.assertEqual(len([x for x in self.github.writes if x[0]=='upload']), 1)

    def test_upload_502_missing_leaves_failure_and_resumes_next_run(self):
        upload = self.github.upload
        self.github.upload = Mock(side_effect=mirror.MirrorError('E_GH_WRITE', 'HTTP 502', status=502))
        self.assert_error('E_GH_WRITE', lambda: self.producer.publish(package()))
        self.assertEqual(self.github.upload.call_count, 1)
        self.github.upload = upload
        self.assertEqual(self.producer.publish(package())[0], 'mirrored')
        self.assertEqual(len([x for x in self.github.writes if x[0]=='create']), 1)

    def test_upload_502_starter_is_pending_not_success(self):
        upload = self.github.upload
        def starter(version, path):
            upload(version, path)
            self.github.release(version)['assets'][0].update(state='starter', size=0)
            raise mirror.MirrorError('E_GH_WRITE', 'HTTP 502')
        self.github.upload = starter
        code, receipt = self.run_inventory([package()])
        self.assertEqual(code, 1)
        self.assertEqual(receipt['summary']['mirrored'], 0)
        self.assertEqual(receipt['packages'][0]['error']['code'], 'ASSET_PENDING')
        self.assertEqual(receipt['packages'][0]['error']['writeError']['code'], 'E_GH_WRITE')

    def test_create_failure_never_retries_blindly(self):
        self.github.create = Mock(side_effect=mirror.MirrorError('E_GH_WRITE','HTTP 403',status=403))
        self.assert_error('E_GH_WRITE', lambda: self.producer.publish(package()))
        self.github.create.assert_called_once()
        self.assertEqual(self.github.writes, [])

    def test_create_response_lost_but_release_exists(self):
        create = self.github.create
        def lost(item):
            create(item)
            raise mirror.MirrorError('E_GH_TRANSPORT', 'Timeout')
        self.github.create = lost
        state, info = self.producer.publish(package())
        self.assertEqual(state, 'mirrored')
        self.assertEqual(info['reconciledCreateError']['code'], 'E_GH_TRANSPORT')
        self.assertEqual(len([x for x in self.github.writes if x[0]=='create']), 1)

    def test_concurrent_asset_never_clobbered(self):
        item = package()
        item = replace(item, provenance=replace(item.provenance, digest=None))
        def create_and_upload(request):
            self.github.releases[request.version] = {'assets':[]}
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / f'{request.name}-{request.version}.tgz'
                path.write_bytes(archive_bytes(extra={'different':b'bytes'}))
                self.github.upload(request.version, path)
        self.github.create = Mock(side_effect=create_and_upload)
        self.assert_error('E_IMMUTABLE', lambda: self.producer.publish(item))
        self.assertEqual(len([x for x in self.github.writes if x[0]=='upload']), 1)

    def test_doctor_and_dry_run_never_write(self):
        item = package()
        self.producer.mode = 'doctor'
        self.assert_error('ASSET_MISSING', lambda: self.producer.publish(replace(item, read=Mock(side_effect=AssertionError('read')))))
        self.producer.mode = 'dry-run'
        code, receipt = self.run_inventory([item])
        self.assertEqual(code, 0)
        self.assertEqual(receipt['summary']['validated'], 1)
        self.assertEqual(receipt['summary']['mirrored'], 0)
        self.assertEqual(self.github.writes, [])
        seed(self.github, item)
        self.producer.mode = 'doctor'
        self.assertEqual(self.producer.publish(item)[0], 'existing')
        self.assertEqual(self.github.writes, [])


class GitHubTests(unittest.TestCase):
    def client(self, results):
        run = Mock(side_effect=results)
        sleep = Mock()
        return mirror.GitHub('example/Mirror', run=run, sleep=sleep), run, sleep

    def test_only_release_http404_means_absent(self):
        client, run, sleep = self.client([gh_result(404)])
        self.assertIsNone(client.release('1.0.0'))
        for status in (401, 403, 404, 422):
            with self.subTest(status=status):
                client, run, sleep = self.client([gh_result(status, stderr=f'original HTTP {status}')])
                with self.assertRaises(mirror.MirrorError) as caught:
                    client.api('repos/example/Mirror', absent404=False)
                self.assertEqual(caught.exception.status, status)
                self.assertIn('original', caught.exception.stderr)
                run.assert_called_once()
                sleep.assert_not_called()

    def test_release_401_403_do_not_create(self):
        for status in (401,403):
            client, run, sleep = self.client([gh_result(status)])
            producer = mirror.Producer(TOOLING, client, Mock())
            with self.assertRaises(mirror.MirrorError):
                producer.publish(package())
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][1], 'api')

    def test_transient_retries_bounded(self):
        for status, headers in [(429,{'Retry-After':'0'}),(502,{}),(403,{'X-RateLimit-Remaining':'0'})]:
            with self.subTest(status=status):
                client, run, sleep = self.client([gh_result(status, headers=headers)]*3)
                with self.assertRaises(mirror.MirrorError) as caught:
                    client.api('endpoint', absent404=True)
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(run.call_count, 3)
                self.assertEqual(sleep.call_count, 2)

    def test_retry_success_and_long_retry_after(self):
        client, run, sleep = self.client([gh_result(502),gh_result(200,{'ok':True})])
        self.assertEqual(client.api('endpoint'), {'ok':True})
        self.assertEqual(run.call_count, 2)
        for retry in ('3600','garbage','-1'):
            client, run, sleep = self.client([gh_result(429,headers={'Retry-After':retry})])
            with self.assertRaises(mirror.MirrorError):
                client.api('endpoint')
            self.assertEqual(run.call_count, 1)

    def test_malformed_response_and_transport_never_absent(self):
        cases = [subprocess.CompletedProcess([],1,'','HTTP 403'), subprocess.TimeoutExpired('gh',120),
                 subprocess.CompletedProcess([],0,'HTTP/2.0 200 OK\nContent-Type: application/json\n\n{','')]
        for response in cases:
            client, run, sleep = self.client([response])
            with self.assertRaises(mirror.MirrorError):
                client.release('1.0.0')
            self.assertEqual(run.call_count, 1)

    def test_command_timeout_retains_bounded_stderr(self):
        client, run, sleep = self.client([subprocess.TimeoutExpired('gh',120,stderr=b'upload stalled')])
        with self.assertRaises(mirror.MirrorError) as caught:
            client.command(['release','upload','1.0.0'])
        self.assertEqual(caught.exception.code,'E_GH_TRANSPORT')
        self.assertIn('upload stalled',caught.exception.stderr)
        self.assertEqual(run.call_count,1)

    def test_release_paginated_assets(self):
        rows = [{'id': x} for x in range(100)]
        client, run, sleep = self.client([gh_result(200,{'id':1,'tag_name':'1.0.0','draft':False}),
                                        gh_result(200,rows),gh_result(200,[{'id':100}])])
        self.assertEqual(len(client.release('1.0.0')['assets']),101)
        self.assertIn('page=2',run.call_args.args[0][-1])

    def test_asset_listing404_not_absent_release(self):
        client, run, sleep = self.client([gh_result(200,{'id':1,'tag_name':'1.0.0','draft':False}),gh_result(404)])
        with self.assertRaises(mirror.MirrorError) as caught:
            client.release('1.0.0')
        self.assertEqual(caught.exception.status,404)

    def test_write_preserves_status_stderr_and_no_clobber(self):
        client, run, sleep = self.client([subprocess.CompletedProcess([],1,'','gh: HTTP 502 upload incomplete')])
        with self.assertRaises(mirror.MirrorError) as caught:
            client.upload('1.0.0',Path('archive.tgz'))
        self.assertEqual(caught.exception.status,502)
        self.assertIn('upload incomplete',caught.exception.stderr)
        self.assertNotIn('--clobber',run.call_args.args[0])
        self.assertEqual(run.call_count,1)


class HttpTests(unittest.TestCase):
    url = 'https://vendor.example/file.tgz'

    def error(self, status, headers=None):
        return urllib.error.HTTPError(self.url,status,'failed',headers or {},io.BytesIO(b'diagnostic body'))

    def test_optional404_and_auth_error(self):
        for status in (401,403,404):
            opener = Mock(side_effect=self.error(status))
            client = mirror.Http(opener=opener,sleep=Mock())
            if status==404:
                self.assertEqual(client.get(self.url,limit=8,optional404=True).status,404)
            else:
                with self.assertRaises(mirror.MirrorError) as caught:
                    client.get(self.url,limit=8,optional404=True)
                self.assertEqual(caught.exception.status,status)
                self.assertIn('diagnostic body',caught.exception.stderr)
            self.assertEqual(opener.call_count,1)

    def test_retry502_429_and_transport_bounded(self):
        for status in (502,429):
            opener = Mock(side_effect=[self.error(status,{'Retry-After':'0'}) for _ in range(3)])
            with self.assertRaises(mirror.MirrorError):
                mirror.Http(opener=opener,sleep=Mock()).get(self.url,limit=10,optional404=True)
            self.assertEqual(opener.call_count,3)
        opener=Mock(side_effect=urllib.error.URLError('network down'))
        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.Http(opener=opener,sleep=Mock()).get(self.url,limit=10)
        self.assertEqual(caught.exception.code,'E_TRANSPORT')
        self.assertEqual(opener.call_count,3)

    def test_http_length_stream_budget_and_truncation(self):
        for data,headers,code in [(b'1234',{},'E_BUDGET'),(b'12',{'Content-Length':'8'},'E_BUDGET'),
                                  (b'1',{'Content-Length':'2'},'E_TRUNCATED'),(b'1',{'Content-Length':'bad'},'E_BUDGET')]:
            with self.subTest(headers=headers):
                with self.assertRaises(mirror.MirrorError) as caught:
                    mirror.Http(opener=Mock(return_value=Response(data,headers))).get(self.url,limit=3)
                self.assertEqual(caught.exception.code,code)

    def test_http_valid_data_and_downgrade_redirect(self):
        client=mirror.Http(opener=Mock(return_value=Response(b'abc',{'Content-Length':'3'})))
        self.assertEqual(client.get(self.url,limit=3).data,b'abc')
        with self.assertRaises(mirror.MirrorError):
            mirror._Redirect().redirect_request(None,None,302,'redirect',{},'http://example.com/a')


class ToolingAndCliTests(unittest.TestCase):
    def test_pin_rejects_modified_or_extra_module(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            shutil.copytree(mirror.ROOT/'.riseon-tooling/tools',folder/'tools')
            path=folder/'tools/riseon/semver.py'
            original=path.read_bytes(); path.write_bytes(original+b'\n')
            with self.assertRaises(mirror.MirrorError): mirror.verify_tooling(folder)
            path.write_bytes(original)
            (folder/'tools/riseon/unpinned.py').write_bytes(b'')
            with self.assertRaises(mirror.MirrorError): mirror.verify_tooling(folder)

    def test_bootstrap_copy_verify_and_reject_modified_source(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            args=[sys.executable,'-B','bootstrap.py','--source',str(mirror.ROOT/'.riseon-tooling')]
            for destination in ('bundle', 'bundle'):
                result=subprocess.run([*args,'--tooling-dir',str(folder/destination)],cwd=mirror.ROOT,
                                      capture_output=True,text=True,timeout=30)
                self.assertEqual(result.returncode,0,result.stderr)
            mirror.verify_tooling(folder/'bundle')
            source=folder/'source'
            shutil.copytree(mirror.ROOT/'.riseon-tooling',source)
            (source/'tools/riseon/semver.py').write_bytes(b'bad')
            result=subprocess.run([sys.executable,'-B','bootstrap.py','--source',str(source),
                '--tooling-dir',str(folder/'bad')],cwd=mirror.ROOT,capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,1)
            self.assertIn('E_TOOLING_PIN',result.stderr)
            self.assertFalse((folder/'bad').exists())

    def test_main_unimplemented_adapter_fails_with_receipt_without_gh(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt=Path(temp)/'receipt.json'; summary=Path(temp)/'summary.md'
            env=dict(os.environ,GITHUB_REPOSITORY='example/OfflineMirror')
            result=subprocess.run([sys.executable,'-B','mirror.py','--receipt',str(receipt),
                                   '--summary',str(summary)],cwd=mirror.ROOT,env=env,
                                   capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,1)
            data=json.loads(receipt.read_bytes())
            self.assertTrue(data['partial'])
            self.assertEqual(data['errors'][0]['code'],'E_ADAPTER_REQUIRED')
            self.assertIn('E_ADAPTER_REQUIRED',result.stderr)

    def test_record_index_invalid_receipt_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt=Path(temp)/'receipt.json'; receipt.write_bytes(b'corrupt receipt')
            result=subprocess.run([sys.executable,'-B','mirror.py','--receipt',str(receipt),
                '--record-index','INDEX_REQUESTED'],cwd=mirror.ROOT,capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,1)
            self.assertEqual(receipt.read_bytes(),b'corrupt receipt')

    def test_redaction_and_structured_error(self):
        with patch.dict(os.environ,{'GH_TOKEN':'fake-test-credential'}):
            error=mirror.MirrorError('E_GH_HTTP','fake-test-credential',stderr='Authorization: Bearer fake-test-credential',
                                    status=403,headers={'retry-after':'0','authorization':'secret'})
            payload=json.dumps(mirror.error_info(error))
            self.assertNotIn('fake-test-credential',payload)
            self.assertNotIn('secret',payload)
            self.assertIn('retry-after',payload)

    def test_fixture_cli_and_record_index(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt=Path(temp)/'receipt.json'; summary=Path(temp)/'summary.md'
            args=['--receipt',str(receipt),'--summary',str(summary)]
            result=subprocess.run([sys.executable,'-B','examples/fixture_adapter.py',*args],cwd=mirror.ROOT,
                                  capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(receipt.read_bytes())['summary']['mirrored'],2)
            result=subprocess.run([sys.executable,'-B','mirror.py',*args,'--record-index','INDEX_REQUEST_FAILED'],cwd=mirror.ROOT,
                                  capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(receipt.read_bytes())['indexRequest'],'INDEX_REQUEST_FAILED')
            self.assertIn('INDEX_REQUEST_FAILED',summary.read_text())


if __name__ == '__main__':
    try:
        unittest.main()
    except Exception as error:
        print(mirror.redact(error),file=sys.stderr)
        sys.exit(1)
