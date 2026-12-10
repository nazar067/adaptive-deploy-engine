import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from fastapi.testclient import TestClient
import main
import mc_catalog as cat
import mc_instances as inst
import mc_upload as upload
import mc_worker as worker


def metadata(*coords):
    return ('<metadata><versioning><versions>'+''.join(f'<version>{c}</version>' for c in coords)+'</versions></versioning></metadata>').encode()


def runnable(path):
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('META-INF/MANIFEST.MF','Manifest-Version: 1.0\nMain-Class: net.minecraftforge.fml.relauncher.ServerLaunchWrapper\n\n')


class LegacyForgeTests(unittest.TestCase):
    def test_catalog_normalizes_legacy_suffix_and_deduplicates(self):
        xml=metadata('1.7.10-10.13.4.1614','1.7.10-10.13.4.1558-1.7.10','1.7.10-10.13.4.1614-1.7.10',
                     '1.8.9-11.15.1.2318-1.8.9','1.12.2-14.23.5.2860','1.16.5-36.2.42','1.17.1-37.1.1','1.20.1-47.4.0','1.7.2-10.12.2.1147')
        with patch.object(cat,'raw',return_value=xml):
            for game,expected in [('1.7.10',['10.13.4.1614','10.13.4.1558']),('1.8.9',['11.15.1.2318']),('1.12.2',['14.23.5.2860']),('1.16.5',['36.2.42']),('1.17.1',['37.1.1']),('1.20.1',['47.4.0']),('1.7.2',[])]:
                self.assertEqual(cat.loader_versions(game,'forge'),expected,game)
            with patch.object(inst,'enabled',return_value={'enabled':True}):
                r=TestClient(main.app).get('/minecraft/instances/loaders?loader=forge&version=1.7.10')
                self.assertEqual(r.json(),['10.13.4.1614','10.13.4.1558'])

    def test_official_installer_coordinate_and_log4j_pin(self):
        cases=[('1.7.10','10.13.4.1614','1.7.10-10.13.4.1614-1.7.10','log4j2_17-111.xml',8),
               ('1.12.2','14.23.5.2860','1.12.2-14.23.5.2860','log4j2_112-116.xml',8),
               ('1.16.5','36.2.42','1.16.5-36.2.42','log4j2_112-116.xml',8),
               ('1.17.1','37.1.1','1.17.1-37.1.1',None,16),
               ('1.20.1','47.4.0','1.20.1-47.4.0',None,17)]
        for game,version,coord,log4j,java in cases:
            with self.subTest(game=game), tempfile.TemporaryDirectory() as d:
                root=Path(d)/'payload';root.mkdir();calls=[]
                def raw(url):return metadata(coord) if url.endswith('metadata.xml') else b'a'*40
                def download(self,url,dest,hashes=None,**kw):calls.append((url,hashes,kw));dest.write_bytes(b'fixture')
                spec=SimpleNamespace(version=game,loader='forge',loader_version=version,pack=None,mods=[])
                with patch.object(cat,'raw',side_effect=raw),patch.object(cat.mc,'server_metadata',return_value=({},java)),patch.object(cat.mc,'download_jar',side_effect=lambda p,a:p.write_bytes(b'vanilla')),patch.object(cat.Payload,'download',new=download):
                    plan=cat.prepare(spec,root)
                self.assertEqual(plan['java_major'],java)
                self.assertEqual(calls[0][0],f'{cat.FORGE}/{coord}/forge-{coord}-installer.jar')
                self.assertEqual(calls[0][1],{'sha1':'a'*40})
                if log4j:
                    self.assertEqual(plan['args'],['-jar','adaptive-forge-server.jar'])
                    self.assertEqual(plan['legacy_forge']['coordinate'],coord)
                    self.assertEqual(plan['legacy_forge']['log4j_arg'],'-Dlog4j.configurationFile='+log4j)
                    self.assertEqual(calls[1][1],{'sha1':cat.LEGACY_LOG4J[log4j]})
                    self.assertIn(log4j,plan['payload_sha256'])
                else:
                    self.assertNotIn('legacy_forge',plan)
                    self.assertEqual(plan['args'],['@libraries/net/minecraftforge/forge/'+coord+'/unix_args.txt'])

    def test_installer_fallback_only_for_404(self):
        coord='1.7.10-10.13.4.1614';suffix=coord+'-1.7.10'
        with tempfile.TemporaryDirectory() as d:
            payload=cat.Payload(Path(d))
            with patch.object(cat,'raw',side_effect=[metadata(coord,suffix),cat.CatalogError('Provider HTTP 404'),b'a'*40]),patch.object(payload,'download') as download:
                self.assertEqual(cat.forge_installer(payload,'1.7.10','10.13.4.1614'),coord)
                self.assertIn(coord+'/forge-'+coord,download.call_args.args[0])
            with patch.object(cat,'raw',side_effect=[metadata(coord,suffix),cat.CatalogError('Provider HTTP 403')]),patch.object(payload,'download') as download:
                with self.assertRaisesRegex(cat.CatalogError,'403'):cat.forge_installer(payload,'1.7.10','10.13.4.1614')
                download.assert_not_called()
            with patch.object(cat,'raw',return_value=metadata(suffix)),patch.object(payload,'download'):
                with self.assertRaises(cat.CatalogError):cat.forge_installer(payload,'1.7.10','99.0.0')

    def test_legacy_mod_metadata_and_coremods(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'legacy.jar'
            def write(data):
                with zipfile.ZipFile(p,'w') as z:
                    for n,v in data.items():z.writestr(n,v)
            write({'mcmod.info':json.dumps([{'modid':'example','mcversion':'1.7.10'}])})
            upload.inspect_jar(p,'forge','1.7.10','10.13.4.1614')
            warnings=[]
            upload.inspect_jar(p,'forge','1.12.2','14.23.5.2860',warnings=warnings)
            self.assertIn('1.7.10',warnings[-1])
            upload.inspect_jar(p,'fabric','1.7.10','0.16.0',warnings=warnings)
            self.assertIn('завантажувач',warnings[-1])
            write({'mcmod.info':json.dumps({'modList':[{'modid':'example','acceptedMinecraftVersions':'[1.12,1.13)'}]})})
            upload.inspect_jar(p,'forge','1.12.2','14.23.5.2860')
            write({'META-INF/MANIFEST.MF':'Manifest-Version: 1.0\nFMLCorePlugin: test.Core\n'})
            upload.inspect_jar(p,'forge','1.12.2','14.23.5.2860')
            write({'Example.class':b'\xca\xfe\xba\xbeLnet/minecraftforge/fml/common/Mod;'})
            upload.inspect_jar(p,'forge','1.12.2','14.23.5.2860')
            write({'Example.class':b'plain text'})
            upload.inspect_jar(p,'forge','1.12.2','14.23.5.2860',warnings=warnings)
            self.assertIn('не знайдено метаданих',warnings[-1])
            write({'mcmod.info':'[]','fabric.mod.json':'{}'})
            upload.inspect_jar(p,'forge','1.12.2','14.23.5.2860',warnings=warnings)
            self.assertIn('несумісні сучасні метадані',warnings[-2])

    def test_worker_build_and_launch_both_legacy_jar_names(self):
        for game,coord,suffix in [('1.7.10','1.7.10-10.13.4.1614-1.7.10','-universal'),('1.12.2','1.12.2-14.23.5.2860',''),('1.16.5','1.16.5-36.2.42','')]:
            with self.subTest(game=game),tempfile.TemporaryDirectory() as d:
                root=Path(d);slot='minecraft-01';control=root/'control';p=control/slot;p.mkdir(parents=True);payload=p/'payload';payload.mkdir();work=root/'work';work.mkdir()
                for name in ('server.jar','forge-installer.jar','log4j2_112-116.xml'):(payload/name).write_bytes(b'fixture')
                plan={'java_major':8,'loader_version':coord.split('-')[1],'args':['-jar','adaptive-forge-server.jar'],'legacy_forge':{'coordinate':coord,'log4j_arg':'-Dlog4j.configurationFile=log4j2_112-116.xml'},'payload_sha256':{f.name:cat.mc.hash_file(f) for f in payload.iterdir()}}
                spec=inst.Spec(name='test',version=game,loader='forge',loader_version=plan['loader_version'],port=25566,accept_eula=True)
                entry={'id':'test','spec':spec.model_dump(),'plan':plan}
                (p/'plan.json').write_text(json.dumps(entry));(p/'launch.json').write_text(json.dumps(entry))
                def install(args,cwd,**kw):
                    self.assertEqual(args,['/java8','-jar','forge-installer.jar','--installServer'])
                    self.assertEqual((cwd/f'minecraft_server.{game}.jar').read_bytes(),b'fixture')
                    runnable(cwd/f'forge-{coord}{suffix}.jar')
                cfg={'enabled':True,'port_min':25565,'port_max':25575}
                with patch.object(worker,'CONTROL',control),patch.object(worker,'find_java',return_value='/java8'),patch.object(worker.subprocess,'run',side_effect=install):
                    worker.build(slot,work,cfg)
                    data=work/'data';self.assertTrue((data/'adaptive-forge-server.jar').is_file());self.assertFalse((data/'forge-installer.jar').exists())
                    with patch.object(worker.mc_console,'attach_stdin'),patch.object(worker.os,'chdir'),patch.object(worker.os,'execve') as execve:
                        worker.launch(slot,work,cfg)
                        self.assertEqual(execve.call_args.args[1],['/java8','-Xms512M','-Xmx2048M','-Dlog4j.configurationFile=log4j2_112-116.xml','-jar','adaptive-forge-server.jar','nogui'])
                        (data/'log4j2_112-116.xml').write_bytes(b'changed')
                        with self.assertRaisesRegex(ValueError,'mitigation'):worker.launch(slot,work,cfg)

    def test_does_not_launch_vanilla_or_arbitrary_jar(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);runnable(root/'server.jar');runnable(root/'random.jar')
            with self.assertRaisesRegex(ValueError,'expected server JAR'):worker.legacy_launcher(root,'1.12.2','1.12.2-14.23.5.2860')
            (root/'forge-1.12.2-14.23.5.2860.jar').symlink_to(root/'random.jar')
            with self.assertRaises(ValueError):worker.legacy_launcher(root,'1.12.2','1.12.2-14.23.5.2860')

    def test_old_pack_catalog_not_filtered(self):
        rows=[{'id':1,'displayName':'Old pack','gameVersions':['1.12.2','Forge'],'isAvailable':True,'serverPackFileId':20,'downloadUrl':'https://example.invalid','releaseType':1},
              {'id':2,'displayName':'Too old','gameVersions':['1.7.2','Forge'],'isAvailable':True,'serverPackFileId':21,'downloadUrl':'https://example.invalid'}]
        self.assertEqual(cat.pack_release_rows(rows,'curseforge'),[{'id':'1','name':'Old pack','compatibility':[{'loader':'forge','game':'1.12.2'}],'channel':'release'}])
