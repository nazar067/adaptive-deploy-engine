import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import main
import mc_instances as inst
import mc_mods


class ModExportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work=Path(self.temp.name)
        self.slot='minecraft-01'
        self.root=self.work/self.slot
        self.mods=self.root/'data'/'mods'
        self.mods.mkdir(parents=True)
        self.ident='a'*32
        self.client=TestClient(main.app)

    def test_more_than_300_and_ignore_non_jars_and_links(self):
        for i in range(505):
            (self.mods/f'mod-{i:04d}.jar').write_bytes(b'jar')
        (self.mods/'README.txt').write_text('not a jar')
        (self.root/'data'/'secret.jar').write_bytes(b'not a mod')
        (self.mods/'link.jar').symlink_to(self.root/'data'/'secret.jar')
        os.link(self.root/'data'/'secret.jar',self.mods/'hardlink.jar')
        (self.mods/'folder.jar').mkdir()
        os.mkfifo(self.mods/'pipe.jar')
        with patch.object(inst,'WORK',self.work):
            names=inst.installed_mods(self.slot)
        self.assertEqual(len(names),505)
        with mc_mods.mods_directory(self.root) as fd:
            entries=mc_mods.scan(fd)
            raw=b''.join(mc_mods.stream_zip(fd,entries))
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertEqual(z.namelist(),['mods/'+n for n in names])
            self.assertEqual(z.read('mods/mod-0000.jar'),b'jar')
            self.assertIsNone(z.testzip())

    def test_directory_symlink_rejected(self):
        self.mods.rmdir()
        self.mods.symlink_to(self.work,target_is_directory=True)
        with self.assertRaises(OSError):
            with mc_mods.mods_directory(self.root):pass

    def test_replaced_file_rejected(self):
        path=self.mods/'a.jar';path.write_bytes(b'original')
        with mc_mods.mods_directory(self.root) as fd:
            entries=mc_mods.scan(fd)
            path.unlink();path.symlink_to('/etc/passwd')
            with self.assertRaises(OSError):b''.join(mc_mods.stream_zip(fd,entries))

    def test_large_archive_chunks(self):
        contents=b'x'*(mc_mods.CHUNK*3+13)
        (self.mods/'large.jar').write_bytes(contents)
        with mc_mods.mods_directory(self.root) as fd:
            chunks=list(mc_mods.stream_zip(fd,mc_mods.scan(fd)))
        self.assertLessEqual(max(map(len,chunks)),mc_mods.CHUNK)
        with zipfile.ZipFile(io.BytesIO(b''.join(chunks))) as z:
            self.assertEqual(z.read('mods/large.jar'),contents)

    def test_api_download_and_empty(self):
        record={'id':self.ident,'ready':True}
        with patch.object(inst,'WORK',self.work),patch.object(inst,'records',return_value=[(self.slot,record)]),patch.object(inst,'operation_busy',return_value=False):
            self.assertEqual(self.client.get(f'/minecraft/instances/{self.ident}/mods.zip').status_code,404)
            (self.mods/'one.jar').write_bytes(b'jar')
            r=self.client.get(f'/minecraft/instances/{self.ident}/mods.zip')
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.headers['content-type'],'application/zip')
            self.assertIn('attachment',r.headers['content-disposition'])
            self.assertFalse(inst.mod_downloads)
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                self.assertEqual(z.read('mods/one.jar'),b'jar')
            self.assertEqual(self.client.get('/minecraft/instances/'+'b'*32+'/mods.zip').status_code,404)
            with patch.object(mc_mods,'MAX_BYTES',1):
                self.assertEqual(self.client.get(f'/minecraft/instances/{self.ident}/mods.zip').status_code,413)
            self.assertFalse(inst.mod_downloads)

    def test_download_conflict(self):
        record={'id':self.ident,'ready':True,'spec':{'name':'Example'}}
        with patch.object(inst,'records',return_value=[(self.slot,record)]),patch.object(inst,'operation_busy',return_value=False),patch.object(inst,'mod_downloads',{self.slot}):
            self.assertEqual(self.client.get(f'/minecraft/instances/{self.ident}/mods.zip').status_code,429)
            self.assertEqual(self.client.post(f'/minecraft/instances/{self.ident}/delete',json={'name':'Example'}).status_code,409)
