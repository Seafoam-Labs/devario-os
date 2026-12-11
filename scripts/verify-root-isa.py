#!/usr/bin/env python3
"""Gate an assembled root against the x86-64 ISA level Devario images advertise.

readelf separates two GNU property notes, and only one of them is the CPU floor:

  x86 ISA needed: instructions in statically reachable code, so a CPU without
                  them takes a fault. This is what the gate compares to
                  --max-level.
  x86 ISA used:   every instruction the file contains, including the
                  IFUNC-dispatched variants that a CPUID check keeps out of
                  reach. Reported, never gated.

Absence of the needed property is not proof of compatibility: toolchains that
do not emit it (Zig, Rust, Go) hide their baseline here. The script therefore
always states how many ELF objects it could not see through, so a caller can
tell a clean root from an unmeasured one.

Usage: verify-root-isa.py [options] PATH...
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

LEVELS = {'x86-64-baseline': 1, 'x86-64-v2': 2, 'x86-64-v3': 3, 'x86-64-v4': 4}
NOTE = re.compile(r'x86 ISA (needed|used):\s*(.*)')


def is_elf(path: Path) -> bool:
    try:
        with path.open('rb') as source:
            return source.read(4) == b'\x7fELF'
    except OSError:
        return False


def walk(root: Path):
    for directory, _, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink() and path.is_file() and is_elf(path):
                yield path


def readelf(path: Path) -> dict[str, int]:
    result = subprocess.run(['readelf', '-n', str(path)],
                           capture_output=True, text=True, check=False)
    levels = {'needed': 0, 'used': 0}
    for line in result.stdout.splitlines():
        match = NOTE.search(line)
        if not match:
            continue
        kind, text = match.groups()
        highest = max((level for name, level in LEVELS.items() if name in text), default=0)
        levels[kind] = max(levels[kind], highest)
    if result.returncode != 0 and not levels['needed'] and not levels['used']:
        raise ValueError(f'readelf failed for {path}: {result.stderr.strip()}')
    return levels


def scan(root: Path, workers: int) -> list[dict]:
    def one(path: Path) -> dict:
        levels = readelf(path)
        return {'file': str(path.relative_to(root)), **levels}

    files = list(walk(root))
    if not files:
        raise ValueError(f'no ELF files found under {root}')
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return sorted(pool.map(one, files), key=lambda row: row['file'])


def open_target(path: Path, staging: Path) -> Path:
    """Directories are scanned in place; package archives are unpacked first."""
    if path.is_dir():
        return path
    if not path.is_file():
        raise ValueError(f'no such file or directory: {path}')
    target = staging / path.name
    target.mkdir(parents=True, exist_ok=True)
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as archive:
            archive.extractall(target, filter='data')
    else:
        subprocess.run(['bsdtar', '--no-same-owner', '--no-same-permissions',
                        '-xf', str(path), '-C', str(target)], check=True)
    return target


def report(label: str, rows: list[dict], maximum: int) -> dict:
    offenders = [row for row in rows if row['needed'] > maximum]
    dispatched = [row for row in rows if row['used'] > max(row['needed'], maximum)]
    unnoted = [row for row in rows if not row['needed']]
    summary = {
        'root': label,
        'elf_files': len(rows),
        'max_needed': max((row['needed'] for row in rows), default=0),
        'max_used': max((row['used'] for row in rows), default=0),
        'needed_histogram': {f'v{level}': count
                             for level, count in sorted(Counter(row['needed'] for row in rows).items())},
        'offenders': offenders,
        'dispatched_above_floor': dispatched,
        'files_without_needed_note': len(unnoted),
        'coverage': round(100 * (len(rows) - len(unnoted)) / len(rows), 1),
    }
    return summary


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('paths', nargs='+', type=Path,
                        help='directory or package archive to inspect')
    parser.add_argument('--max-level', type=int, default=3, choices=sorted(LEVELS.values()),
                        help='highest x86-64 ISA level the artifact may require (default: 3)')
    parser.add_argument('--jobs', type=int, default=min(16, (os.cpu_count() or 2) * 2))
    parser.add_argument('--json', type=Path, help='write the per-file report here')
    parser.add_argument('--list-limit', type=int, default=10,
                        help='how many offending or dispatched files to print (default: 10)')
    args = parser.parse_args(argv)

    summaries: list[dict] = []
    with tempfile.TemporaryDirectory(prefix='devario-isa-') as staging:
        try:
            for path in args.paths:
                root = open_target(path, Path(staging))
                summaries.append(report(str(path), scan(root, args.jobs), args.max_level))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            return parser.exit(2, f'ISA gate: {error}\n')

    failed = False
    for summary in summaries:
        print(f"{summary['root']}: {summary['elf_files']} ELF files, "
              f"max needed x86-64-v{summary['max_needed']} (allowed v{args.max_level}), "
              f"max used x86-64-v{summary['max_used']}, needed notes on {summary['coverage']}% of files")
        if summary['offenders']:
            failed = True
            for row in summary['offenders'][:args.list_limit]:
                print(f"  exceeds x86-64-v{args.max_level}: {row['file']} needs v{row['needed']}",
                      file=sys.stderr)
            if len(summary['offenders']) > args.list_limit:
                print(f"  ... and {len(summary['offenders']) - args.list_limit} more", file=sys.stderr)
        for row in summary['dispatched_above_floor'][:args.list_limit]:
            print(f"  runtime-dispatched only (not gated): {row['file']} uses v{row['used']}")
        if summary['files_without_needed_note']:
            print(f"  not provable from notes: {summary['files_without_needed_note']} files "
                  f"({100 - summary['coverage']:.1f}%) carry no x86 ISA needed property")

    if args.json:
        args.json.write_text(json.dumps({'max_level': args.max_level, 'roots': summaries}, indent=1) + '\n')

    if failed:
        print(f'ISA gate: {sum(len(s["offenders"]) for s in summaries)} files require more than '
              f'x86-64-v{args.max_level}', file=sys.stderr)
        return 1
    print(f'ISA gate: no file requires more than x86-64-v{args.max_level}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
