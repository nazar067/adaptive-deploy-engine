import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from fastapi.testclient import TestClient
from pydantic import ValidationError
import main
import mc_catalog as cat
import mc_instances as inst
import mc_upload as u


def jar(marker='fabric.mod.json',data=None):
    out=io.BytesIO()
    if data is None:data=json.dumps({'id':'demo','environment':'*','depends':{'minecraft':'1.21.1'}})
    with zipfile.ZipFile(out,'w') as z:
        z.writestr(marker,data);z.writestr('example/Test.class',b'example')
    return out.getvalue()


def spec(**kw):
    values=dict(name='Example',version='1.21.1',loader='fabric',loader_version='0.16.14',port=25567,accept_eula=True,custom_upload=True)
    values.update(kw);return inst.Spec(**values)


class UploadTests(unittest.TestCase):
    def test_multiple_files_and_deferred_scan(self):
        with tempfile.TemporaryDirectory() as d,patch.object(u,'scan_directory') as scan:
            root=Path(d)
            files=[SimpleNamespace(filename=n,file=io.BytesIO(jar())) for n in ('a.jar','b.jar')]
            u.receive_files(files,root,spec())
            self.assertEqual(sorted(x.name for x in root.iterdir()),['a.jar','b.jar'])
            scan.assert_not_called()
            self.assertEqual([x.name for x in u.validate_directory(root,spec())],['a.jar','b.jar'])

    def test_fabric_mismatch_and_wrong_loader(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.jar';p.write_bytes(jar())
            warnings=[]
            u.inspect_jar(p,'fabric','1.20.1','0.16.14',warnings=warnings)
            self.assertIn('1.21.1',warnings[-1])
            u.inspect_jar(p,'forge','1.21.1','52.0.1',warnings=warnings)
            self.assertIn('завантажувач',warnings[-1])
            p.write_bytes(jar(data=json.dumps({'environment':'client'})))
            u.inspect_jar(p,'fabric','1.21.1','0.16.14',warnings=warnings)
            self.assertIn('лише для клієнта',warnings[-1])
            p.write_bytes(b'not a zip')
            with self.assertRaises(u.UploadError):u.inspect_jar(p,'fabric','1.21.1','0.16.14')

    def test_maven_range(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.jar';p.write_bytes(jar('META-INF/neoforge.mods.toml','[[dependencies.example]]\nmodId="minecraft"\ntype="required"\nversionRange="[1.21.1,1.22)"'))
            u.inspect_jar(p,'neoforge','1.21.1','21.1.1')
            warnings=[]
            u.inspect_jar(p,'neoforge','1.20.1','21.1.1',warnings=warnings)
            self.assertIn('1.21.1',warnings[-1])
        self.assertFalse(u.maven_mismatch('[1.21,)', '1.21.1'))
        self.assertTrue(u.maven_mismatch('(1.21,1.22]', '1.21'))
        self.assertTrue(u.maven_mismatch('[1.21.1]', '1.21.2'))

    def test_exclusive_upper_bound_is_warning_not_rejection(self):
        # Reproduces the supplied Explorer's Compass 3.4.0 NeoForge metadata.
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'ExplorersCompass-1.21.1-3.4.0-neoforge.jar'
            p.write_bytes(jar('META-INF/neoforge.mods.toml',
                '[[mods]]\nmodId="explorerscompass"\nversion="1.21.1-3.4.0-neoforge"\n'
                '[[dependencies.explorerscompass]]\nmodId="minecraft"\ntype="required"\n'
                'versionRange="[1.21,1.21.1)"\nside="BOTH"'))
            before=p.read_bytes();warnings=[]
            self.assertEqual(u.validate_directory(Path(d),spec(loader='neoforge',loader_version='21.1.1'),warnings=warnings),[p])
            self.assertEqual(warnings,[p.name+': потрібна інша версія minecraft: [1.21,1.21.1), вибрано 1.21.1.'])
            self.assertTrue(u.maven_mismatch('[1.21,1.21.1)','1.21.1'))
            self.assertEqual(before,p.read_bytes())

    def test_unknown_metadata_still_checks_crc_and_paths(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'unknown.jar'
            with zipfile.ZipFile(p,'w') as z:z.writestr('example.class',b'UNIQUE_CONTENT_123')
            warnings=[]
            u.inspect_jar(p,'fabric','1.21.1','0.16.14',warnings=warnings)
            self.assertIn('немає метаданих',warnings[-1])
            p.write_bytes(p.read_bytes().replace(b'UNIQUE_CONTENT_123',b'UNIQUE_CONTENT_456'))
            with self.assertRaises(u.UploadError):u.inspect_jar(p,'fabric','1.21.1','0.16.14',warnings=[])
            with zipfile.ZipFile(p,'w') as z:z.writestr('../outside',b'bad')
            with self.assertRaises(u.UploadError):u.inspect_jar(p,'fabric','1.21.1','0.16.14',warnings=[])
            p.write_bytes(jar(data='invalid JSON'))
            with self.assertRaises(u.UploadError):u.inspect_jar(p,'fabric','1.21.1','0.16.14',warnings=[])

    def test_warnings_are_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.jar';p.write_bytes(jar())
            warnings=[]
            with patch.object(u,'MAX_COMPATIBILITY_WARNINGS',2):
                for _ in range(10):u.inspect_jar(p,'forge','1.21.1','52.0.1',warnings=warnings)
            self.assertEqual(len(warnings),3)
            self.assertIn('ліміт відображення',warnings[-1])

    def test_bad_path_duplicate_and_expansion(self):
        for n in ('../bad.jar','a.exe','/a.jar','x\\y.jar'):
            with self.assertRaises(u.UploadError):u.filename(n)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'bad.jar'
            with zipfile.ZipFile(p,'w') as z:z.writestr('../outside',b'bad')
            with self.assertRaises(u.UploadError):u.inspect_jar(p,'fabric','1.21.1','0.16.14')
            p.write_bytes(jar())
            with self.assertRaises(u.UploadError):u.inspect_jar(p,'fabric','1.21.1','0.16.14',1)

    def test_antivirus_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(u.mc_antivirus,'scan_files',side_effect=u.mc_antivirus.AntivirusError('MaxScanTime')):
                with self.assertRaisesRegex(u.UploadError,'MaxScanTime'):u.scan_directory(Path(d))
            with patch.object(u.mc_antivirus,'scan_files',side_effect=FileNotFoundError):
                with self.assertRaises(u.UploadError):u.scan_directory(Path(d))

    def test_neoforge_version_list_both_numbering_formats(self):
        xml=b'<metadata><versioning><versions><version>21.1.2</version><version>21.2.1</version><version>26.4.0.3-beta</version><version>26.4.1.1</version></versions></versioning></metadata>'
        with patch.object(cat,'raw',return_value=xml):
            self.assertEqual(cat.loader_versions('1.21.1','neoforge'),['21.1.2'])
            self.assertEqual(cat.loader_versions('26.4','neoforge'),['26.4.0.3-beta'])
        self.assertEqual(spec(loader='neoforge',loader_version='21.1.2',memory_mb=16384).memory_mb,16384)
        self.assertEqual(inst.max_heap({'max_heap_mb':16384}),16384)
        with self.assertRaises(ValidationError):spec(loader='vanilla')
        with self.assertRaises(ValidationError):spec(pack={'provider':'curseforge','project_id':'1','version_id':'2'})

    def test_multipart_and_json_bypass(self):
        client=TestClient(main.app)
        with patch.object(inst,'enabled',return_value={'enabled':True}),patch.object(inst,'validate_and_create',return_value={'id':'abc'}) as validate:
            s=spec().model_dump()
            self.assertEqual(client.post('/minecraft/instances',json=s).status_code,400)
            response=client.post('/minecraft/instances/custom',data={'spec':json.dumps(s)},files=[('files',('a.jar',jar())),('files',('b.jar',jar()))])
            self.assertEqual(response.status_code,202,response.text)
            self.assertEqual(len(validate.call_args.args[1]),2)
            self.assertEqual(client.post('/minecraft/instances/custom',json=s).status_code,415)
            with patch.object(inst,'validate_and_create',side_effect=u.UploadError('bad file')):
                response=client.post('/minecraft/instances/custom',data={'spec':json.dumps(s)},files=[('files',('a.jar',jar()))])
                self.assertEqual(response.json()['detail'],'bad file')

    def test_scan_before_create(self):
        with patch.object(inst,'enabled',return_value={'enabled':True}),patch.object(cat,'loader_versions',return_value=['0.16.14']),patch.object(u,'receive_files',side_effect=u.UploadError('virus')),patch.object(inst,'create_instance') as create:
            with self.assertRaises(u.UploadError):inst.validate_and_create(spec(),[])
            create.assert_not_called()

    def test_prepare_copies_scanned_files_and_hashes(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'payload';root.mkdir();uploads=root.parent/'uploads';uploads.mkdir()
            (uploads/'a.jar').write_bytes(jar());(uploads/'b.jar').write_bytes(jar())
            def fake_download(self,url,dest,*a,**kw):dest.write_bytes(b'fabric launcher')
            with patch.object(cat.mc,'server_metadata',return_value=({},21)),patch.object(cat.mc,'download_jar',side_effect=lambda p,a:p.write_bytes(b'vanilla')),patch.object(cat,'loader_versions',return_value=['0.16.14']),patch.object(cat,'get',return_value=[{'version':'1.0','stable':True}]),patch.object(cat.Payload,'download',new=fake_download):
                plan=cat.prepare(spec(),root)
                self.assertEqual(plan['args'],['-jar','fabric.jar'])
                self.assertEqual(plan['payload_sha256']['mods/a.jar'],hashlib.sha256(jar()).hexdigest())
                self.assertEqual((root/'mods/b.jar').read_bytes(),jar())

    def test_stale_logs_do_not_mark_ready(self):
        with patch.object(inst,'admin_helper',return_value=[{'time':1234,'message':'Done (1s)! For help'},{'time':2345,'message':'Incompatible mods found!'}]) as helper:
            self.assertEqual(inst.recent_start_logs('minecraft-01',2000),['Incompatible mods found!'])
            helper.assert_called_once_with('logs','minecraft-01',2)

    def test_runtime_diagnostic(self):
        with patch.object(inst,'admin_helper',return_value=[{'message':'Incompatible mods found!'}]):
            self.assertIn('Несумісні моди',inst.startup_diagnostic('minecraft-01',0,spec()))
        with patch.object(inst,'admin_helper',return_value=[{'message':'java.lang.OutOfMemoryError'}]):
            self.assertIn('Недостатньо RAM',inst.startup_diagnostic('minecraft-01',0,spec()))

if __name__=='__main__':unittest.main()
