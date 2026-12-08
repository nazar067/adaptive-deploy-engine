import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch, Mock
from fastapi.testclient import TestClient
from pydantic import ValidationError
import main
import mc_catalog as cat
import mc_instances as m
import mc_runtime as runtime
import mc_worker as worker


def spec(**kw):
    return dict(name='Survival',version='1.21.1',loader='vanilla',port=25566,accept_eula=True,**kw)

class InstanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.control=self.root/'control';self.work=self.root/'work';self.control.mkdir();self.work.mkdir()
        for s in ('minecraft',*m.SLOTS):
            (self.control/s).mkdir();(self.work/s).mkdir()
        self.cfg=self.root/'config.json';self.cfg.write_text(json.dumps({'minecraft':{'enabled':True,'port':25565,'port_min':25565,'port_max':25575},'website':{'port':18771}}))
        self.exec=Mock()
        for name,value in [('CONTROL',self.control),('WORK',self.work),('CONFIG',self.cfg),('executor',self.exec),('working',set()),('state',Mock(return_value='inactive'))]:
            p=patch.object(m,name,value);p.start();self.addCleanup(p.stop)
        p=patch.object(m.mc,'port_free',return_value=True);p.start();self.addCleanup(p.stop)
        self.client=TestClient(main.app)
    def create(self,**changes):
        body=spec();body.update(changes)
        return self.client.post('/minecraft/instances',json=body)
    def test_create_two_and_reserve(self):
        a=self.create();self.assertEqual(a.status_code,202,a.text)
        self.assertEqual(self.create(name='Second').status_code,409)
        b=self.create(name='Second',port=25567);self.assertEqual(b.status_code,202,b.text)
        self.assertNotEqual(a.json()['id'],b.json()['id']);self.assertEqual(m.reserved_ports(),{25566,25567})
        self.assertEqual([x['slot'] for x in self.client.get('/minecraft/instances').json()],['minecraft-01','minecraft-02'])
    def test_legacy_port_reserved_when_stopped(self):
        (self.control/'minecraft'/'active.json').write_text(json.dumps({'request':{'port':25566}}))
        self.assertEqual(self.create().status_code,409)
    def test_stop_and_delete_require_identity(self):
        ident=self.create().json()['id'];m.working.clear()
        self.assertEqual(self.client.post(f'/minecraft/instances/{ident}/stop',json={}).status_code,202)
        m.working.clear()
        self.assertEqual(self.client.post(f'/minecraft/instances/{ident}/delete',json={'name':'wrong'}).status_code,400)
        self.assertEqual(self.client.post(f'/minecraft/instances/{ident}/delete',json={'name':'Survival'}).status_code,202)
        self.assertEqual(self.client.post('/minecraft/instances/../stop',json={}).status_code,404)
    def test_vanilla_mods_rejected(self):
        s=spec(mods=[dict(provider='modrinth',project_id='a',version_id='b')])
        self.assertEqual(self.client.post('/minecraft/instances',json=s).status_code,422)
    def test_mod_listing_no_symlinks(self):
        slot=m.SLOTS[0];data=self.work/slot/'data';data.mkdir();mods=data/'mods';mods.mkdir()
        (mods/'a.jar').write_bytes(b'jar');(mods/'b.jar').symlink_to('/etc/passwd');(mods/'c.txt').write_text('text')
        self.assertEqual(m.installed_mods(slot),['a.jar']);(mods/'a.jar').unlink();(mods/'b.jar').unlink();(mods/'c.txt').unlink();mods.rmdir();mods.symlink_to(self.root)
        self.assertEqual(m.installed_mods(slot),[])
    def test_delete_job_releases_port(self):
        ident=self.create().json()['id'];slot=m.SLOTS[0]
        with patch.object(m,'ctl') as ctl,patch.object(m,'admin_helper',return_value='removed') as firewall:m.run_job(slot,'delete')
        firewall.assert_called_once_with('firewall','remove',25566,ident)
        self.assertEqual(m.reserved_ports(),set());self.assertIsNone(m.record(slot));self.assertEqual(ctl.call_count,2)
    def test_ready_start_skips_install_and_download(self):
        self.create();slot=m.SLOTS[0];m.update(slot,ready=True,java_major=21)
        with patch.object(m,'ensure_java',return_value=('/usr/bin/java',False)),patch.object(m,'ctl'),patch.object(m,'check_ready'),patch.object(m.catalog,'prepare') as prepare,patch.object(m,'admin_helper',return_value='added') as firewall:
            m.run_job(slot,'start')
        self.assertEqual(m.record(slot)['status'],'succeeded');prepare.assert_not_called()
        firewall.assert_called_once_with('firewall','add',25566,m.record(slot)['id'])
        self.assertIn('skipped',[s['status'] for s in m.record(slot)['steps']])

class ProviderTests(unittest.TestCase):
    def test_safe_paths(self):
        for p in ('../etc/passwd','/mods/a.jar','mods/../../x.jar','mods/a\\b.jar','mods/a.sh','libraries/a.jar','mods//a.jar'):
            with self.subTest(p=p),self.assertRaises(cat.CatalogError):cat.content_path(p)
        self.assertEqual(cat.content_path('config/a/b.toml'),Path('config/a/b.toml'))
    def test_checksum(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);payload=cat.Payload(p);raw=b'mod';payload.write(io.BytesIO(raw),p/'ok',{'sha512':hashlib.sha512(raw).hexdigest()},len(raw))
            with self.assertRaises(cat.CatalogError):payload.write(io.BytesIO(raw),p/'bad',{'sha1':'0'*40},len(raw))
    def test_modrinth_pack_server_filter_and_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);root=p/'payload';root.mkdir();tmp=p/'tmp';tmp.mkdir();data=b'jar';sha=hashlib.sha512(data).hexdigest()
            index={'formatVersion':1,'game':'minecraft','dependencies':{'minecraft':'1.21.1','fabric-loader':'0.16.0'},'files':[{'path':'mods/server.jar','env':{'server':'required'},'hashes':{'sha512':sha},'downloads':['https://cdn.modrinth.com/x'],'fileSize':3},{'path':'mods/client.jar','env':{'server':'unsupported'}}]}
            def fake_archive(payload,file,dest):
                with zipfile.ZipFile(dest,'w') as z:
                    z.writestr('modrinth.index.json',json.dumps(index));z.writestr('overrides/config/a.toml','common');z.writestr('server-overrides/config/a.toml','server');z.writestr('client-overrides/config/b.toml','client')
            def fake_download(url,dest,hashes,size,**kw):payload.write(io.BytesIO(data),dest,hashes,size)
            payload=cat.Payload(root);ref=m.Reference(provider='modrinth',project_id='a',version_id='b')
            with patch.object(cat,'compatible_mr',return_value=({}, {'files':[{'filename':'x.mrpack'}]})),patch.object(cat,'mr_download',side_effect=fake_archive),patch.object(payload,'download',side_effect=fake_download):
                self.assertEqual(cat.install_pack(payload,ref,'1.21.1','fabric',tmp),'0.16.0')
            self.assertTrue((root/'mods/server.jar').is_file());self.assertFalse((root/'mods/client.jar').exists());self.assertEqual((root/'config/a.toml').read_text(),'server');self.assertFalse((root/'config/b.toml').exists())
    def test_curseforge_pack_requires_server_pack(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);root=p/'payload';root.mkdir();tmp=p/'tmp';tmp.mkdir();payload=cat.Payload(root)
            ref=m.Reference(provider='curseforge',project_id='123',version_id='456')
            manifest={'manifestVersion':1,'minecraft':{'version':'1.21.1','modLoaders':[{'id':'forge-52.1.0','primary':True}]}}
            def fake_download(payload,file,dest):
                with zipfile.ZipFile(dest,'w') as z:
                    if dest.name=='pack.zip':z.writestr('manifest.json',json.dumps(manifest))
                    else:z.writestr('pack/mods/test.jar',b'jar');z.writestr('pack/config/test.toml','config');z.writestr('pack/start.sh','do not execute')
            with patch.object(cat,'compatible_cf',return_value=({}, {'serverPackFileId':789})),patch.object(cat,'cf_file',return_value={}),patch.object(cat,'cf_download',side_effect=fake_download):
                self.assertEqual(cat.install_pack(payload,ref,'1.21.1','forge',tmp),'52.1.0')
            self.assertTrue((root/'mods/test.jar').is_file());self.assertFalse((root/'start.sh').exists())
    def test_pack_properties_auth_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'server.properties';p.write_text('online-mode=false\nenable-rcon=true\nserver-port=99\nlevel-type=flat\nlevel-name=../escape\n')
            worker.pack_properties(p);s=p.read_text();self.assertIn('level-type=flat',s);self.assertIn('online-mode=true',s);self.assertIn('enable-rcon=false',s);self.assertNotIn('server-port',s);self.assertNotIn('../escape',s)
    def test_worker_stages_vanilla_without_touching_existing_world(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);control=p/'control';control.mkdir();slot=m.SLOTS[0];c=control/slot;c.mkdir();payload=c/'payload';payload.mkdir();work=p/'work';work.mkdir();jar=b'minecraft';(payload/'server.jar').write_bytes(jar)
            plan={'java_major':21,'loader_version':None,'args':['-jar','server.jar'],'payload_sha256':{'server.jar':hashlib.sha256(jar).hexdigest()}}
            (c/'plan.json').write_text(json.dumps({'id':'test','spec':spec(),'plan':plan}))
            cfg={'port_min':25565,'port_max':25575,'bind_address':'127.0.0.1'}
            with patch.object(worker,'CONTROL',control),patch.object(worker,'find_java',return_value='/java'):
                worker.build(slot,work,cfg);(work/'data'/'world').mkdir();(work/'data'/'world'/'level.dat').write_bytes(b'world')
                worker.build(slot,work,cfg)
            self.assertEqual((work/'data'/'world'/'level.dat').read_bytes(),b'world');self.assertIn('server-port=25566',(work/'data'/'server.properties').read_text())
    def test_provider_rejects_other_hosts(self):
        with self.assertRaises(cat.CatalogError):cat.open_url('https://localhost/a',cat.DOWNLOAD_HOSTS,'secret')
    def test_java_install_only_allowlisted(self):
        with patch.object(runtime,'find_java',side_effect=[ValueError('missing'),'/java']),patch.object(runtime.subprocess,'run') as run:
            self.assertEqual(runtime.ensure_java({},25),('/java',True));self.assertEqual(run.call_args.args[0][-2:],['/usr/local/sbin/adaptive-install-java','25'])
        with patch.object(runtime,'find_java',side_effect=ValueError('missing')),patch.object(runtime.subprocess,'run') as run:
            with self.assertRaises(ValueError):runtime.ensure_java({},999)
            run.assert_not_called()
    def test_worker_clean_does_not_follow_links(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);work=root/'work';work.mkdir();target=root/'target';target.mkdir();(target/'safe').write_text('x');(work/'link').symlink_to(target);(work/'data').mkdir();(work/'data'/'file').write_text('x')
            worker.clean(work);self.assertEqual(list(work.iterdir()),[]);self.assertTrue((target/'safe').is_file())

if __name__=='__main__':unittest.main()
