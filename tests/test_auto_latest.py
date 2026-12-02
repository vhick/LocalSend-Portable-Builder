import importlib.util
import hashlib
import json
import sys
import types
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

spec = importlib.util.spec_from_file_location('localsend_auto_latest', Path(__file__).resolve().parents[1]/'builder/auto_latest.py')
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
DIGEST = '1b131a225e30bb46c7b4ffee23577716b2d0605108aded27899375033ff69abc'


def upstream(arch='x64'):
    name = 'LocalSend-1.19.0-windows-'+a.ARCH[arch]+'.zip'
    return {'tag_name':'v1.19.0','draft':False,'prerelease':False,'assets':[{'name':name, 'browser_download_url':f'https://github.com/localsend/localsend/releases/download/v1.19.0/{name}','digest':'sha256:'+DIGEST,'size':100,'state':'uploaded'}]}


def pe(machine=0x8664):
    buf = bytearray(256)
    buf[:2] = b'MZ'
    struct.pack_into('<I',buf,60,128)
    buf[128:132] = b'PE\0\0'
    struct.pack_into('<H',buf,132,machine)
    return bytes(buf)


def fixture(path, version='1.19.0', arch='x64', extras=None):
    files = {'LocalSendPortable.exe':pe(0x14c), 'App/LocalSend/localsend_app.exe':pe({'x64':0x8664,'arm64':0xaa64}[arch]), 'App/AppInfo/appinfo.ini':f'[Details]\nAppID={a.APP_ID}\n[Version]\nPackageVersion={version}.0\nDisplayVersion={version}\n[Control]\nStart=LocalSendPortable.exe\n', 'Other/Source/build-info.txt':f'Version: {version}\nArchitecture: {arch}\nVerified official ZIP SHA256: {DIGEST}\n'}
    for name in ('App/LocalSend/flutter_windows.dll','App/LocalSend/rust_lib_localsend_app.dll','App/LocalSend/data/flutter_assets/AssetManifest.bin','App/AppInfo/appicon.ico','Other/Source/LICENSE.txt','Data/Settings/README.txt'):
        files[name] = b'fixture'
    files.update(extras or {})
    with zipfile.ZipFile(path,'w') as z:
        for name, data in files.items():
            z.writestr(a.ROOT+'/'+name, data)


class AutoLatestTests(unittest.TestCase):
    def test_stable_version(self):
        self.assertEqual(a.version_number('v1.19.0'),'1.19.0')
    def test_reject_beta_and_bad_versions(self):
        for value in ('1.19.0-beta','v1.2','01.2.3','1.2.65536','latest','1.2.3\n'):
            with self.subTest(value=value), self.assertRaises(ValueError): a.version_number(value)
    def test_release_assets(self):
        for arch in a.ARCH:
            self.assertEqual(a.resolve_asset(upstream(arch),'',arch),('1.19.0',DIGEST))
    def test_reject_bad_digest(self):
        r=upstream(); r['assets'][0]['digest']=''
        with self.assertRaises(ValueError): a.resolve_asset(r,'','x64')
    def test_reject_prerelease(self):
        r=upstream(); r['prerelease']=True
        with self.assertRaises(ValueError): a.resolve_asset(r,'','x64')
    def test_reject_wrong_version(self):
        with self.assertRaises(ValueError): a.resolve_asset(upstream(),'1.18.2','x64')
    def test_reject_wrong_url(self):
        r=upstream(); r['assets'][0]['browser_download_url']='https://example.org/file.zip'
        with self.assertRaises(ValueError): a.resolve_asset(r,'','x64')
    def test_tag_and_engine_revision(self):
        m=a.metadata('1.19.0','x64','official','r2')
        self.assertEqual(m['tag'],'portable-v1.19.0-localsend-x64-official-r2')
        self.assertEqual(m['paf'],'LocalSendPortable_1.19.0.0_official-r2.paf.exe')
        self.assertNotEqual(m['tag'],a.metadata('1.19.0','arm64','official','r2')['tag'])
    def test_reject_bad_revision(self):
        with self.assertRaises(ValueError): a.metadata('1.19.0','x64','official','r0')
    def test_duplicate_release(self):
        m=a.metadata('1.19.0','x64','custom-nsis','r1')
        r={'draft':False,'prerelease':False,'tag_name':m['tag'],'name':m['title'],'body':a.MARKER,'assets':[{'name':n,'size':99,'state':'uploaded'} for n in (m['zip'],m['paf'],'SHA256SUMS.txt')]}
        self.assertTrue(a.existing_release(r,m))
        r['assets'].pop()
        with self.assertRaises(ValueError): a.existing_release(r,m)
    def test_discover_modes(self):
        for event,publish,expect in [('schedule','false','false'),('workflow_dispatch','false','true'),('workflow_dispatch','true','true')]:
            with self.subTest(event=event,publish=publish), tempfile.TemporaryDirectory() as d:
                out=Path(d)/'output'; summary=Path(d)/'summary'
                env={'GITHUB_EVENT_NAME':event,'GITHUB_REPOSITORY':'vhick/LocalSend-Portable-Builder','GITHUB_OUTPUT':str(out),'GITHUB_STEP_SUMMARY':str(summary),'INPUT_PUBLISH':publish}
                with patch.dict(os.environ,env,clear=True), patch.object(a,'api',side_effect=[upstream(),None,None]): a.discover()
                self.assertIn('build='+expect,out.read_text().splitlines())
    def test_zip_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.zip'; fixture(p); a.validate_zip(p,'1.19.0','x64',DIGEST)
    def test_zip_reject_version_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.zip'; fixture(p,version='1.18.2')
            with self.assertRaises(ValueError): a.validate_zip(p,'1.19.0','x64',DIGEST)
    def test_zip_reject_private_settings(self):
        for name in ('Data/Settings/settings.json','App/LocalSend/settings.json','Data/Received Files/private.txt'):
            with tempfile.TemporaryDirectory() as d:
                p=Path(d)/'test.zip'; fixture(p,extras={name:'{}'})
                with self.assertRaises(ValueError): a.validate_zip(p,'1.19.0','x64',DIGEST)
    def test_zip_reject_traversal(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.zip'; fixture(p,extras={'../outside.txt':'bad'})
            with self.assertRaises(ValueError): a.validate_zip(p,'1.19.0','x64',DIGEST)
    def test_zip_reject_arch_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.zip'; fixture(p,extras={'App/LocalSend/localsend_app.exe':pe(0xaa64)})
            with self.assertRaises(ValueError): a.validate_zip(p,'1.19.0','x64',DIGEST)
    def test_zip_reject_digest_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.zip'; fixture(p)
            with self.assertRaises(ValueError): a.validate_zip(p,'1.19.0','x64','0'*64)

    def test_staging_and_final_provenance(self):
        with tempfile.TemporaryDirectory() as d:
            old = Path.cwd()
            try:
                os.chdir(d)
                src=Path('original.zip'); fixture(src)
                stub=types.SimpleNamespace(build=lambda *args: src, verify_archive=lambda path: None)
                with patch.dict(sys.modules, {'build_portable':stub}):
                    a.stage('1.19.0','x64','official','r1',DIGEST)
                stage=Path('autolatest-stage/LocalSendPortable')
                self.assertIn('<body>', (stage/'help.html').read_text())
                self.assertIn('CloseEXE=localsend_app.exe', (stage/'Other/Source/installer.ini').read_text())
                m=a.metadata('1.19.0','x64','official','r1')
                paf=Path('autolatest-dist')/m['paf']
                paf.write_bytes(pe())
                provenance={'app_id':a.APP_ID,'version':'1.19.0.0','engine':'official','folder':a.ROOT,'sha256':hashlib.sha256(paf.read_bytes()).hexdigest()}
                sidecar=Path(str(paf)+'.json'); sidecar.write_text(json.dumps(provenance))
                a.verify_outputs('1.19.0','x64','official','r1',DIGEST)
                provenance['sha256']='0'*64; sidecar.write_text(json.dumps(provenance))
                with self.assertRaises(ValueError): a.verify_outputs('1.19.0','x64','official','r1',DIGEST)
            finally:
                os.chdir(old)

if __name__=='__main__': unittest.main()
