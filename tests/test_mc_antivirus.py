import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import mc_antivirus as av
import mc_upload as upload
import mc_instances as inst
import test_mc_instances as fixture
from test_mc_upload import jar,spec


class AntivirusTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.a=self.root/'a.jar';self.a.write_bytes(b'one');self.b=self.root/'b.jar';self.b.write_bytes(b'two')
        p=patch.object(av,'CACHE',self.root/'cache.sqlite3');p.start();self.addCleanup(p.stop)

    def test_status_protocol(self):
        address=self.root/'socket';errors=[]
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
            server.bind(str(address));server.listen(1);server.settimeout(4)
            def daemon():
                try:
                    with server.accept()[0] as c:
                        c.settimeout(4);data=b''
                        while not data.endswith(b'\0'):data+=c.recv(1)
                        self.assertEqual(data,b'zPING\0')
                        c.sendall(b'PONG\0')
                except BaseException as e:errors.append(e)
            t=threading.Thread(target=daemon);t.start()
            with patch.object(av,'SOCKET',address):
                self.assertEqual(av.command(b'PING'),'PONG')
            t.join(5);self.assertFalse(t.is_alive());self.assertEqual(errors,[])
        with self.assertRaises(ValueError):av.command(b'FILDES')

    def test_exact_status_and_detection(self):
        h=av.digest_file(self.a)
        def result(code,line,stderr=b''):
            return SimpleNamespace(returncode=code,stdout=(line+'\n').encode(),stderr=stderr)
        for code,line,stderr,expected in [
            (1,f'{self.a}: Heuristics.Limits.Exceeded.MaxScanTime FOUND',b'','MaxScanTime'),
            (1,f'{self.a}: Eicar-Signature FOUND',b'','Eicar-Signature'),
            (2,f'{self.a}: Not a regular file. ERROR',b'','Not a regular file'),
            (2,f'{self.a}: INSTREAM size limit exceeded. ERROR',b'','size limit exceeded'),
            (2,f'{self.a}: INSTREAM size limit exceeded. ERROR',b'connection closed','size limit exceeded'),
            (0,'something OK',b'','не завершив'),
            (2,f'{self.a}: OK',b'','не завершив'),
            (0,f'{self.a}: OK',b'error','не завершив'),
            (0,f'{self.a}: OK\n{self.a}: ERROR',b'','не завершив'),
        ]:
            with self.subTest(line=line,code=code),patch.object(av.subprocess,'run',return_value=result(code,line,stderr)):
                with self.assertRaisesRegex(av.AntivirusError,expected):av.scan_file(self.a,h,time.monotonic()+5)
        with patch.object(av.subprocess,'run',return_value=result(0,f'{self.a}: OK')) as run:
            av.scan_file(self.a,h,time.monotonic()+5)
            self.assertEqual(run.call_args.args[0],['/usr/bin/clamdscan',f'--config-file={av.CONFIG}','--stream','--no-summary',str(self.a)])
            self.assertNotIn('CURSEFORGE_API_KEY',run.call_args.kwargs['env'])
        self.a.write_bytes(b'changed')
        with patch.object(av.subprocess,'run') as run:
            with self.assertRaisesRegex(av.AntivirusError,'змінився'):av.scan_file(self.a,h,time.monotonic()+5)
            run.assert_not_called()

    def test_scan_timeout_and_changed_file(self):
        import subprocess
        h=av.digest_file(self.a)
        with patch.object(av.subprocess,'run',side_effect=subprocess.TimeoutExpired('clamdscan',1)):
            with self.assertRaisesRegex(av.AntivirusError,'час очікування'):av.scan_file(self.a,h,time.monotonic()+5)
        with patch.object(av.subprocess,'run',side_effect=FileNotFoundError):
            with self.assertRaisesRegex(av.AntivirusError,'недоступний'):av.scan_file(self.a,h,time.monotonic()+5)
        def changed(*a,**kw):
            self.a.write_bytes(b'changed')
            return SimpleNamespace(returncode=0,stdout=f'{self.a}: OK\n'.encode(),stderr=b'')
        with patch.object(av.subprocess,'run',side_effect=changed):
            with self.assertRaisesRegex(av.AntivirusError,'змінився'):av.scan_file(self.a,h,time.monotonic()+5)

    def test_cache_hash_and_generation_and_duplicate(self):
        c=self.root/'c.jar';c.write_bytes(b'one');progress=[]
        with patch.object(av,'generation',return_value=('v1',True)),patch.object(av,'scan_file') as scan:
            self.assertEqual(av.scan_files([self.a,self.b,c],lambda *a:progress.append(a)),0)
            self.assertEqual(scan.call_count,2);self.assertEqual(progress[-1],(3,3,0))
            scan.reset_mock();self.assertEqual(av.scan_files([self.a,self.b,c]),3);scan.assert_not_called()
            self.b.write_bytes(b'changed');self.assertEqual(av.scan_files([self.a,self.b,c]),2);self.assertEqual(scan.call_count,1)
        with patch.object(av,'generation',return_value=('v2',True)),patch.object(av,'scan_file') as scan:
            self.assertEqual(av.scan_files([self.a,self.b,c]),0);self.assertEqual(scan.call_count,2)

    def test_four_parallel_workers_and_uncacheable_generation(self):
        paths=[self.root/f'parallel{i}.jar' for i in range(4)]
        for i,p in enumerate(paths):p.write_bytes(str(i).encode())
        barrier=threading.Barrier(4,timeout=4)
        with patch.object(av,'generation',return_value=('no-cache',False)),patch.object(av,'scan_file',side_effect=lambda *a:barrier.wait()) as scan:
            self.assertEqual(av.scan_files(paths),0)
            self.assertEqual(av.scan_files(paths),0)
            self.assertEqual(scan.call_count,8)
        self.assertEqual(av.clean_cache('no-cache',[av.digest_file(p) for p in paths]),set())

    def test_failure_and_update_never_cached(self):
        with patch.object(av,'generation',return_value=('v1',True)),patch.object(av,'scan_file',side_effect=av.AntivirusError('FOUND')):
            with self.assertRaises(av.AntivirusError):av.scan_files([self.a])
        self.assertEqual(av.clean_cache('v1',[av.digest_file(self.a)]),set())
        with patch.object(av,'generation',side_effect=[('v1',True),('v2',True)]),patch.object(av,'scan_file'):
            with self.assertRaisesRegex(av.AntivirusError,'змінилися'):av.scan_files([self.a])
        self.assertEqual(av.clean_cache('v1',[av.digest_file(self.a)]),set())
        with patch.object(av,'generation',side_effect=av.AntivirusError('offline')),patch.object(av,'scan_file') as scan:
            with self.assertRaises(av.AntivirusError):av.scan_files([self.a])
            scan.assert_not_called()

    def test_cache_ttl_and_corrupt_db(self):
        h=av.digest_file(self.a)
        with patch.object(av.time,'time',return_value=100):av.store_clean('v1',[h])
        with patch.object(av.time,'time',return_value=100+av.CACHE_TTL+1):self.assertEqual(av.clean_cache('v1',[h]),set())
        av.CACHE.write_bytes(b'broken');self.assertEqual(av.clean_cache('v1',[h]),set());av.store_clean('v1',[h])

    def test_generation_checks_loaded_version_age_config_and_disk(self):
        conf=self.root/'clamd.conf';conf.write_text('\n'.join(f'{k} {v}' for k,v in av.REQUIRED.items()))
        db=self.root/'db';db.mkdir();daily=db/'daily.cld';daily.write_bytes(b'ClamAV-VDB:date:123:100:1:other'+b' '*500)
        version='ClamAV 1.5.4/123/'+time.strftime('%a %b %d %H:%M:%S %Y',time.localtime())
        unit=SimpleNamespace(stdout=f'InvocationID={"a"*32}\nExecMainStartTimestampMonotonic={int(time.monotonic()*1e6)}\n'.encode())
        with patch.object(av,'CONFIG',conf),patch.object(av,'DATABASES',db),patch.object(av.subprocess,'run',return_value=unit),patch.object(av,'command',return_value=version) as cmd:
            old=av.generation();self.assertTrue(old[1]);self.assertEqual(old,av.generation());daily.write_bytes(daily.read_bytes()+b'x');self.assertNotEqual(old,av.generation())
            main=db/'main.cvd';main.write_bytes(b'new database');os.utime(main,(time.time()+10,time.time()+10));self.assertFalse(av.generation()[1])
            cmd.return_value=version.replace('/123/','/124/')
            with self.assertRaisesRegex(av.AntivirusError,'оновлює бази'):av.generation()
            cmd.return_value='ClamAV 1.5.4/123/'+time.strftime('%a %b %d %H:%M:%S %Y',time.localtime(time.time()-8*86400))
            with self.assertRaisesRegex(av.AntivirusError,'застаріли'):av.generation()
            cmd.return_value=version
            original=conf.read_text()
            conf.write_text(original.replace('StreamMaxLength 256M','StreamMaxLength 25M'))
            with self.assertRaisesRegex(av.AntivirusError,'StreamMaxLength'):av.generation()
            conf.write_text(original.replace('AlertExceedsMax yes','AlertExceedsMax no'))
            with self.assertRaisesRegex(av.AntivirusError,'AlertExceedsMax'):av.generation()


class DeploymentScanTests(unittest.TestCase):
    setUp=fixture.InstanceTests.setUp
    def test_uploaded_files_are_queued_and_failure_prevents_build(self):
        import json
        with patch.object(inst.catalog,'loader_versions',return_value=['0.16.14']),patch.object(upload,'scan_directory') as scan:
            r=self.client.post('/minecraft/instances/custom',data={'spec':json.dumps(spec().model_dump())},files=[('files',('a.jar',jar()))])
            self.assertEqual(r.status_code,202,r.text);scan.assert_not_called()
        slot=inst.SLOTS[0];self.assertTrue((inst.CONTROL/slot/'uploads'/'a.jar').is_file())
        with patch.object(upload,'scan_directory',side_effect=upload.UploadError('a.jar: Heuristics.Limits.Exceeded.MaxScanTime')),patch.object(inst.catalog,'prepare') as prepare,patch.object(inst,'ensure_java') as java,patch.object(inst,'ctl') as ctl:
            inst.run_job(slot,'start')
            prepare.assert_not_called();java.assert_not_called();ctl.assert_not_called()
        self.assertEqual(inst.record(slot)['status'],'failed');self.assertIn('MaxScanTime',inst.record(slot)['error']);self.assertEqual(inst.record(slot)['steps'][-1]['status'],'failed');self.assertFalse(inst.record(slot)['ready'])
        self.assertTrue((inst.CONTROL/slot/'uploads'/'a.jar').is_file())

    def test_compatibility_warnings_are_persisted_and_never_bypass_antivirus(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'a.jar').write_bytes(jar(data=json.dumps({'depends':{'minecraft':'1.20.1'}})))
            inst.create_instance(spec(),root)
        slot=inst.SLOTS[0]
        def scan(directory,progress):
            self.assertIn('1.20.1',inst.record(slot)['compatibility_warnings'][0])
            raise upload.UploadError('ClamAV: blocked')
        with patch.object(upload,'scan_directory',side_effect=scan) as av_scan,patch.object(inst.catalog,'prepare') as prepare,patch.object(inst,'ctl') as ctl:
            inst.run_job(slot,'start')
            av_scan.assert_called_once();prepare.assert_not_called();ctl.assert_not_called()
        self.assertEqual(inst.record(slot)['status'],'failed')
        self.assertEqual(inst.record(slot)['error'],'ClamAV: blocked')
        self.assertFalse(inst.record(slot)['ready'])
        self.assertIn('1.20.1',inst.record(slot)['compatibility_warnings'][0])

    def test_progress_success_precedes_prepare(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'a.jar').write_bytes(jar(data='{"depends":{"minecraft":"1.20.1"}}'));inst.create_instance(spec(),root)
        slot=inst.SLOTS[0]
        def scan(directory,progress):progress(1,1,1);return 1
        def prepare(*a):
            self.assertIn('1.20.1',inst.record(slot)['compatibility_warnings'][0])
            self.assertEqual(inst.record(slot)['steps'][1],{'name':'Антивірусна перевірка ClamAV (кеш: 1)','status':'verified'})
            raise ValueError('test stop after scanning')
        with patch.object(upload,'scan_directory',side_effect=scan),patch.object(inst.mc,'server_metadata',return_value=({},21)),patch.object(inst,'ensure_java',return_value=('/java',False)),patch.object(inst.catalog,'prepare',side_effect=prepare) as prep:
            inst.run_job(slot,'start');prep.assert_called_once()
        self.assertEqual(inst.record(slot)['error'],'test stop after scanning')

if __name__=='__main__':unittest.main()
