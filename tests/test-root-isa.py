#!/usr/bin/env python3
"""Exercise the whole-root ISA gate with real GNU property notes."""
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT / 'scripts/verify-root-isa.py'

NEEDED = 0xc0008002   # GNU_PROPERTY_X86_ISA_1_NEEDED, statically reachable code
USED = 0xc0010002     # GNU_PROPERTY_X86_ISA_1_USED, includes IFUNC-dispatched code


def elf(*properties):
    """ELF64 executable with one PT_NOTE holding GNU property records."""
    body = b''
    for pr_type, mask in properties:
        body += struct.pack('<II', pr_type, 4) + struct.pack('<I', mask) + b'\0' * 4
    note = struct.pack('<III4s', 4, len(body), 5, b'GNU\0') + body
    identity = b'\x7fELF\x02\x01\x01' + bytes(9)
    header = struct.pack('<16sHHIQQQIHHHHHH', identity, 2, 62, 1, 0, 64, 0, 0,
                         64, 56, 1, 0, 0, 0)
    segment = struct.pack('<IIQQQQQQ', 4, 4, 120, 0, 0, len(note), len(note), 8)
    return header + segment + note


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True)


class RootIsaTests(unittest.TestCase):
    def setUp(self):
        patcher = tempfile.TemporaryDirectory()
        self.addCleanup(patcher.cleanup)
        self.root = Path(patcher.name) / 'root'
        self.root.mkdir()

    def write(self, relative, *properties):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(elf(*properties))
        return path

    def run_script(self, *args):
        result = run(str(self.root), *args)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return result

    def test_a_root_at_the_advertised_floor_passes(self):
        self.write('usr/bin/one', (NEEDED, 0b0011))          # baseline + v2
        self.write('usr/lib/two.so', (NEEDED, 0b0111))       # baseline + v2 + v3
        (self.root / 'etc').mkdir()
        (self.root / 'etc/tmux.conf').write_text('# not an ELF file\n')
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('max needed x86-64-v3', result.stdout)
        self.assertIn('no file requires more than x86-64-v3', result.stdout)

    def test_a_file_requiring_above_the_floor_fails_and_is_named(self):
        self.write('usr/bin/good', (NEEDED, 0b0111))
        self.write('usr/lib/bad.so', (NEEDED, 0b1111))
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('exceeds x86-64-v3: usr/lib/bad.so needs v4', result.stderr)
        self.assertNotIn('usr/bin/good', result.stderr)

    def test_max_level_widens_the_gate(self):
        self.write('usr/lib/avx512.so', (NEEDED, 0b1111))
        self.assertEqual(self.run_script('--max-level', '4').returncode, 0)
        self.assertEqual(self.run_script('--max-level', '2').returncode, 1)

    def test_dispatched_code_is_reported_without_gating(self):
        self.write('usr/lib/dispatched.so', (NEEDED, 0b0111), (USED, 0b1111))
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('runtime-dispatched only (not gated): usr/lib/dispatched.so uses v4',
                      result.stdout)

    def test_absence_of_the_needed_note_is_reported_as_unproven(self):
        self.write('usr/bin/noted', (NEEDED, 0b0111))
        self.write('usr/bin/unnoted', (USED, 0b0111))
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('not provable from notes: 1 files (50.0%)', result.stdout)

    def test_json_report_carries_the_numbers_for_an_inventory(self):
        self.write('usr/bin/one', (NEEDED, 0b0111), (USED, 0b1111))
        self.write('usr/bin/two', (USED, 0b0011))
        report = self.root.parent / 'isa.json'
        result = self.run_script('--json', str(report))
        self.assertEqual(result.returncode, 0, result.stderr)
        import json
        document = json.loads(report.read_text())
        self.assertEqual(document['max_level'], 3)
        root = document['roots'][0]
        self.assertEqual(root['elf_files'], 2)
        self.assertEqual(root['max_needed'], 3)
        self.assertEqual(root['max_used'], 4)
        self.assertEqual(root['files_without_needed_note'], 1)
        self.assertEqual(root['offenders'], [])

    def test_package_archives_are_unpackable_inputs(self):
        self.write('usr/bin/one', (NEEDED, 0b0111))
        archive = self.root.parent / 'sample-1-1-x86_64.pkg.tar'
        subprocess.run(['tar', '-C', str(self.root), '-cf', str(archive), '.'], check=True)
        result = run(str(archive))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('max needed x86-64-v3', result.stdout)

    def test_a_root_without_elf_files_is_an_error(self):
        (self.root / 'README').write_text('data only\n')
        result = run(str(self.root))
        self.assertEqual(result.returncode, 2)
        self.assertIn('no ELF files found', result.stderr)


if __name__ == '__main__':
    suite = unittest.main(exit=False, verbosity=2).result
    sys.exit(0 if suite.wasSuccessful() else 1)
