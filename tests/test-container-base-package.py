#!/usr/bin/env python3
"""Exercise the publication gate for the container base package.

The fixture follows the recipe: its dependency list and the two packaged files
come from packages/devario-container-base, and the payload reproduces what its
package() stages. The upstream recipe test stops at that staging directory, so
these archives are the only place the published shape is checked.
"""
import io
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT / 'scripts/verify-container-base-package.sh'
RECIPE = PROJECT / 'packages/devario-container-base'

SOCKET_UNITS = ('dirmngr', 'gpg-agent', 'gpg-agent-browser', 'gpg-agent-extra',
                'gpg-agent-ssh', 'keyboxd')
SOCKETS_WANTS = 'usr/lib/systemd/system/sockets.target.wants'
SYSUSERS = 'u alpm - "Shelly Package Management" -'


def recipe_depends():
    result = subprocess.run(
        ['bash', '-c', 'source ./PKGBUILD; printf "%s\\n" "${depends[@]}"'],
        cwd=RECIPE, capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


class ContainerBasePackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='devario-container-base-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def stage(self):
        root = self.base / 'root'
        for directory in ('etc/shelly.d/gnupg', 'etc/shelly.d/hooks', 'usr/bin',
                          'usr/lib/sysusers.d', 'usr/share/rlpm/hooks',
                          'var/cache/shelly/pkg', 'var/lib/shelly', SOCKETS_WANTS):
            (root / directory).mkdir(parents=True)
        shutil.copyfile(RECIPE / 'shelly.conf', root / 'etc/shelly.conf')
        entrypoint = root / 'usr/bin/devario-container-entrypoint'
        shutil.copyfile(RECIPE / 'devario-container-entrypoint', entrypoint)
        entrypoint.chmod(0o755)
        (root / 'usr/lib/sysusers.d/alpm.conf').write_text(SYSUSERS + '\n')
        for unit in SOCKET_UNITS:
            (root / SOCKETS_WANTS / f'{unit}@etc-shelly.d-gnupg.socket').symlink_to(
                f'../{unit}@.socket')
        return root

    @staticmethod
    def pkginfo(depends, extra=()):
        fields = [
            'pkgname = devario-container-base',
            'pkgbase = devario-container-base',
            'xdata = pkgtype=pkg',
            'pkgver = 1-2',
            'pkgdesc = Package set for a Devario OCI base image and nspawn bootstrap root',
            'arch = any',
            'license = GPL-3.0-or-later',
            'backup = etc/shelly.conf',
        ]
        fields.extend(f'depend = {dependency}' for dependency in depends)
        fields.extend(extra)
        return '\n'.join(fields) + '\n'

    def build(self, depends=None, extra=(), remove=(), overwrite=None,
              executable=True, link_target=None, backup=True):
        root = self.stage()
        for relative in remove:
            target = root / relative
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
        for relative, content in (overwrite or {}).items():
            (root / relative).write_text(content)
        if link_target is not None:
            unit, target = link_target
            link = root / SOCKETS_WANTS / f'{unit}@etc-shelly.d-gnupg.socket'
            link.unlink()
            link.symlink_to(target)
        if not executable:
            (root / 'usr/bin/devario-container-entrypoint').chmod(0o644)
        metadata = self.pkginfo(recipe_depends() if depends is None else depends, extra)
        if not backup:
            metadata = metadata.replace('backup = etc/shelly.conf\n', '')
        archive = self.base / 'devario-container-base-1-2-any.pkg.tar'
        with tarfile.open(archive, 'w') as output:
            payload = metadata.encode()
            entry = tarfile.TarInfo('.PKGINFO')
            entry.size = len(payload)
            entry.mode = 0o644
            output.addfile(entry, io.BytesIO(payload))
            output.add(root, arcname='.')
        return archive

    def invoke(self, archive):
        return subprocess.run(['bash', str(SCRIPT), str(archive)],
                              capture_output=True, text=True)

    def assert_rejected(self, archive, expected):
        result = self.invoke(archive)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(expected, result.stderr)

    def test_recipe_archive_passes(self):
        result = self.invoke(self.build())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_state_directory_is_rejected(self):
        self.assert_rejected(self.build(remove=['var/cache/shelly/pkg']),
                             'lacks var/cache/shelly/pkg')

    def test_shelly_configuration_drift_is_rejected(self):
        self.assert_rejected(
            self.build(overwrite={'etc/shelly.conf': (RECIPE / 'shelly.conf').read_text()
                                  + '# local drift\n'}),
            'etc/shelly.conf differs from the recipe copy')

    def test_entrypoint_must_stay_executable(self):
        self.assert_rejected(self.build(executable=False), 'is not executable')

    def test_backup_line_is_required(self):
        self.assert_rejected(self.build(backup=False), 'backup=etc/shelly.conf')

    def test_dependency_order_is_preserved(self):
        self.assert_rejected(self.build(depends=list(reversed(recipe_depends()))),
                             'devario-filesystem has to resolve first')

    def test_missing_dependency_is_rejected(self):
        self.assert_rejected(self.build(depends=recipe_depends()[:-1]),
                             'but the recipe declares')

    def test_identity_claim_is_rejected(self):
        self.assert_rejected(self.build(extra=['provides = base']),
                             'must not claim provides/conflicts/replaces')

    def test_devario_base_stays_out_of_the_set(self):
        self.assert_rejected(self.build(depends=recipe_depends() + ['devario-base']),
                             'must not pull base, devario-base or filesystem')

    def test_pacman_sysusers_entry_is_not_required(self):
        # Arch's pacman packaging creates an alpm download user; RLPM reads its
        # sandbox user from DownloadUser, so the entry is not part of the set's
        # contract and its absence must not fail the gate.
        result = self.invoke(self.build(remove=['usr/lib/sysusers.d/alpm.conf']))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gpg_agent_sockets_keep_their_targets(self):
        self.assert_rejected(
            self.build(link_target=('dirmngr', '../gpg-agent@.socket')),
            'dirmngr@etc-shelly.d-gnupg.socket points at ../gpg-agent@.socket')


if __name__ == '__main__':
    unittest.main()