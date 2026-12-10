import contextlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from mc_worker import legacy_launcher


class LegacyManifestTests(unittest.TestCase):
    game = '1.7.10'
    coordinate = '1.7.10-10.13.4.1614-1.7.10'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / f'forge-{self.coordinate}-universal.jar'

    def write(self, manifest):
        with zipfile.ZipFile(self.path, 'w', compression=zipfile.ZIP_DEFLATED) as jar:
            jar.writestr('META-INF/MANIFEST.MF', manifest)

    def select(self):
        return legacy_launcher(self.root, self.game, self.coordinate)

    def test_signed_large_manifest(self):
        manifest = b'Manifest-Version: 1.0\r\nMain-Class: cpw.mods.fml.relauncher.ServerLaunchWrapper\r\n\r\n'
        manifest += b''.join(f'Name: class{i}.class\r\nSHA-256-Digest: {"a"*44}\r\n\r\n'.encode() for i in range(3000))
        self.assertGreater(len(manifest), 65536)
        self.write(manifest)
        self.assertEqual(self.select(), self.path)

    def test_normal_manifest_and_folded_class(self):
        self.write(b'Manifest-Version: 1.0\nMain-Class: cpw.mods.fml.relauncher.\n ServerLaunchWrapper\n\n')
        self.assertEqual(self.select(), self.path)

    def test_named_section_is_not_main_section(self):
        self.write(b'Manifest-Version: 1.0\r\n\r\nName: fake\r\nMain-Class: fake.Main\r\n\r\n')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
            self.select()

    def test_oversized_main_section_is_rejected(self):
        self.write(b'Manifest-Version: 1.0\nMain-Class: example.Main\nLong: '+b'a'*70000+b'\n\n')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
            self.select()

    def test_invalid_archive_is_rejected(self):
        self.path.write_bytes(b'not a jar')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
            self.select()

    def test_symlink_is_rejected(self):
        target = self.root / 'unrelated.jar'
        self.write(b'Main-Class: example.Main\n\n')
        self.path.rename(target)
        self.path.symlink_to(target)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
            self.select()
