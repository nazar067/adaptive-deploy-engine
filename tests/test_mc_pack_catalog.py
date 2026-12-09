import io
import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs
from pydantic import ValidationError
from fastapi.testclient import TestClient
import main
import mc_catalog as cat
import mc_instances as inst

class PackCatalogTests(unittest.TestCase):
    def test_search_does_not_require_version_or_loader(self):
        with patch.object(cat,'cf',return_value=[{'id':925200,'name':'ATM10'}]) as cf:
            self.assertEqual(cat.pack_search('curseforge','ATM10'),[{'id':'925200','name':'ATM10'}])
            args=cf.call_args.args[1]
            self.assertEqual(args['classId'],4471)
            self.assertNotIn('gameVersion',args);self.assertNotIn('modLoaderType',args)
        with patch.object(cat,'get',return_value={'hits':[{'project_id':'abc','title':'Example'}]}) as get:
            cat.pack_search('modrinth','Example')
            q=parse_qs(urlsplit(get.call_args.args[0]).query)
            self.assertEqual(json.loads(q['facets'][0]),[['project_type:modpack']])

    def test_cf_search_compacts_acronym_and_prioritizes_matching_titles(self):
        rows = [
            {'id': 1126306, 'name': 'Stormtakers', 'downloadCount': 100000000},
            {'id': 1, 'name': 'All the Mods 10: To the Sky ATM10SKY', 'downloadCount': 100},
            {'id': 925200, 'name': 'All the Mods 10 - ATM10', 'downloadCount': 1000},
        ]
        with patch.object(cat, 'cf', return_value=rows) as cf:
            result = cat.pack_search('curseforge', ' atm 10 ')
            self.assertEqual([x['id'] for x in result], ['925200', '1'])
            args = cf.call_args.args[1]
            self.assertEqual(args['searchFilter'], 'atm10')
            self.assertEqual(args['sortField'], 6)
            self.assertEqual(args['sortOrder'], 'desc')
            self.assertEqual(args['pageSize'], 50)

    def test_cf_search_retries_original_query_and_rejects_unrelated_rows(self):
        with patch.object(cat, 'cf', side_effect=[[], [{'id': 1, 'name': 'Stormtakers'}]]) as cf:
            self.assertEqual(cat.pack_search('curseforge', 'atm 10'), [])
            self.assertEqual([x.args[1]['searchFilter'] for x in cf.call_args_list], ['atm10', 'atm 10'])

    def test_cf_exact_id_and_url(self):
        row = {'id': 925200, 'name': 'All the Mods 10 - ATM10', 'slug': 'all-the-mods-10', 'gameId': 432, 'classId': 4471}
        with patch.object(cat, 'cf', return_value=row) as cf:
            self.assertEqual(cat.pack_search('curseforge', '925200')[0]['id'], '925200')
            cf.assert_called_once_with('/mods/925200')
        with patch.object(cat, 'cf', return_value=[row]) as cf:
            self.assertEqual(cat.pack_search('curseforge', 'https://www.curseforge.com/minecraft/modpacks/all-the-mods-10')[0]['id'], '925200')
            self.assertEqual(cf.call_args.args[1]['slug'], 'all-the-mods-10')
        with patch.object(cat, 'cf', return_value={**row, 'classId': 6}):
            with self.assertRaises(cat.CatalogError):
                cat.pack_search('curseforge', '925200')

    def test_cf_encodes_spaces_as_percent20(self):
        with patch.object(cat, 'cf_key', return_value='fake'), patch.object(cat, 'get', return_value={'data': []}) as get:
            cat.cf('/mods/search', {'searchFilter': 'atm 10'})
            self.assertIn('searchFilter=atm%2010', get.call_args.args[0])

    def test_cf_pagination_filters_server_files_and_keeps_real_pairs(self):
        files=[{'id':1,'displayName':'ATM10 test','gameVersions':['1.21.1','NeoForge','Java 21'],'isAvailable':True,'serverPackFileId':20,'downloadUrl':'https://example.invalid','releaseType':1},
               {'id':2,'displayName':'Client only','gameVersions':['1.21.1','Forge'],'isAvailable':True,'downloadUrl':'https://example.invalid'},
               {'id':3,'displayName':'Server archive','gameVersions':['1.21.1','NeoForge'],'isAvailable':True,'isServerPack':True,'serverPackFileId':20,'downloadUrl':'https://example.invalid'}]
        with patch.object(cat,'cf',return_value={'classId':4471,'gameId':432}),patch.object(cat,'cf_key',return_value='fake'),patch.object(cat,'get',return_value={'data':files,'pagination':{'totalCount':120}}) as get:
            result=cat.pack_versions('curseforge','925200',50)
            self.assertEqual(result['next_index'],100)
            self.assertEqual(result['releases'],[{'id':'1','name':'ATM10 test','compatibility':[{'loader':'neoforge','game':'1.21.1'}],'channel':'release'}])
            self.assertEqual(parse_qs(urlsplit(get.call_args.args[0]).query),{'index':['50'],'pageSize':['50']})
        with self.assertRaises(cat.CatalogError):cat.pack_versions('curseforge','925200',1)

    def test_mr_supported_and_unsupported_loader_pairs(self):
        rows=[{'id':'a','name':'Example','game_versions':['1.20.1','1.21.1'],'loaders':['neoforge','quilt'],'files':[{'filename':'pack.mrpack'}],'version_type':'beta'},
              {'id':'b','name':'Legacy','game_versions':['1.16.5'],'loaders':['forge'],'files':[{'filename':'pack.mrpack'}]},
              {'id':'c','name':'Client','game_versions':['1.21.1'],'loaders':['fabric'],'files':[{'filename':'pack.mrpack'}],'environment':'client_only'}]
        with patch.object(cat,'get',side_effect=[{'project_type':'modpack'},rows]):
            result=cat.pack_versions('modrinth','abc')
        self.assertEqual(result['next_index'],None)
        self.assertEqual(result['releases'],[{'id':'a','name':'Example','compatibility':[{'loader':'neoforge','game':'1.21.1'}],'channel':'beta'}, {'id':'b','name':'Legacy','compatibility':[{'loader':'forge','game':'1.16.5'}],'channel':''}])

    def test_neoforge_spec_requires_pack(self):
        body=dict(name='Example',version='1.21.1',loader='neoforge',port=25567,accept_eula=True)
        with self.assertRaises(ValidationError):inst.Spec(**body,loader_version='21.1.1')
        spec=inst.Spec(**body,pack={'provider':'curseforge','project_id':'925200','version_id':'100'})
        self.assertEqual(spec.loader,'neoforge');self.assertIsNone(spec.loader_version)

    def test_neoforge_manifest_and_install_plan(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'payload';root.mkdir();temp=Path(d)/'temp';temp.mkdir()
            ref=inst.Reference(provider='modrinth',project_id='abc',version_id='def')
            def fake_archive(payload,file,dest):
                with zipfile.ZipFile(dest,'w') as z:
                    z.writestr('modrinth.index.json',json.dumps({'formatVersion':1,'game':'minecraft','dependencies':{'minecraft':'1.21.1','neoforge':'21.1.1'},'files':[]}))
            with patch.object(cat,'compatible_mr',return_value=({}, {'files':[{'filename':'pack.mrpack'}]})),patch.object(cat,'mr_download',side_effect=fake_archive):
                self.assertEqual(cat.install_pack(cat.Payload(root),ref,'1.21.1','neoforge',temp),'21.1.1')
            spec=SimpleNamespace(version='1.21.1',loader='neoforge',loader_version=None,pack=ref,mods=[])
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,'w') as z:z.writestr('install_profile.json',json.dumps({'minecraft':'1.21.1'}))
            binary=buf.getvalue();sha=hashlib.sha1(binary).hexdigest()
            def fake_jar(p,a):p.write_bytes(b'vanilla')
            def fake_download(self,url,dest,hashes=None,**kw):
                assert url.startswith(cat.NEOFORGE+'/21.1.1/neoforge-21.1.1-installer.jar')
                assert hashes=={'sha1':sha} and kw['hosts']=={'maven.neoforged.net'}
                dest.write_bytes(binary)
            with patch.object(cat.mc,'server_metadata',return_value=({},21)),patch.object(cat.mc,'download_jar',side_effect=fake_jar),patch.object(cat,'install_pack',return_value='21.1.1'),patch.object(cat,'raw',return_value=sha.encode()),patch.object(cat.Payload,'download',new=fake_download):
                plan=cat.prepare(spec,root)
                self.assertEqual(plan['args'],['@libraries/net/neoforged/neoforge/21.1.1/unix_args.txt'])
                self.assertIn('neoforge-installer.jar',plan['payload_sha256'])
                spec.version='1.21.2'
                with self.assertRaisesRegex(cat.CatalogError,'does not match'):cat.prepare(spec,root)

    def test_heap_and_archive_limits_remain_bounded(self):
        self.assertEqual(inst.max_heap({}),4096)
        self.assertEqual(inst.max_heap({'max_heap_mb':8192}),8192)
        with self.assertRaises(cat.CatalogError):inst.max_heap({'max_heap_mb':20000})
        with self.assertRaises(cat.CatalogError):cat.Payload(Path('/tmp'),{'max_pack_archive_mb':4096})
        payload=cat.Payload(Path('/tmp'),{'max_pack_archive_mb':2048,'max_pack_total_mb':6144})
        self.assertEqual(payload.archive_limit,2048*1024**2)
        self.assertEqual(payload.total_limit,6144*1024**2)

    def test_new_routes_and_memory_policy(self):
        client=TestClient(main.app)
        with patch.object(inst,'enabled',return_value={'enabled':True}),patch.object(cat,'pack_search',return_value=[]) as search:
            r=client.get('/minecraft/instances/pack-search?provider=curseforge&q=ATM10')
            self.assertEqual(r.status_code,200);search.assert_called_once_with('curseforge','ATM10')
            with patch.object(cat,'pack_versions',return_value={'releases':[],'next_index':None}) as versions:
                r=client.get('/minecraft/instances/pack-versions?provider=modrinth&project=abc&index=50')
                self.assertEqual(r.status_code,200);versions.assert_called_once_with('modrinth','abc',50)
            r=client.post('/minecraft/instances',json=dict(name='Example',version='1.21.1',port=25566,accept_eula=True,memory_mb=8192))
            self.assertEqual(r.status_code,400)

    def test_curseforge_neoforge_server_zip(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'payload';root.mkdir();temp=Path(d)/'temp';temp.mkdir()
            ref=inst.Reference(provider='curseforge',project_id='925200',version_id='123')
            parent={'serverPackFileId':456}
            server={'id':456}
            def fake_archive(payload,file,dest):
                with zipfile.ZipFile(dest,'w') as z:
                    if file is parent:
                        z.writestr('manifest.json',json.dumps({'manifestVersion':1,'minecraft':{'version':'1.21.1','modLoaders':[{'id':'neoforge-21.1.1','primary':True}]}}))
                    else:z.writestr('mods/example.jar',b'jar');z.writestr('start.sh','not executed')
            with patch.object(cat,'compatible_cf',return_value=({},parent)),patch.object(cat,'cf_file',return_value=server),patch.object(cat,'cf_download',side_effect=fake_archive):
                self.assertEqual(cat.install_pack(cat.Payload(root),ref,'1.21.1','neoforge',temp),'21.1.1')
            self.assertEqual((root/'mods/example.jar').read_bytes(),b'jar')
            self.assertFalse((root/'start.sh').exists())

    def test_archive_limit_only_for_temporary_archives(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'payload';root.mkdir()
            p=cat.Payload(root,{'max_pack_archive_mb':2048})
            with patch.object(cat,'open_url',side_effect=lambda *a,**kw:io.BytesIO(b'')),patch.object(p,'write') as write:
                p.download('https://example.invalid',Path(d)/'pack.zip')
                self.assertEqual(write.call_args.kwargs['limit'],2048*1024**2)
                p.download('https://example.invalid',root/'pack.zip')
                self.assertEqual(write.call_args.kwargs['limit'],cat.LIMIT)
