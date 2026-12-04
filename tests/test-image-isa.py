#!/usr/bin/env python3
"""Exercise the assembled-root ISA gate wrapper used by scripts/build-iso.sh."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT / 'scripts/verify-image-isa.sh'

# Reuse the synthetic GNU property ELF builder from the scanner's own tests.
spec = importlib.util.spec_from_file_location('root_isa_fixtures', PROJECT / 'tests/test-root-isa.py')
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
NEEDED = fixtures.NEEDED


class ImageIsaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='devario-image-isa-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.work = self.base / 'work'
        self.root = self.work / 'image/root'
        (self.root / 'usr/bin').mkdir(parents=True)
        self.output = self.base / 'out'
        self.output.mkdir()
        self.iso = self.output / 'devario-test.iso'
        self.iso.write_bytes(b'fixture ISO payload')

    def write(self, relative, mask):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(fixtures.elf((NEEDED, mask)))

    def invoke(self):
        return subprocess.run(['bash', str(SCRIPT), str(self.work), str(self.output)],
                              capture_output=True, text=True)

    def test_root_at_the_floor_keeps_the_image_and_writes_the_report(self):
        self.write('usr/bin/one', 0b0111)
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.iso.is_file())
        report = json.loads((self.output / 'IMAGE-ISA.json').read_text())
        self.assertEqual(report['max_level'], 3)
        self.assertEqual(report['roots'][0]['max_needed'], 3)

    def test_root_above_the_floor_removes_the_unverified_image(self):
        self.write('usr/bin/one', 0b0111)
        self.write('usr/lib/too-new.so', 0b1111)
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn('exceeds x86-64-v3', result.stderr)
        self.assertIn('removed the unverified ISO', result.stderr)
        self.assertFalse(self.iso.exists())
        # The report survives the failure for diagnosis.
        report = json.loads((self.output / 'IMAGE-ISA.json').read_text())
        self.assertEqual(report['roots'][0]['max_needed'], 4)

    def test_missing_assembled_root_fails_without_touching_the_output(self):
        shutil.rmtree(self.work / 'image')
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Assembled image root is missing', result.stderr)
        self.assertTrue(self.iso.is_file())

    def test_usage_requires_two_arguments(self):
        result = subprocess.run(['bash', str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 64)


if __name__ == '__main__':
    unittest.main()
