import hashlib
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import minecraft as mc

class MinecraftTests(unittest.TestCase):
    def test_hash_and_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'server.jar'; path.write_bytes(b'jar')
            info={'sha1':hashlib.sha1(b'jar').hexdigest(),'size':3}
            self.assertTrue(mc.verified_jar(path,info))
            path.write_bytes(b'bad')
            self.assertFalse(mc.verified_jar(path,info))
    def test_port_policy(self):
        cfg={'port':25565,'port_min':25565,'port_max':25575}
        self.assertEqual(mc.selected_port(SimpleNamespace(port=25570),cfg),25570)
        with self.assertRaises(ValueError): mc.selected_port(SimpleNamespace(port=22),cfg)
    def test_occupied_port(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1',0)); s.listen()
            self.assertFalse(mc.port_free(s.getsockname()[1]))
    def test_properties(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'server.properties'; path.write_text('server-port=25565\nserver-ip=127.0.0.1\nmotd=Hello\n')
            mc.update_properties(path,25570,'0.0.0.0')
            self.assertEqual(path.read_text(),'motd=Hello\nserver-ip=0.0.0.0\nserver-port=25570\n')
    def test_url_rejected(self):
        with self.assertRaises(ValueError): mc.open_mojang('http://127.0.0.1:80/')
    def test_metadata(self):
        artifact={'sha1':'a'*40,'size':42,'url':'https://piston-data.mojang.com/a'}
        with patch.object(mc,'versions',return_value=[{'id':'1.21.1','url':'x','sha1':'b'*40}]),patch.object(mc,'metadata',return_value={'downloads':{'server':artifact},'javaVersion':{'majorVersion':21}}):
            self.assertEqual(mc.server_metadata('1.21.1'),(artifact,21))
            with self.assertRaises(ValueError): mc.server_metadata('unknown')
