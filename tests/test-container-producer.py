#!/usr/bin/env python3
# Copyright (c) 2026 respective contributors
# SPDX-FileCopyrightText: Copyright (c) respective contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# This module stays on unittest because scripts/validate.sh runs test files
# directly; dynamic fixture dictionaries also keep test annotations optional.
# ANN and PT are therefore intentional. RUF100 keeps editors with a narrower
# Ruff profile from flagging these suppressions as unused.
# ruff: noqa: ANN001, ANN002, ANN003, ANN201, ANN202, PLR0913, PLR0917
# ruff: noqa: PT009, PT027, S603, S607, RUF100
"""Exercise the container producer without root, network or a real transaction."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "container_producer", PROJECT / "scripts/build-container-base.py"
)
if SPEC is None or SPEC.loader is None:
    message = "cannot load scripts/build-container-base.py"
    raise RuntimeError(message)
producer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(producer)


def descriptor(
    name,
    version,
    arch="any",
    base=None,
    depends=(),
    provides=(),
    sha256=None,
    licenses=("MIT",),
    packager="Test",
):
    fields = {
        "NAME": [name],
        "VERSION": [version],
        "ARCH": [arch],
        "BASE": [base or name],
        "FILENAME": [f"{name}-{version}-{arch}.pkg.tar.zst"],
        "SHA256SUM": [sha256 or hashlib.sha256(f"{name}-{version}".encode()).hexdigest()],
        "LICENSE": list(licenses),
        "PACKAGER": [packager],
        "DEPENDS": list(depends),
        "PROVIDES": list(provides),
        "INSTALLDATE": ["0"],
    }
    return (
        "\n\n".join(
            "%" + key + "%" + ("\n" + "\n".join(values) if values else "")
            for key, values in fields.items()
        )
        + "\n"
    )


def make_database(path, packages):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        for name, version, *rest in packages:
            data = descriptor(name, version, *rest).encode()
            info = tarfile.TarInfo(f"{name}-{version}/desc")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def write_local_record(root, name, version, arch="any", base=None):
    text = descriptor(name, version, arch=arch, base=base)
    target = root / "var/lib/shelly/local" / f"{name}-{version}" / "desc"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


class ContainerProducerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="devario-container-producer-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.output = self.base / "output"
        self.work = self.base / "work"

    def args(self, **values):
        result = argparse.Namespace(
            work=self.work,
            output=self.output,
            keyring=PROJECT / "packages/devario-keyring",
            prepare_only=False,
            sign=False,
            signing_home=None,
            signing_key="",
        )
        for key, value in values.items():
            setattr(result, key, value)
        return result

    def plan(self, names=("bash", "devario-filesystem", "shelly-cli")):
        packages = []
        for name in names:
            version = "3.4.2-1" if name == "shelly-cli" else "1-1"
            packages.append(
                {
                    "name": name,
                    "version": version,
                    "repository": "devario-core",
                    "filename": f"{name}-{version}-any.pkg.tar.zst",
                    "sha256": hashlib.sha256(name.encode()).hexdigest(),
                }
            )
        return {
            "packages": packages,
            "requested": list(names),
            "version": "base-20261127",
            "revision": "a" * 64,
            "sourceDateEpoch": 1795737600,
            "repositories": [
                {
                    "name": "devario-core",
                    "server": "https://example.invalid/core/x86_64",
                    "url": "https://example.invalid/core/x86_64/devario-core.db",
                    "sha256": "c" * 64,
                }
            ],
        }

    def test_preflight_writes_pinned_plan_and_repository_snapshot(self):
        self.output.mkdir()
        databases = self.base / "databases"
        make_database(
            databases / "core.db",
            [
                ("devario-filesystem", "1-1"),
                ("devario-keyring", "1-1"),
                ("shelly-cli", "3.4.2-1", "any", "shelly", ("bash",), ()),
                ("bash", "1-1"),
            ],
        )
        keyring = self.base / "keyring"
        keyring.mkdir()
        (keyring / "devario.gpg").write_text("keyring")

        def fetch(url, destination):
            name = Path(url).name
            if name.endswith(".sig"):
                Path(destination).write_text("signature")
            else:
                shutil.copyfile(databases / "core.db", destination)
            return {"etag": '"fixture"', "last-modified": "now"}

        def fake_run(*args, **_kwargs):
            return subprocess.CompletedProcess(args, 0, "zstd fixture\n", "")

        entries = [
            {
                "name": "devario-core",
                "server": "https://example.invalid/core/x86_64",
                "database": "https://example.invalid/core/x86_64/devario-core.db",
            }
        ]
        args = self.args()
        with (
            patch.object(producer, "fetch", side_effect=fetch),
            patch.object(producer, "run", side_effect=fake_run),
            patch.object(
                producer,
                "requested_packages",
                return_value=["devario-filesystem", "devario-keyring", "shelly-cli"],
            ),
        ):
            plan = producer.preflight(args, entries, 1795737600)
        self.assertEqual(
            [entry["name"] for entry in plan["packages"]],
            ["bash", "devario-filesystem", "devario-keyring", "shelly-cli"],
        )
        self.assertEqual(plan["version"], "base-20261127")
        self.assertEqual(plan["revision"], producer.plan_digest(plan["packages"]))
        self.assertEqual(plan["archive"]["prunedContents"], list(producer.PRUNE_DIRECTORIES))
        self.assertIn("--pax-option=delete=atime,delete=ctime", plan["archive"]["tarOptions"])
        self.assertNotIn("--clamp-mtime", plan["archive"]["tarOptions"])
        snapshot = json.loads((self.output / producer.REPOSITORY_SNAPSHOT).read_text())
        self.assertEqual(snapshot["repositories"][0]["packageCount"], 4)
        self.assertEqual(snapshot["repositories"][0]["etag"], '"fixture"')
        written = json.loads((self.output / producer.BUILD_INPUTS).read_text())
        self.assertEqual(written["packages"], plan["packages"])
        self.assertTrue((self.output / producer.DEPENDENCY_AUDIT).is_file())

    def test_preflight_fails_before_a_transaction_on_an_unresolvable_name(self):
        self.output.mkdir()
        databases = self.base / "databases"
        make_database(databases / "core.db", [("devario-filesystem", "1-1")])
        keyring = self.base / "keyring"
        keyring.mkdir()
        (keyring / "devario.gpg").write_text("keyring")

        def fetch(url, destination):
            if url.endswith(".sig"):
                Path(destination).write_text("signature")
            else:
                shutil.copyfile(databases / "core.db", destination)
            return {"etag": "", "last-modified": ""}

        entries = [
            {
                "name": "devario-core",
                "server": "https://example.invalid/core/x86_64",
                "database": "https://example.invalid/core/x86_64/devario-core.db",
            }
        ]
        args = self.args()
        with (
            patch.object(producer, "fetch", side_effect=fetch),
            patch.object(
                producer, "run", return_value=subprocess.CompletedProcess([], 0, "zstd\n", "")
            ),
            patch.object(
                producer,
                "requested_packages",
                return_value=["devario-filesystem", "missing-library"],
            ),
            self.assertRaisesRegex(ValueError, r"missing-library"),
        ):
            producer.preflight(args, entries, 1795737600)
        audit = json.loads((self.output / producer.DEPENDENCY_AUDIT).read_text())
        self.assertFalse(audit["complete"])
        self.assertIn("missing-library", audit["missing"])
        self.assertFalse((self.output / producer.BUILD_INPUTS).exists())

    def test_preflight_rejects_the_git_cli_copy_in_the_closure(self):
        self.output.mkdir()
        databases = self.base / "databases"
        make_database(
            databases / "core.db",
            [
                ("devario-filesystem", "1-1", "any", None, ("shelly-cli-git",)),
                ("devario-keyring", "1-1"),
                ("shelly-cli", "3.4.2-1"),
                ("shelly-cli-git", "1-1"),
            ],
        )
        keyring = self.base / "keyring"
        keyring.mkdir()
        (keyring / "devario.gpg").write_text("keyring")

        def fetch(url, destination):
            if url.endswith(".sig"):
                Path(destination).write_text("signature")
            else:
                shutil.copyfile(databases / "core.db", destination)
            return {"etag": "", "last-modified": ""}

        entries = [
            {
                "name": "devario-core",
                "server": "https://example.invalid/core/x86_64",
                "database": "https://example.invalid/core/x86_64/devario-core.db",
            }
        ]
        with (
            patch.object(producer, "fetch", side_effect=fetch),
            patch.object(
                producer, "run", return_value=subprocess.CompletedProcess([], 0, "zstd\n", "")
            ),
            patch.object(
                producer,
                "requested_packages",
                return_value=["devario-filesystem", "devario-keyring", "shelly-cli"],
            ),
            self.assertRaisesRegex(ValueError, "must not contain shelly-cli-git"),
        ):
            producer.preflight(self.args(), entries, 1795737600)
        self.assertFalse((self.output / producer.BUILD_INPUTS).exists())

    def test_unsatisfied_exact_dependency_fails_before_a_transaction(self):
        self.output.mkdir()
        databases = self.base / "databases"
        make_database(
            databases / "core.db",
            [
                ("devario-filesystem", "1-1"),
                ("devario-keyring", "1-1"),
                ("shelly-cli", "3.4.2-1"),
                ("libkrb5", "1.22.3-1", "x86_64", None, (), ("libkrb5.so",)),
                (
                    "audit",
                    "4.2.2-1",
                    "x86_64",
                    None,
                    ("libkrb5.so=3-64",),
                    (),
                ),
            ],
        )
        keyring = self.base / "keyring"
        keyring.mkdir()
        (keyring / "devario.gpg").write_text("keyring")

        def fetch(url, destination):
            if url.endswith(".sig"):
                Path(destination).write_text("signature")
            else:
                shutil.copyfile(databases / "core.db", destination)
            return {"etag": "", "last-modified": ""}

        entries = [
            {
                "name": "devario-core",
                "server": "https://example.invalid/core/x86_64",
                "database": "https://example.invalid/core/x86_64/devario-core.db",
            }
        ]
        with (
            patch.object(producer, "fetch", side_effect=fetch),
            patch.object(
                producer, "run", return_value=subprocess.CompletedProcess([], 0, "zstd\n", "")
            ),
            patch.object(
                producer,
                "requested_packages",
                return_value=["devario-filesystem", "devario-keyring", "shelly-cli", "audit"],
            ),
            self.assertRaisesRegex(ValueError, r"audit requires libkrb5.so=3-64"),
        ):
            producer.preflight(self.args(), entries, 1795737600)
        audit_report = json.loads((self.output / producer.DEPENDENCY_AUDIT).read_text())
        self.assertFalse(audit_report["complete"])
        self.assertEqual(
            audit_report["unsatisfiedVersionedProvides"], {"audit": ["libkrb5.so=3-64"]}
        )
        self.assertFalse((self.output / producer.BUILD_INPUTS).exists())

    def test_versioned_provides_accept_exact_and_reject_unversioned(self):
        selected = {
            "consumer": {
                "version": "1-1",
                "provides": [],
                "depends": ["libcrypto.so=3-64", "plain", "other>=2.0"],
            },
            "openssl": {"version": "3.6.5-1", "provides": ["libcrypto.so=3-64"], "depends": []},
            "plain": {"version": "1-1", "provides": [], "depends": []},
            "other": {"version": "2.1-1", "provides": [], "depends": []},
        }
        self.assertEqual(producer.unsatisfied_versioned_provides(selected), {})
        selected["openssl"]["provides"] = ["libcrypto.so"]
        self.assertEqual(
            producer.unsatisfied_versioned_provides(selected),
            {"consumer": ["libcrypto.so=3-64"]},
        )
        selected["openssl"]["provides"] = ["libcrypto.so=2-64"]
        self.assertEqual(
            producer.unsatisfied_versioned_provides(selected),
            {"consumer": ["libcrypto.so=3-64"]},
        )

    def test_repository_defaults_require_one_active_signer_and_no_default_repo(self):
        signer = (PROJECT / "packages/devario-keyring/active-signer").read_text().strip()
        entries = producer.repositories(signer)
        self.assertEqual(entries[0]["name"], "devario-core")
        self.assertEqual(len(entries), 8)
        self.assertNotIn("default", {entry["name"] for entry in entries})
        for entry in entries:
            self.assertTrue(entry["server"].startswith("https://"))
            self.assertTrue(entry["server"].endswith("/x86_64"))
            self.assertNotIn("$arch", entry["server"])
        with self.assertRaisesRegex(ValueError, "separately configured"):
            producer.repositories("0" * 40)

    def test_generated_config_comes_from_the_container_conf(self):
        builder_work = self.base / "builder-work"
        builder_work.mkdir()
        builder = producer.load_builder(builder_work)
        root = self.base / "root"
        keyring = self.base / "gnupg"
        config = self.base / "bootstrap.conf"
        builder.isolated_config(producer.CONTAINER_CONF, root, keyring, config)
        text = config.read_text()
        self.assertEqual(text.count("[options]"), 1)
        self.assertIn(f"RootDir = {root}\n", text)
        self.assertIn(f"DBPath = {root}/var/lib/shelly\n", text)
        self.assertIn(f"GPGDir = {keyring}\n", text)
        self.assertIn(f"HookDir = {root}/usr/share/rlpm/hooks\n", text)
        self.assertIn("DisableSandboxNetwork\n", text)
        self.assertIn("Architecture = auto\n", text)
        self.assertNotIn("SigLevel = Never", text)
        self.assertNotIn("\nDownloadUser", text)
        self.assertNotIn("[default]", text)
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith("[")],
            [
                "[options]",
                "[devario-core]",
                "[devario-browser]",
                "[devario-development]",
                "[devario-entertainment]",
                "[devario-gaming]",
                "[devario-utilities]",
                "[devario-productivity]",
                "[devario-libs]",
            ],
        )

    def test_payload_overlay_matches_the_container_recipe(self):
        root = self.base / "root"
        (root / "usr/bin").mkdir(parents=True)
        (root / "etc").mkdir()
        producer.overlay_payload(root)
        self.assertEqual(
            (root / "etc/shelly.conf").read_bytes(), producer.CONTAINER_CONF.read_bytes()
        )
        entrypoint = root / "usr/bin/devario-container-entrypoint"
        self.assertEqual(entrypoint.read_bytes(), producer.CONTAINER_ENTRYPOINT.read_bytes())
        self.assertEqual(stat.S_IMODE(entrypoint.stat().st_mode), 0o755)
        for relative in (
            "etc/shelly.d/gnupg",
            "etc/shelly.d/hooks",
            "usr/share/rlpm/hooks",
            "var/cache/shelly/pkg",
            "var/lib/shelly",
            producer.SOCKETS_WANTS,
        ):
            self.assertTrue((root / relative).is_dir(), relative)
        for unit in producer.SOCKET_UNITS:
            link = root / producer.SOCKETS_WANTS / f"{unit}@etc-shelly.d-gnupg.socket"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.readlink().as_posix(), f"../{unit}@.socket")
        producer.overlay_payload(root)

    def make_root(self):
        root = self.base / "root"
        for relative in (
            "etc",
            "usr/bin",
            "usr/lib",
            "usr/share/shelly/keyrings",
            "etc/shelly.d/gnupg",
            "etc/ssl/certs",
            "var/cache/shelly/pkg",
            "var/cache/ldconfig",
            "var/lib/shelly/sync",
            "var/lib/shelly/local/x",
            "var/log",
            "var/tmp",
            "tmp",
            "root",
            "dev",
            "proc",
            "sys",
            "run",
        ):
            (root / relative).mkdir(parents=True, exist_ok=True)
        (root / "tmp").chmod(0o1777)
        (root / "root").chmod(0o700)
        (root / "etc/os-release").write_text(
            'NAME="Devario"\nPRETTY_NAME="Devario"\nID=devario\nBUILD_ID=rolling\n'
        )
        (root / "usr/lib/os-release").symlink_to("../../etc/os-release")
        (root / "usr/share/shelly/keyrings/devario-core.gpg").write_text("public")
        write_local_record(root, "bash", "1-1")
        for relative in (
            "etc/resolv.conf",
            "etc/machine-id",
            "var/log/shelly.log",
            "var/cache/shelly/pkg/cache.pkg",
            "var/cache/ldconfig/aux-cache",
            "var/lib/shelly/sync/devario-core.db",
            "dev/null",
            "proc/1",
            "sys/foo",
            "run/foo",
            "tmp/foo",
            "var/tmp/foo",
            "root/secret",
        ):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("state")
        key = root / "etc/shelly.d/gnupg/private-keys-v1.d"
        key.mkdir()
        (key / "key").write_text("secret")
        return root

    @unittest.skipUnless(
        all(shutil.which(tool) for tool in ("tar", "zstd", "bsdtar")),
        "tar, zstd and bsdtar are required for the archive fixture",
    )
    def test_prune_archive_shape_exclusions_and_extraction(self):
        root = self.make_root()
        producer.overlay_payload(root)
        producer.inject_version(root, "base-20261127")
        producer.prune_root(root)
        producer.assert_no_key_material(root)
        self.assertEqual(stat.S_IMODE((root / "tmp").stat().st_mode), 0o1777)
        self.assertEqual(stat.S_IMODE((root / "root").stat().st_mode), 0o700)
        for relative in (
            "etc/resolv.conf",
            "etc/machine-id",
            "var/log/shelly.log",
            "var/cache/shelly/pkg/cache.pkg",
            "var/cache/ldconfig/aux-cache",
            "var/lib/shelly/sync/devario-core.db",
            "etc/shelly.d/gnupg/private-keys-v1.d",
        ):
            self.assertFalse((root / relative).exists(), relative)
        for relative in producer.PRUNE_DIRECTORIES:
            self.assertTrue((root / relative).is_dir(), relative)

        self.output.mkdir()
        first = producer.create_archive(root, self.output, {"sourceDateEpoch": 1700000000})
        # Entries older than the epoch must still be stamped with it: with
        # --clamp-mtime these wall-clock times would survive into the archive.
        os.utime(root / "etc", (1600000000, 1600000000))
        os.utime(root / "usr/bin/devario-container-entrypoint", (1610000000, 1610000000))
        second_output = self.base / "second"
        second_output.mkdir()
        second = producer.create_archive(root, second_output, {"sourceDateEpoch": 1700000000})
        self.assertEqual(producer.sha256_file(first), producer.sha256_file(second))
        # tarfile reads zstd only from Python 3.14, so decompress explicitly.
        with tempfile.TemporaryFile() as plain:
            subprocess.run(["zstd", "-dc", str(first)], stdout=plain, check=True)
            plain.seek(0)
            with tarfile.open(fileobj=plain, mode="r:") as archive:
                self.assertEqual({member.mtime for member in archive.getmembers()}, {1700000000})
        listing = producer.archive_listing(first)
        self.assertTrue(all(line == "./" or line.startswith("./") for line in listing))
        producer.write_checksum(first)
        self.assertEqual(
            (Path(str(first) + ".sha256")).read_text().split()[0], producer.sha256_file(first)
        )
        extracted = self.base / "extracted"
        extracted.mkdir()
        subprocess.run(
            [
                "bsdtar",
                "--numeric-owner",
                "--strip-components=1",
                "-xpf",
                str(first),
                "-C",
                str(extracted),
            ],
            check=True,
        )
        self.assertTrue((extracted / "usr/bin/devario-container-entrypoint").is_file())
        self.assertEqual((extracted / "etc/os-release").read_text().count("VERSION_ID="), 1)
        self.assertFalse((extracted / "etc/resolv.conf").exists())

    @unittest.skipUnless(shutil.which("bsdtar"), "bsdtar is required for the archive listing")
    def test_archive_listing_rejects_two_top_level_entries(self):
        bad = self.base / "bad.tar"
        with tarfile.open(bad, "w") as archive:
            for name, payload in (("one/x", b"x"), ("two/y", b"y")):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
        with self.assertRaisesRegex(ValueError, "more than one top-level"):
            producer.archive_listing(bad)
        good = self.base / "good.tar"
        with tarfile.open(good, "w") as archive:
            for name, payload in (("./", b""), ("./one/x", b"x")):
                info = tarfile.TarInfo(name)
                if name == "./":
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                else:
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
        self.assertIn("./one/x", producer.archive_listing(good))

    def test_local_inventory_shape_and_assertions(self):
        root = self.base / "root"
        write_local_record(root, "bash", "1-1")
        write_local_record(root, "devario-filesystem", "1-1")
        write_local_record(root, "shelly-cli", "3.4.2-1", "x86_64", "shelly")
        records = producer.local_inventory(root)
        self.assertEqual(records[0]["name"], "bash")
        self.assertEqual(records[1]["licenses"], ["MIT"])
        plan = self.plan()
        installed = {entry["name"]: entry["version"] for entry in plan["packages"]}
        producer.assert_inventory(plan, installed, records)

        with self.assertRaisesRegex(ValueError, "differs from the plan"):
            producer.assert_inventory(plan, {**installed, "shelly": "1-1"}, records)
        with self.assertRaisesRegex(ValueError, "differs from the plan"):
            producer.assert_inventory(plan, {"bash": "1-1", "devario-filesystem": "1-1"}, records)
        with self.assertRaisesRegex(ValueError, r"bash 2-1 != 1-1"):
            producer.assert_inventory(plan, {**installed, "bash": "2-1"}, records)
        git_entry = {
            "name": "shelly-cli-git",
            "version": "1-1",
            "architecture": "any",
            "packageBase": "shelly-cli-git",
            "licenses": ["MIT"],
            "packager": "Test",
        }
        with self.assertRaisesRegex(ValueError, "must not contain shelly-cli-git"):
            producer.assert_inventory(
                {
                    **plan,
                    "packages": [
                        *plan["packages"],
                        {"name": "shelly-cli-git", "version": "1-1", "repository": "devario-core"},
                    ],
                },
                {**installed, "shelly-cli-git": "1-1"},
                [*records, git_entry],
            )
        filesystem = {
            "name": "filesystem",
            "version": "1-1",
            "architecture": "any",
            "packageBase": "filesystem",
            "licenses": ["MIT"],
            "packager": "Test",
        }
        with self.assertRaisesRegex(ValueError, "no filesystem package"):
            producer.assert_inventory(
                {
                    **plan,
                    "packages": [
                        *plan["packages"],
                        {"name": "filesystem", "version": "1-1", "repository": "devario-core"},
                    ],
                },
                {**installed, "filesystem": "1-1"},
                [*records, filesystem],
            )

    def test_install_dates_are_pinned_to_the_build_epoch(self):
        root = self.base / "root"
        write_local_record(root, "bash", "1-1")
        desc = root / "var/lib/shelly/local/bash-1-1/desc"
        self.assertIn("%INSTALLDATE%\n0\n", desc.read_text())
        producer.normalize_install_dates(root, 1795737600)
        self.assertIn("%INSTALLDATE%\n1795737600\n", desc.read_text())
        desc.write_text(desc.read_text().replace("%INSTALLDATE%\n1795737600\n", ""))
        with self.assertRaisesRegex(ValueError, "lacks a single install date"):
            producer.normalize_install_dates(root, 1795737600)

    def test_private_key_state_is_rejected_and_public_bundle_is_required(self):
        root = self.base / "root"
        (root / "usr/share/shelly/keyrings").mkdir(parents=True)
        (root / "usr/share/shelly/keyrings/devario-core.gpg").write_text("public")
        state = root / "etc/shelly.d/gnupg/private-keys-v1.d"
        state.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Private key material"):
            producer.assert_no_key_material(root)
        shutil.rmtree(state)
        socket = root / "etc/shelly.d/gnupg/S.gpg-agent"
        socket.write_text("socket")
        with self.assertRaisesRegex(ValueError, "Private key material"):
            producer.assert_no_key_material(root)
        socket.unlink()
        (root / "usr/share/shelly/keyrings/devario-core.gpg").unlink()
        with self.assertRaisesRegex(ValueError, "lacks the Devario public keyring"):
            producer.assert_no_key_material(root)

    def test_fetch_cli_verifies_the_archive_checksum_and_profile(self):
        plan = self.plan()
        cli = next(entry for entry in plan["packages"] if entry["name"] == "shelly-cli")
        payload = b"shelly-cli-package"
        cli["sha256"] = hashlib.sha256(payload).hexdigest()
        keyring = self.base / "keyring"
        keyring.mkdir()
        (keyring / "devario.gpg").write_text("keyring")

        def fake_fetch(url, destination):
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload if url.endswith(".pkg.tar.zst") else b"sig")
            return {"etag": "", "last-modified": ""}

        def runner(work, readelf_output="", key_help="--help /usr/share/shelly/keyrings\n"):
            binaries = work / "cli/usr/bin"

            def fake_run(*args, **_kwargs):
                command = [str(arg) for arg in args]
                if command[0] == "bsdtar":
                    binaries.mkdir(parents=True, exist_ok=True)
                    for name in ("shelly", "shelly-key"):
                        binary = binaries / name
                        binary.write_text("binary")
                        binary.chmod(0o755)
                    return subprocess.CompletedProcess(command, 0, "", "")
                if command[0] == "readelf":
                    return subprocess.CompletedProcess(command, 0, readelf_output, "")
                if command[0].endswith("shelly-key"):
                    return subprocess.CompletedProcess(command, 0, key_help, "")
                return subprocess.CompletedProcess(command, 0, "", "")

            return fake_run

        cases = [
            ("ok", "", "--help /usr/share/shelly/keyrings\n", None, None),
            (
                "libalpm",
                "libalpm.so.15 => /usr/lib/libalpm.so.15\n",
                "--help /usr/share/shelly/keyrings\n",
                ValueError,
                "RLPM-only",
            ),
            ("profile", "", "--help\n", ValueError, "public-key directory patch"),
        ]
        for label, readelf_output, key_help, error, message in cases:
            with self.subTest(case=label):
                work = self.base / f"work-{label}"
                work.mkdir()
                args = self.args(work=work, keyring=keyring)
                with (
                    patch.object(producer, "fetch", side_effect=fake_fetch),
                    patch.object(
                        producer, "run", side_effect=runner(work, readelf_output, key_help)
                    ),
                ):
                    if error is None:
                        shelly, shelly_key = producer.fetch_cli(args, plan)
                        self.assertEqual(shelly, work / "cli/usr/bin/shelly")
                        self.assertEqual(shelly_key, work / "cli/usr/bin/shelly-key")
                    else:
                        self.assertIsNotNone(message)
                        with self.assertRaisesRegex(error, str(message)):
                            producer.fetch_cli(args, plan)

    @unittest.skipUnless(shutil.which("readelf"), "readelf is required for the ISA gate")
    def test_isa_gate_and_root_digest_cover_the_pruned_tree(self):
        true = shutil.which("true")
        if true is None:
            self.skipTest("true is required for the ISA gate")
        root = self.base / "root"
        (root / "usr/bin").mkdir(parents=True)
        shutil.copyfile(true, root / "usr/bin/true")
        self.output.mkdir()
        producer.isa_gate(root, self.output)
        report = json.loads((self.output / producer.ISA_REPORT).read_text())
        self.assertEqual(report["max_level"], 3)
        self.assertEqual(report["roots"][0]["elf_files"], 1)
        self.assertRegex(producer.root_digest(root), r"^[0-9a-f]{64}$")

    def test_path_and_tool_guards(self):
        with self.assertRaisesRegex(ValueError, "non-root path"):
            producer.canonical("/", "output")
        with self.assertRaisesRegex(ValueError, "without whitespace"):
            producer.canonical(self.base / "with space", "output")
        with self.assertRaisesRegex(ValueError, "positive Unix timestamp"):
            producer.epoch_from(0)
        with (
            patch.object(producer.shutil, "which", return_value=None),
            self.assertRaisesRegex(ValueError, "Missing host tool"),
        ):
            producer.require_tools(("definitely-missing",))

    def test_prepare_rejects_root_and_non_fresh_trees(self):
        with (
            patch.object(producer.os, "geteuid", return_value=0),
            self.assertRaisesRegex(ValueError, "regular user"),
        ):
            producer.prepare(self.args(), 1795737600)
        with (
            patch.object(producer.os, "geteuid", return_value=1000),
            patch.object(producer, "require_tools"),
            self.assertRaisesRegex(ValueError, "Signing requires"),
        ):
            producer.prepare(self.args(sign=True), 1795737600)
        self.work.mkdir()
        with (
            patch.object(producer.os, "geteuid", return_value=1000),
            patch.object(producer, "require_tools"),
            self.assertRaisesRegex(ValueError, "work must be fresh"),
        ):
            producer.prepare(self.args(), 1795737600)
        self.work.rmdir()
        self.output.mkdir()
        (self.output / "stale").write_text("stale")
        with (
            patch.object(producer.os, "geteuid", return_value=1000),
            patch.object(producer, "require_tools"),
            self.assertRaisesRegex(ValueError, "output must be fresh"),
        ):
            producer.prepare(self.args(), 1795737600)

    def test_repository_sync_bytes_must_match_the_verified_snapshot(self):
        root = self.base / "root"
        work = self.base / "work"
        synced = root / "var/lib/shelly/sync"
        fetched = work / "databases"
        synced.mkdir(parents=True)
        fetched.mkdir(parents=True)
        (synced / "devario-core.db").write_bytes(b"database")
        (fetched / "devario-core.db").write_bytes(b"database")
        plan = {
            "repositories": [
                {"name": "devario-core", "sha256": hashlib.sha256(b"database").hexdigest()}
            ]
        }
        producer.compare_repository_bytes(root, plan, work)
        (fetched / "devario-core.db").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "unexpected devario-core database bytes"):
            producer.compare_repository_bytes(root, plan, work)
        (synced / "devario-core.db").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed while the build was running"):
            producer.compare_repository_bytes(root, plan, work)

    def test_finalizer_runs_inside_the_target_root(self):
        root = self.base / "root"
        (root / "usr/bin").mkdir(parents=True)
        (root / "usr/bin/ldconfig").write_text("binary")
        with patch.object(producer, "run") as run:
            producer.finalizer(root, Path("usr/bin/ldconfig"), "ldconfig")
        command = run.call_args.args
        self.assertEqual(command[:3], ("chroot", root, "/usr/bin/ldconfig"))
        with self.assertRaisesRegex(ValueError, "lacks the ldconfig finalizer"):
            producer.finalizer(root, Path("usr/bin/missing"), "ldconfig")

    def test_provision_runs_the_pinned_transaction_and_finalizers(self):
        self.work.mkdir()
        self.output.mkdir()
        plan = self.plan()
        plan.update(
            uid=1000,
            gid=1001,
            sourceDateEpoch=1795737600,
            repositories=[{"name": "devario-core", "sha256": "x" * 64}],
        )
        (self.output / producer.BUILD_INPUTS).write_text(json.dumps(plan))
        runs = []
        configs = []

        class Builder:
            def isolated_config(self, source, root, keyring, destination):
                configs.append((source, root, keyring, destination))
                producer.write(destination, "[options]\n")

            def mounted_root(self, _root):
                return contextlib.nullcontext()

            def inventory(self, _shelly, _config, _names):
                return {entry["name"]: entry["version"] for entry in plan["packages"]}

        keyring = self.work / "gnupg"

        def fake_build_keyring(*_args, **_kwargs):
            keyring.mkdir()
            return keyring

        def fake_run(*args, **_kwargs):
            runs.append(tuple(str(arg) for arg in args))
            return subprocess.CompletedProcess(args, 0, "", "")

        def fake_archive(_root, output, _plan):
            path = output / producer.ARCHIVE
            path.write_bytes(b"archive")
            return path

        def fake_image(_root, output, _plan):
            path = output / "image.tar"
            path.write_bytes(b"image")
            return path

        local = [
            {
                "name": entry["name"],
                "version": entry["version"],
                "architecture": "any",
                "packageBase": entry["name"],
                "licenses": [],
                "packager": "Test",
            }
            for entry in plan["packages"]
        ]
        with (
            patch.object(producer.os, "geteuid", return_value=0),
            patch.dict(os.environ, SUDO_UID="1000"),
            patch.object(producer, "load_builder", return_value=Builder()),
            patch.object(producer, "build_keyring", side_effect=fake_build_keyring),
            patch.object(producer, "run", side_effect=fake_run),
            patch.object(producer, "compare_repository_bytes"),
            patch.object(producer, "local_inventory", return_value=local),
            patch.object(producer, "overlay_payload"),
            patch.object(producer, "run_finalizers"),
            patch.object(producer, "inject_version"),
            patch.object(producer, "prune_root"),
            patch.object(producer, "assert_no_key_material"),
            patch.object(producer, "isa_gate"),
            patch.object(producer, "root_digest", return_value="b" * 64),
            patch.object(producer, "create_archive", side_effect=fake_archive),
            patch.object(producer, "archive_listing"),
            patch.object(producer, "write_checksum"),
            patch.object(producer, "build_image", side_effect=fake_image),
            patch.object(producer, "chown_tree") as chown,
        ):
            producer.provision(self.args())
        self.assertEqual(configs[0][0], producer.CONTAINER_CONF)
        sync = next(call for call in runs if "sync" in call)
        install = next(call for call in runs if "install" in call)
        self.assertIn("--config", sync)
        self.assertLess(runs.index(sync), runs.index(install))
        for entry in plan["packages"]:
            self.assertIn(f"{entry['name']}={entry['version']}", install)
        self.assertEqual(install[-len(plan["requested"]) :], tuple(plan["requested"]))
        self.assertTrue((self.output / producer.CONTAINER_INVENTORY).is_file())
        self.assertTrue((self.output / producer.ROOT_DIGEST).is_file())
        self.assertFalse(keyring.exists())
        chown.assert_called_once_with(self.output, 1000, 1001)

    def test_provision_requires_root_and_the_sudo_owner(self):
        self.work.mkdir()
        self.output.mkdir()
        with (
            patch.object(producer.os, "geteuid", return_value=1000),
            self.assertRaisesRegex(ValueError, "requires root"),
        ):
            producer.provision(self.args())

    def test_prepare_only_writes_the_plan_without_elevation(self):
        plan = self.plan(("devario-filesystem", "shelly-cli", "glibc", "bash"))
        with (
            patch.object(producer.os, "geteuid", return_value=1000),
            patch.object(producer, "require_tools"),
            patch.object(producer, "validate_keyring", return_value="A" * 40),
            patch.object(producer, "repositories", return_value=[]),
            patch.object(producer, "preflight", return_value=plan),
            patch.object(producer, "run") as run,
        ):
            producer.prepare(self.args(prepare_only=True), 1795737600)
        self.assertTrue(self.work.is_dir())
        self.assertTrue(self.output.is_dir())
        self.assertFalse(any(call.args and call.args[0] == "sudo" for call in run.call_args_list))

    def test_full_assembly_elevates_through_unshare_and_optional_signing(self):
        plan = self.plan(("devario-filesystem", "shelly-cli"))
        args = self.args(sign=True, signing_home=self.base / "signing", signing_key="A" * 40)
        args.work.mkdir()
        args.output.mkdir()
        with (
            patch.object(producer, "preflight", return_value=plan),
            patch.object(producer, "fetch_cli", return_value=(None, None)),
            patch.object(producer, "sign_release") as sign,
            patch.dict(os.environ, DEVARIO_SUDO_NONINTERACTIVE="1"),
            patch.object(producer, "run") as run,
        ):
            producer.prepares(args, [], 1795737600)
        elevation = next(
            call.args for call in run.call_args_list if call.args and call.args[0] == "sudo"
        )
        self.assertEqual(elevation[:3], ("sudo", "-n", "--"))
        self.assertIn("unshare", elevation)
        self.assertIn("--privileged", elevation)
        self.assertIn(str(args.work), elevation)
        sign.assert_called_once_with(args.output, args.signing_home, args.signing_key, args.keyring)

    def signing_fixture(self):
        self.output.mkdir()
        plan = self.plan()
        (self.output / producer.BUILD_INPUTS).write_text(json.dumps(plan))
        archive = self.output / producer.ARCHIVE
        archive.write_bytes(b"archive")
        producer.write_checksum(archive)
        oci = self.output / f"devario-{plan['version']}.oci.tar"
        oci.write_bytes(b"oci")
        producer.write_checksum(oci)
        signing_home = self.base / "signing"
        signing_home.mkdir(mode=0o700)
        keyring = self.base / "keyring"
        keyring.mkdir()
        (keyring / "devario.gpg").write_text("keyring")
        args = self.args(
            work=None, sign=True, signing_home=signing_home, signing_key="A" * 40, keyring=keyring
        )
        return args, archive, oci

    def test_sign_only_signs_both_artifacts_in_one_helper(self):
        args, archive, oci = self.signing_fixture()
        with patch.object(producer, "run") as run:
            producer.sign_only(args)
        commands = [
            call.args for call in run.call_args_list if call.args and call.args[0] == "bash"
        ]
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertIn("devario_require_active_secret_signer", command[2])
        self.assertIn("--detach-sign", command[2])
        self.assertIn(".sig.new", command[2])
        self.assertIn("mv -f", command[2])
        paths = [str(arg) for arg in command]
        self.assertIn(str(archive), paths)
        self.assertIn(str(oci), paths)

    def test_sign_only_requires_the_oci_tarball_before_signing(self):
        args, _archive, oci = self.signing_fixture()
        oci.unlink()
        with (
            patch.object(producer, "run") as run,
            self.assertRaisesRegex(ValueError, "No assembled container image to sign"),
        ):
            producer.sign_only(args)
        run.assert_not_called()

    def test_sign_only_refuses_an_existing_signature_before_any_gpg(self):
        args, archive, oci = self.signing_fixture()
        for artifact in (archive, oci):
            signature = Path(str(artifact) + ".sig")
            signature.write_text("existing")
            with (
                patch.object(producer, "run") as run,
                self.assertRaisesRegex(ValueError, "Refusing to overwrite"),
            ):
                producer.sign_only(args)
            run.assert_not_called()
            signature.unlink()

    def test_sign_only_rejects_a_checksum_mismatch_on_either_artifact(self):
        args, archive, oci = self.signing_fixture()
        for artifact in (archive, oci):
            checksum = Path(str(artifact) + ".sha256")
            original = checksum.read_text()
            checksum.write_text("0" * 64 + "  " + artifact.name + "\n")
            with (
                patch.object(producer, "run") as run,
                self.assertRaisesRegex(ValueError, "checksum does not match"),
            ):
                producer.sign_only(args)
            run.assert_not_called()
            checksum.write_text(original)

    def test_second_signature_failure_leaves_no_partial_release(self):
        args, archive, oci = self.signing_fixture()

        def fake_run(*_args, **_kwargs):
            # Simulate the bash helper signing the first artifact into a
            # temporary path and then failing on the second.
            Path(str(archive) + ".sig.new").write_text("partial")
            raise subprocess.CalledProcessError(1, "bash")

        with (
            patch.object(producer, "run", side_effect=fake_run),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            producer.sign_only(args)
        for artifact in (archive, oci):
            self.assertFalse(Path(str(artifact) + ".sig").exists())
            self.assertFalse(Path(str(artifact) + ".sig.new").exists())

    def test_signing_requires_key_material_and_a_private_home(self):
        self.output.mkdir()
        (self.output / producer.ARCHIVE).write_bytes(b"archive")
        with self.assertRaisesRegex(ValueError, "requires --signing-home"):
            producer.sign_only(self.args(work=None, sign=True))
        signing_home = self.base / "signing"
        signing_home.mkdir(mode=0o755)
        with self.assertRaisesRegex(ValueError, "mode 0700"):
            producer.sign_only(
                self.args(work=None, sign=True, signing_home=signing_home, signing_key="A" * 40)
            )

    def test_image_stage_sets_labels_entrypoint_and_a_pure_copy(self):
        root = self.base / "root"
        root.mkdir()
        (root / "usr").mkdir()
        self.output.mkdir()
        plan = self.plan()

        def fake_run(*args, **kwargs):
            command = [str(arg) for arg in args]
            if command[:2] == ["buildah", "commit"]:
                Path(command[command.index("--iidfile") + 1]).write_text("sha256:imageid\n")
            if command[:2] == ["buildah", "push"]:
                Path(command[command.index("--digestfile") + 1]).write_text("sha256:manifest\n")
                layout = Path(command[-1].split(":", 1)[1])
                layout.mkdir()
                for name in ("blobs", "index.json", "oci-layout"):
                    (layout / name).write_bytes(b"layout")
            if command[0] == "tar":
                kwargs["stdout"].write(b"oci-tar")
            return subprocess.CompletedProcess(command, 0, "", "")

        with (
            patch.object(producer, "require_tools"),
            patch.object(producer, "run", side_effect=fake_run) as run,
        ):
            tarball = producer.build_image(root, self.output, plan)
        self.assertTrue(tarball.is_file())
        labels = json.loads((self.output / producer.IMAGE_LABELS).read_text())
        self.assertEqual(labels["labels"]["org.opencontainers.image.version"], plan["version"])
        self.assertEqual(labels["labels"]["org.opencontainers.image.revision"], plan["revision"])
        self.assertEqual(labels["imageId"], "sha256:imageid")
        self.assertEqual(labels["manifestDigest"], "sha256:manifest")
        commands = [[str(arg) for arg in call.args] for call in run.call_args_list]
        self.assertTrue(
            any(
                command[:4] == ["buildah", "from", "--name", command[3]]
                and command[-1] == "scratch"
                for command in commands
            )
        )
        copy = next(command for command in commands if command[:2] == ["buildah", "copy"])
        self.assertIn("--timestamp", copy)
        self.assertEqual(copy[-1], "/")
        config = next(command for command in commands if command[:2] == ["buildah", "config"])
        self.assertIn("--entrypoint", config)
        self.assertIn("--label", config)
        self.assertIn("LANG=C.UTF-8", config)
        commit = next(command for command in commands if command[:2] == ["buildah", "commit"])
        self.assertIn("--source-date-epoch", commit)
        self.assertIn("--rewrite-timestamp", commit)
        push = next(command for command in commands if command[:2] == ["buildah", "push"])
        self.assertTrue(push[-1].startswith("oci:"))
        self.assertFalse(Path(push[-1].split(":", 1)[1]).exists())
        archive = next(command for command in commands if command[0] == "tar")
        self.assertIn(f"--mtime=@{plan['sourceDateEpoch']}", archive)
        self.assertIn("--sort=name", archive)
        self.assertEqual(tarball.read_bytes(), b"oci-tar")

    def test_version_labels_are_derived_from_the_source_epoch(self):
        self.assertEqual(producer.version_from_epoch(1795737600), "base-20261127")
        self.assertEqual(producer.created_from_epoch(1795737600), "2026-11-27T00:00:00Z")
        self.assertEqual(
            producer.plan_digest([{"name": "a"}]), producer.plan_digest([{"name": "a"}])
        )
        self.assertNotEqual(
            producer.plan_digest([{"name": "a"}]), producer.plan_digest([{"name": "b"}])
        )


class ContainerConsumerTests(unittest.TestCase):
    def read(self, relative):
        return (PROJECT / relative).read_text()

    def test_consumers_request_the_published_toolchain_metapackage(self):
        nspawn = self.read("scripts/build-packages-nspawn.sh")
        packages = self.read("scripts/build-packages.sh")
        readme = self.read("README.md")
        for name, text in (
            ("build-packages-nspawn.sh", nspawn),
            ("build-packages.sh", packages),
            ("README.md", readme),
        ):
            with self.subTest(file=name):
                self.assertNotIn("base-devel", text)
                self.assertIn("devario-devel", text)
        self.assertIn("devario-devel git sudo python", nspawn)
        self.assertIn("build_dependencies=('devario-devel')", packages)
        self.assertIn("util-linux devario-devel git", readme)

    def test_consumer_keeps_the_archive_container_configuration(self):
        nspawn = self.read("scripts/build-packages-nspawn.sh")
        start = nspawn.index('if [[ ! -f "$container_root/etc/shelly.conf" ]]')
        install_at = nspawn.index(
            'install -Dm644 "$project_dir/packages/devario-base/shelly.conf"'
        )
        self.assertLess(start, install_at, "the installed-system conf must stay a fallback")
        container_conf = self.read("packages/devario-container-base/shelly.conf")
        self.assertNotIn("DownloadUser = ", container_conf)
        self.assertIn("DisableSandboxNetwork", container_conf)
        base_conf = self.read("packages/devario-base/shelly.conf")
        self.assertIn("DownloadUser = shelly-downloader", base_conf)

    def test_package_construction_uses_the_native_shelly_builder(self):
        build = self.read("scripts/build-packages.sh")
        self.assertNotIn("makepkg", build)
        self.assertNotIn("repo-add", build)
        self.assertIn('shelly build "${build_args[@]}" ./PKGBUILD', build)
        self.assertIn("shelly repo-db add", build)
        self.assertIn("--package-destination", build)
        self.assertIn('packager = "$expected_packager"', build)
        self.assertIn('package_name="${package_name#packages/}"', build)

    def test_container_base_is_a_known_build_target(self):
        packages = self.read("scripts/build-packages.sh")
        order = packages.split("package_order=(", 1)[1].split("\n)", 1)[0]
        self.assertIn("devario-container-base", order)

    def test_validation_runs_the_producer_contract_tests(self):
        validate = self.read("scripts/validate.sh")
        self.assertIn("scripts/build-container-base.py", validate)
        self.assertIn("tests/test-container-producer.py", validate)
        self.assertIn('python3 "$project_dir/tests/test-container-producer.py"', validate)


if __name__ == "__main__":
    unittest.main()
