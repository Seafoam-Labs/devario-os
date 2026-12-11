#!/usr/bin/env python3
# Copyright (c) 2026 respective contributors
# SPDX-FileCopyrightText: Copyright (c) respective contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# ANN401: the plan and repository snapshots are dynamic JSON; S603: fixed
# external tools; T201: CLI status output. RUF100 keeps editors with a narrower
# Ruff profile from flagging these deliberate suppressions as unused.
# ruff: noqa: ANN401, S603, T201, RUF100
"""Build the signed Devario nspawn bootstrap archive and its OCI image.

The archive is the artifact `scripts/build-packages-nspawn.sh` consumes: one
top-level directory, a detached signature at `<url>.sig`, and an extracted root
that identifies as `ID=devario`. The image is a pure `FROM scratch` copy of the
same pruned tree, so both lanes share one transaction and one inventory.

Assembly is unprivileged until the target-root transaction, which runs through
`sudo unshare --mount` and the pinned assembler's `mounted_root()`. Release
signing is a separate step: omit `--work` with `--sign` to sign an already
assembled output directory — the archive and the OCI tarball — on the machine
that holds the production key.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any, NoReturn

PROJECT = Path(__file__).resolve().parents[1]
DEFAULTS = PROJECT / "repositories/defaults.json"
CONTAINER_RECIPE = PROJECT / "packages/devario-container-base"
CONTAINER_CONF = CONTAINER_RECIPE / "shelly.conf"
CONTAINER_ENTRYPOINT = CONTAINER_RECIPE / "devario-container-entrypoint"
REPOSITORY_LIBRARY = PROJECT / "scripts/lib/repository.sh"

ARCH = "x86_64"
ARCHIVE = "devario-bootstrap-x86_64.tar.zst"
BUILD_INPUTS = "build-inputs.json"
REPOSITORY_SNAPSHOT = "repository-snapshot.json"
DEPENDENCY_AUDIT = "dependency-audit.json"
CONTAINER_INVENTORY = "CONTAINER-INVENTORY.json"
ISA_REPORT = "isa.json"
ROOT_DIGEST = "root-digest.txt"
IMAGE_LABELS = "image-labels.json"
IMAGE_TITLE = "Devario base container"
IMAGE_DESCRIPTION = "Devario Linux base container image"
SOURCE = "https://github.com/Seafoam-Labs/devario-os"
LICENSE = "GPL-3.0-or-later"
SHELLY_CLI = "shelly-cli"
FILESYSTEM = "devario-filesystem"
KEYRING_PACKAGE = "devario-keyring"
SOCKET_UNITS = (
    "dirmngr",
    "gpg-agent",
    "gpg-agent-browser",
    "gpg-agent-extra",
    "gpg-agent-ssh",
    "keyboxd",
)
SOCKETS_WANTS = "usr/lib/systemd/system/sockets.target.wants"
MAX_EPOCH = 4_102_444_800
SIGNING_HOME_MODE = 0o700

# Directories whose contents are build state, not image data. The directories
# themselves stay so devario-filesystem keeps /tmp's sticky bit, /root's 0700
# mode and every mount point.
PRUNE_DIRECTORIES = (
    "dev",
    "proc",
    "sys",
    "run",
    "tmp",
    "var/tmp",
    "root",
    "var/log",
    "var/cache/shelly/pkg",
    "var/lib/shelly/sync",
    "etc/shelly.d/gnupg",
)
PRUNE_FILES = ("etc/resolv.conf", "etc/machine-id", "var/cache/ldconfig/aux-cache")
GPG_STATE_NAMES = ("private-keys-v1.d", "openpgp-revocs.d")

# GNU tar excludes are defence in depth after prune_root(): the same paths must
# be absent from both the archive and the image. ./var/log is included because
# Shelly's build log records timestamps and absolute work paths.
ARCHIVE_EXCLUDES = (
    "./var/cache/shelly/pkg/*",
    "./var/lib/shelly/sync/*",
    "./dev/*",
    "./proc/*",
    "./sys/*",
    "./run/*",
    "./tmp/*",
    "./var/tmp/*",
    "./root/*",
    "./var/log/*",
    "./etc/shelly.d/gnupg/*",
    "./etc/resolv.conf",
    "./etc/machine-id",
    "./var/cache/ldconfig/aux-cache",
    "*/private-keys-v1.d/*",
    "*/openpgp-revocs.d/*",
)


def fail(message: str) -> NoReturn:
    raise ValueError(message)


def run(*args: object, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    check = kwargs.pop("check", True)
    return subprocess.run([str(arg) for arg in args], check=check, **kwargs)


def module_from(path: Path | str, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        fail(f"Cannot load module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path: Path | str, content: str | bytes, mode: int = 0o644) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    path.chmod(mode)


def write_json(path: Path | str, value: Any, *, mode: int = 0o644, compact: bool = False) -> None:
    if compact:
        text = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    else:
        text = json.dumps(value, indent=2, sort_keys=True) + "\n"
    write(path, text, mode)


def sha256_file(path: Path | str) -> str:
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def canonical(value: Path | str, label: str) -> Path:
    path = Path(value).expanduser().resolve()
    if path == Path("/") or re.search(r"[\s:]", str(path)):
        fail(f"{label} must be a non-root path without whitespace or colons")
    return path


def require_tools(names: Sequence[str]) -> None:
    missing = [name for name in names if not shutil.which(name)]
    if missing:
        fail("Missing host tool(s): " + ", ".join(missing))


def epoch_from(value: int | str | None) -> int:
    epoch = (
        int(value) if value is not None else int(os.environ.get("SOURCE_DATE_EPOCH", time.time()))
    )
    if epoch < 1 or epoch > MAX_EPOCH:
        fail("--source-date-epoch must be a positive Unix timestamp")
    return epoch


def version_from_epoch(epoch: int) -> str:
    return "base-" + time.strftime("%Y%m%d", time.gmtime(epoch))


def created_from_epoch(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def plan_digest(packages: list[dict[str, Any]]) -> str:
    encoded = json.dumps(packages, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def load_audit() -> Any:
    return module_from(PROJECT / "scripts/audit-iso-repositories.py", "container_dependency_audit")


def validate_keyring(keyring: Path) -> str:
    result = run(
        "bash",
        "-euc",
        'source "$1"; devario_validate_keyring_bundle "$2" devario-core production; '
        'printf "%s\\n" "$DEVARIO_ACTIVE_SIGNER"',
        "container-producer",
        REPOSITORY_LIBRARY,
        keyring,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        fail("The Devario keyring bundle is invalid: " + result.stderr.strip())
    signer = result.stdout.strip()
    if not re.fullmatch(r"[0-9A-F]{40}([0-9A-F]{24})?", signer):
        fail("The keyring bundle has no single active-signer fingerprint")
    return signer


def repositories(keyring_signer: str) -> list[dict[str, str]]:
    data = json.loads(DEFAULTS.read_text())
    entries = data.get("repositories")
    if data.get("schemaVersion") != 1 or not isinstance(entries, list) or not entries:
        fail("repositories/defaults.json has an unsupported shape")
    if entries[0].get("name") != "devario-core":
        fail("devario-core must be the first repository")
    seen = set()
    result = []
    for entry in entries:
        name = entry.get("name", "")
        if name == "devario-managed" or not re.fullmatch(r"devario-[a-z0-9-]+", name):
            fail(f"Invalid or duplicate public repository: {name}")
        if name in seen:
            fail(f"Invalid or duplicate public repository: {name}")
        if entry.get("activeSigner") != keyring_signer:
            fail(f"{name} needs a separately configured trusted key bundle")
        server = entry.get("server", "").replace("$arch", ARCH)
        if "$" in server or not server.startswith("https://"):
            fail(f"{name} server is not an expanded credential-free HTTPS URL")
        if re.search(r"[\s@?#\\%]", server) or "//" in server[len("https://") :]:
            fail(f"{name} server is not a canonical credential-free HTTPS URL")
        seen.add(name)
        result.append(
            {
                "name": name,
                "server": server.rstrip("/"),
                "database": f"{server.rstrip('/')}/{name}.db",
            }
        )
    return result


def requested_packages() -> list[str]:
    result = run(
        "bash",
        "-euc",
        'source ./PKGBUILD; printf "%s\\n" "${depends[@]}"',
        cwd=CONTAINER_RECIPE,
        capture_output=True,
        text=True,
    )
    requested = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not requested:
        fail("devario-container-base declares no dependencies")
    for name in requested:
        if not re.fullmatch(r"[A-Za-z0-9@._+-]+", name):
            fail(f"Unsafe dependency name in devario-container-base: {name}")
    if requested[0] != FILESYSTEM:
        fail("devario-filesystem must stay first in the container dependency order")
    return requested


def fetch(url: str, destination: Path) -> dict[str, str]:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    headers = Path(str(destination) + ".headers")
    temporary = Path(str(destination) + ".part")
    try:
        run(
            "curl",
            "--fail",
            "--location",
            "--show-error",
            "--silent",
            "--dump-header",
            headers,
            "--output",
            temporary,
            url,
        )
        temporary.replace(destination)
        values = {"etag": "", "last-modified": ""}
        for line in headers.read_text(errors="replace").splitlines():
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() in values:
                values[key.strip().lower()] = value.strip()
        return values
    finally:
        temporary.unlink(missing_ok=True)
        headers.unlink(missing_ok=True)


def fetch_repositories(
    work: Path, entries: list[dict[str, str]], keyring: Path, audit: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    databases = work / "databases"
    databases.mkdir(parents=True)
    bundle = keyring / "devario.gpg"
    if not (keyring.is_dir() and not keyring.is_symlink()) or not bundle.is_file():
        fail(f"Missing Devario public keyring bundle: {keyring}")
    snapshot = []
    all_packages = []
    for entry in entries:
        name = entry["name"]
        database = databases / f"{name}.db"
        signature = databases / f"{name}.db.sig"
        headers = fetch(entry["database"], database)
        fetch(entry["database"] + ".sig", signature)
        run("gpgv", "--keyring", bundle, signature, database)
        records = audit.records(database, name)
        if not records:
            fail(f"Repository database contains no packages: {name}")
        all_packages.extend(records)
        snapshot.append(
            {
                "name": name,
                "server": entry["server"],
                "url": entry["database"],
                "sha256": sha256_file(database),
                "size": database.stat().st_size,
                "etag": headers["etag"],
                "lastModified": headers["last-modified"],
                "packageCount": len(records),
            }
        )
    return snapshot, all_packages


def unsatisfied_versioned_provides(selected: dict[str, Any]) -> dict[str, list[str]]:
    # Shelly silently drops a package whose exact "=" dependency no selected
    # package provides at that version, and the transaction still reports
    # success. That happens when repository metadata names a soname version the
    # provider does not publish (measured 2026-12-05: audit needs
    # libkrb5.so=3-64 while krb5 publishes an unversioned libkrb5.so). Detect it
    # from the verified databases instead of after a full transaction.
    provided = set()
    for name, entry in selected.items():
        provided.add((name, entry["version"]))
        for value in entry.get("provides", []):
            key, _, version = value.partition("=")
            provided.add((key, version))
    result = {}
    for name, entry in selected.items():
        unsatisfied = []
        for dependency in entry.get("depends", []):
            match = re.fullmatch(r"([^<>=]+)=(.+)", dependency)
            if match and (match.group(1), match.group(2)) not in provided:
                unsatisfied.append(dependency)
        if unsatisfied:
            result[name] = unsatisfied
    return result


def validate_closure(
    selected: dict[str, Any], missing: dict[str, list[str]], unsatisfied: dict[str, list[str]]
) -> None:
    if missing:
        details = "; ".join(
            f"{name} (required by {', '.join(parents)})" for name, parents in missing.items()
        )
        fail("Unresolved container dependencies: " + details)
    if unsatisfied:
        details = "; ".join(
            f"{name} requires {', '.join(dependencies)}"
            for name, dependencies in unsatisfied.items()
        )
        fail("The pinned container closure has unsatisfied exact dependencies: " + details)
    for name in (FILESYSTEM, KEYRING_PACKAGE, SHELLY_CLI):
        if name not in selected:
            fail(f"The container closure does not contain {name}")
    if selected[SHELLY_CLI].get("repository") != "devario-core":
        fail("The container closure must use the devario-core shelly-cli package")
    for name in ("filesystem", "shelly", "devario-base", "shelly-cli-git"):
        if name in selected:
            fail(f"The container closure must not contain {name}")


def preflight(
    args: argparse.Namespace, entries: list[dict[str, str]], epoch: int
) -> dict[str, Any]:
    audit = load_audit()
    snapshot, packages = fetch_repositories(args.work, entries, args.keyring, audit)
    requested = requested_packages()
    selected, missing = audit.resolve(requested, packages)
    unsatisfied = unsatisfied_versioned_provides(selected)
    write_json(args.output / REPOSITORY_SNAPSHOT, {"schemaVersion": 1, "repositories": snapshot})
    write_json(
        args.output / DEPENDENCY_AUDIT,
        {
            "requested": requested,
            "missing": missing,
            "selected": [selected[name] for name in sorted(selected)],
            "complete": not missing and not unsatisfied,
            "unsatisfiedVersionedProvides": unsatisfied,
            "scope": audit.SCOPE,
        },
    )
    validate_closure(selected, missing, unsatisfied)
    version = version_from_epoch(epoch)
    plan_packages = []
    for name in sorted(selected):
        package = selected[name]
        if not package.get("sha256"):
            fail(f"Repository record for {name} lacks a package checksum")
        if not re.fullmatch(r"[A-Za-z0-9@._+:-]+\.pkg\.tar\.zst", package["filename"]):
            fail(f"Repository record for {name} has an unsafe filename")
        plan_packages.append(
            {
                "name": package["name"],
                "version": package["version"],
                "repository": package["repository"],
                "filename": package["filename"],
                "sha256": package["sha256"],
            }
        )
    revision = plan_digest(plan_packages)
    zstd = run("zstd", "--version", capture_output=True, text=True).stdout.strip()
    plan = {
        "schemaVersion": 1,
        "sourceDateEpoch": epoch,
        "version": version,
        "revision": revision,
        "zstd": zstd,
        "requested": requested,
        "packages": plan_packages,
        "repositories": snapshot,
        "archive": {
            "name": ARCHIVE,
            "tarOptions": [
                "--numeric-owner",
                "--xattrs",
                "--acls",
                "--sort=name",
                "--pax-option=delete=atime,delete=ctime",
                f"--mtime=@{epoch}",
            ],
            "zstd": ["--long", "-19", "-T1"],
            "prunedContents": list(PRUNE_DIRECTORIES),
            "excludedFiles": list(PRUNE_FILES),
            "excludes": list(ARCHIVE_EXCLUDES),
        },
        "uid": os.getuid(),
        "gid": os.getgid(),
    }
    write_json(args.output / BUILD_INPUTS, plan)
    return plan


def load_builder(work: Path) -> Any:
    # Reuse the pinned assembler's mount handling instead of implementing a
    # second RLPM target-root setup and teardown.
    bundle = PROJECT / "tools/devario-iso-builder"
    lock = json.loads((bundle / "source.lock.json").read_text())
    archive = bundle / lock["archive"]
    if sha256_file(archive) != lock["sha256"]:
        fail("Devario builder archive checksum mismatch")
    destination = work / "assembler"
    destination.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(destination, filter="data")
    return module_from(destination / "devario-iso-builder/builder.py", "container_root_builder")


def package(plan: dict[str, Any], name: str) -> dict[str, Any]:
    for entry in plan["packages"]:
        if entry["name"] == name:
            return entry
    fail(f"The container plan does not contain {name}")


def repository(plan: dict[str, Any], name: str) -> dict[str, Any]:
    for entry in plan["repositories"]:
        if entry["name"] == name:
            return entry
    fail(f"The container plan does not contain repository {name}")


def fetch_cli(args: argparse.Namespace, plan: dict[str, Any]) -> tuple[Path, Path]:
    cli_package = package(plan, SHELLY_CLI)
    server = repository(plan, cli_package["repository"])["server"]
    package_path = args.work / "packages" / cli_package["filename"]
    signature = Path(str(package_path) + ".sig")
    fetch(f"{server}/{cli_package['filename']}", package_path)
    fetch(f"{server}/{cli_package['filename']}.sig", signature)
    if sha256_file(package_path) != cli_package["sha256"]:
        fail("The downloaded shelly-cli archive does not match the repository checksum")
    run("gpgv", "--keyring", args.keyring / "devario.gpg", signature, package_path)
    cli_root = args.work / "cli"
    cli_root.mkdir()
    run("bsdtar", "-xf", package_path, "-C", cli_root, "usr/bin/shelly", "usr/bin/shelly-key")
    shelly = cli_root / "usr/bin/shelly"
    shelly_key = cli_root / "usr/bin/shelly-key"
    if not all(path.is_file() and os.access(path, os.X_OK) for path in (shelly, shelly_key)):
        fail("The shelly-cli package must contain usr/bin/shelly and usr/bin/shelly-key")
    dynamic = run("readelf", "-d", shelly, capture_output=True, text=True, check=False)
    if dynamic.returncode != 0:
        fail("Cannot inspect the extracted Shelly CLI: " + dynamic.stderr.strip())
    if "libalpm.so" in dynamic.stdout:
        fail("The container producer requires the RLPM-only Devario Shelly CLI")
    probe = run(shelly, "list", "standard", "--help", capture_output=True, text=True, check=False)
    if probe.returncode != 0:
        fail("The extracted Shelly CLI does not run: " + probe.stderr.strip())
    key_help = run(shelly_key, "--help", capture_output=True, text=True, check=False)
    if key_help.returncode != 0:
        fail("The extracted shelly-key does not run: " + key_help.stderr.strip())
    if "/usr/share/shelly/keyrings" not in key_help.stdout:
        fail("The shelly-cli package predates the Devario public-key directory patch")
    return shelly, shelly_key


def build_keyring(shelly_key: Path, args: argparse.Namespace, work: Path) -> Path:
    keyring = work / "gnupg"
    keyring.mkdir(mode=0o700)
    write(keyring / "pubring.gpg", b"", 0o644)
    write(keyring / "secring.gpg", b"", 0o600)
    run(shelly_key, "--init", keyring)
    run(shelly_key, "--gpgdir", keyring, "--populate-from", args.keyring, "--populate", "devario")
    if not (keyring / "pubring.gpg").stat().st_size or not (keyring / "trustdb.gpg").is_file():
        fail("The temporary build keyring is not in the libalpm-compatible format")
    if (keyring / "pubring.kbx").exists():
        fail("The temporary build keyring is not in the libalpm-compatible format")
    return keyring


def compare_repository_bytes(root: Path, plan: dict[str, Any], work: Path) -> None:
    for entry in plan["repositories"]:
        name = entry["name"]
        synced = root / "var/lib/shelly/sync" / f"{name}.db"
        fetched = work / "databases" / f"{name}.db"
        if not synced.is_file() or sha256_file(synced) != sha256_file(fetched):
            fail(f"Shelly resolved against unexpected {name} database bytes")
        if sha256_file(fetched) != entry["sha256"]:
            fail(f"The verified {name} database changed while the build was running")


def local_inventory(root: Path) -> list[dict[str, Any]]:
    directory = root / "var/lib/shelly/local"
    records = []
    for desc in sorted(directory.glob("*/desc")):
        lines = desc.read_text().splitlines()
        fields = {}
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.startswith("%") and line.endswith("%"):
                key = line[1:-1]
                index += 1
                values = []
                while index < len(lines) and lines[index] != "":
                    values.append(lines[index])
                    index += 1
                fields[key] = values
            else:
                index += 1
        required = {key: (fields.get(key) or [""])[0] for key in ("NAME", "VERSION", "ARCH")}
        if not all(required.values()):
            fail(f"Incomplete installed package record: {desc}")
        records.append(
            {
                "name": required["NAME"],
                "version": required["VERSION"],
                "architecture": required["ARCH"],
                "packageBase": (fields.get("BASE") or [required["NAME"]])[0],
                "licenses": sorted(fields.get("LICENSE", [])),
                "packager": (fields.get("PACKAGER") or [""])[0],
            }
        )
    records.sort(key=lambda item: item["name"])
    if not records or len({item["name"] for item in records}) != len(records):
        fail("Installed package inventory is empty or ambiguous")
    return records


def assert_inventory(
    plan: dict[str, Any], installed: dict[str, str], local: list[dict[str, Any]]
) -> None:
    planned = {entry["name"]: entry["version"] for entry in plan["packages"]}
    if set(installed) != set(planned):
        missing = sorted(set(planned) - set(installed))
        extra = sorted(set(installed) - set(planned))
        fail(
            f"Installed container set differs from the plan: missing {missing}, unexpected {extra}"
        )
    for name, version in planned.items():
        if installed[name] != version:
            fail(
                f"Installed container package differs from the plan: "
                f"{name} {installed[name]} != {version}"
            )
    observed = {entry["name"]: entry["version"] for entry in local}
    if observed != planned:
        fail("The target root package database differs from the installed inventory")
    if FILESYSTEM not in planned or "filesystem" in planned:
        fail("The container closure must contain devario-filesystem and no filesystem package")
    if package(plan, SHELLY_CLI)["repository"] != "devario-core":
        fail("The container closure must use the devario-core shelly-cli package")
    for name in ("shelly", "devario-base", "shelly-cli-git"):
        if name in planned:
            fail(f"The container closure must not contain {name}")


def overlay_payload(root: Path) -> None:
    # Mirror devario-container-base's package() so the archive carries the same
    # configuration and entrypoint the image labels reference, without adding
    # the metapackage itself to the local database.
    write(root / "etc/shelly.conf", CONTAINER_CONF.read_text(), 0o644)
    write(root / "usr/bin/devario-container-entrypoint", CONTAINER_ENTRYPOINT.read_text(), 0o755)
    for relative in (
        "etc/shelly.d/gnupg",
        "etc/shelly.d/hooks",
        "usr/share/rlpm/hooks",
        "var/cache/shelly/pkg",
        "var/lib/shelly",
        SOCKETS_WANTS,
    ):
        (root / relative).mkdir(parents=True, exist_ok=True)
        (root / relative).chmod(0o755)
    for unit in SOCKET_UNITS:
        link = root / SOCKETS_WANTS / f"{unit}@etc-shelly.d-gnupg.socket"
        target = f"../{unit}@.socket"
        if link.is_symlink():
            if link.readlink().as_posix() != target:
                fail(f"Unexpected socket link in the container root: {link}")
        elif link.exists():
            fail(f"Unexpected socket unit in the container root: {link}")
        else:
            link.symlink_to(target)


def remove_contents(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if not path.is_dir():
        return
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def prune_root(root: Path) -> None:
    for relative in PRUNE_DIRECTORIES:
        remove_contents(root / relative)
    for relative in PRUNE_FILES:
        path = root / relative
        if path.is_symlink() or path.is_file():
            path.unlink()
    for directory, dirnames, filenames in os.walk(root):
        current = Path(directory)
        for name in list(dirnames):
            if name in GPG_STATE_NAMES:
                shutil.rmtree(current / name)
                dirnames.remove(name)
        if current.name == "gnupg":
            for name in filenames:
                if name.startswith("S."):
                    (current / name).unlink()


def assert_no_key_material(root: Path) -> None:
    for directory, dirnames, filenames in os.walk(root):
        current = Path(directory)
        for name in dirnames:
            if name in GPG_STATE_NAMES:
                fail(f"Private key material survived into the container root: {current / name}")
        for name in filenames:
            if name == "secring.gpg" or (current.name == "gnupg" and name.startswith("S.")):
                fail(f"Private key material survived into the container root: {current / name}")
    if not (root / "usr/share/shelly/keyrings/devario-core.gpg").is_file():
        fail("The container root lacks the Devario public keyring bundle")


def finalizer(root: Path, relative: Path, name: str) -> None:
    path = root / relative
    if not path.is_file():
        fail(f"The container root lacks the {name} finalizer: /{relative}")
    run("chroot", root, "/" + relative.as_posix(), env=dict(os.environ, TZ="UTC", LANG="C.UTF-8"))


def run_finalizers(root: Path) -> None:
    # Hooks normally run these inside the root during the transaction; run them
    # again so the archive and image carry the generated outputs even if hook
    # ordering or cancellation skipped one.
    finalizer(root, Path("usr/bin/ldconfig"), "ldconfig")
    finalizer(root, Path("usr/bin/update-ca-trust"), "update-ca-trust")


def normalize_install_dates(root: Path, epoch: int) -> None:
    # The local database records the transaction wall-clock time per package,
    # which would make otherwise identical builds differ. The archive is dated
    # by the build epoch, so pin the field to it.
    for desc in sorted((root / "var/lib/shelly/local").glob("*/desc")):
        text = desc.read_text()
        replaced, count = re.subn(r"(?m)^(%INSTALLDATE%\n)[0-9]+$", rf"\g<1>{epoch}", text)
        if count != 1:
            fail(f"Installed package record lacks a single install date: {desc}")
        if replaced != text:
            desc.write_text(replaced)


def inject_version(root: Path, version: str) -> None:
    path = root / "etc/os-release"
    if not path.is_file() or path.is_symlink():
        fail("The container root lacks a safe /etc/os-release")
    lines = path.read_text().splitlines()
    if not any(re.fullmatch(r'ID="?devario"?', line) for line in lines):
        fail("The container root does not identify as Devario")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        fail("The generated image version is not safe for os-release")
    result = []
    inserted = False
    for line in lines:
        if line.startswith("VERSION_ID="):
            continue
        result.append(line)
        if line.startswith("NAME=") and not inserted:
            result.append(f"VERSION_ID={version}")
            inserted = True
    if not inserted:
        result.append(f"VERSION_ID={version}")
    encoded = "\n".join(result) + "\n"
    write(path, encoded, 0o644)
    library = root / "usr/lib/os-release"
    if library.exists() and not library.is_symlink():
        write(library, encoded, 0o644)


def create_archive(root: Path, output: Path, plan: dict[str, Any]) -> Path:
    archive = output / ARCHIVE
    tar = [
        "tar",
        "--numeric-owner",
        "--xattrs",
        "--acls",
        "--sort=name",
        "--pax-option=delete=atime,delete=ctime",
        # Every entry is stamped with the build epoch. --clamp-mtime is not
        # enough: it only rewrites entries newer than the epoch, so the
        # transaction's own directories and generated files keep wall-clock
        # mtimes and two builds of one plan differ.
        f"--mtime=@{plan['sourceDateEpoch']}",
    ]
    tar.extend(f"--exclude={pattern}" for pattern in ARCHIVE_EXCLUDES)
    tar.extend(["-C", root, "-c", "."])
    zstd = ["zstd", "--long", "-19", "-T1", "-q", "-o", archive, "-"]
    environment = dict(os.environ, TZ="UTC", LC_ALL="C")
    with tempfile.TemporaryFile() as tar_error:
        tar_process = subprocess.Popen(
            [str(arg) for arg in tar], stdout=subprocess.PIPE, stderr=tar_error, env=environment
        )
        zstd_process = subprocess.Popen(
            [str(arg) for arg in zstd],
            stdin=tar_process.stdout,
            stderr=subprocess.PIPE,
            env=environment,
        )
        if tar_process.stdout is not None:
            tar_process.stdout.close()
        _, zstd_error = zstd_process.communicate()
        tar_status = tar_process.wait()
        tar_error.seek(0)
        tar_message = tar_error.read().decode(errors="replace").strip()
    if tar_status != 0:
        fail(f"tar failed: {tar_message}")
    if zstd_process.returncode != 0:
        fail(f"zstd failed: {zstd_error.decode(errors='replace').strip()}")
    if not archive.is_file() or archive.stat().st_size == 0:
        fail("The container archive was not created")
    return archive


def archive_listing(archive: Path) -> list[str]:
    result = run("bsdtar", "-tf", archive, capture_output=True, text=True)
    lines = [line for line in result.stdout.splitlines() if line]
    if not lines:
        fail("The container archive is empty")
    for line in lines:
        if line == "./":
            continue
        if (
            not line.startswith("./")
            or line in ("./..", "./../")
            or "/../" in line
            or line.endswith("/..")
        ):
            fail(f"The container archive has more than one top-level entry: {line}")
    return lines


def write_checksum(path: Path) -> Path:
    checksum = Path(str(path) + ".sha256")
    write(checksum, f"{sha256_file(path)}  {path.name}\n")
    return checksum


def verify_checksum(path: Path) -> None:
    checksum = Path(str(path) + ".sha256")
    if checksum.is_file():
        fields = checksum.read_text().split()
        if not fields or not re.fullmatch(r"[0-9a-f]{64}", fields[0]):
            fail(f"Malformed archive checksum file: {checksum}")
        if fields[0] != sha256_file(path):
            fail(f"The archive checksum does not match {checksum}")
    else:
        write_checksum(path)


def root_digest(root: Path) -> str:
    result = run(
        sys.executable,
        PROJECT / "scripts/tree-closure-digest.py",
        "--root",
        root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        fail("tree-closure-digest.py failed: " + result.stderr.strip())
    digest = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        fail("tree-closure-digest.py did not return a sha256 digest")
    return digest


def isa_gate(root: Path, output: Path) -> None:
    result = run(
        sys.executable,
        PROJECT / "scripts/verify-root-isa.py",
        "--max-level",
        "3",
        "--json",
        output / ISA_REPORT,
        root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.stdout.strip():
        print(result.stdout.strip(), flush=True)
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr, flush=True)
    if result.returncode != 0:
        fail("The assembled container root exceeds x86-64-v3")


def image_labels(plan: dict[str, Any]) -> dict[str, str]:
    return {
        "org.opencontainers.image.title": IMAGE_TITLE,
        "org.opencontainers.image.description": IMAGE_DESCRIPTION,
        "org.opencontainers.image.version": plan["version"],
        "org.opencontainers.image.revision": plan["revision"],
        "org.opencontainers.image.created": created_from_epoch(plan["sourceDateEpoch"]),
        "org.opencontainers.image.source": SOURCE,
        "org.opencontainers.image.licenses": LICENSE,
    }


def create_oci_tarball(layout: Path, tarball: Path, epoch: int) -> None:
    entries = sorted(path.name for path in layout.iterdir())
    if entries != ["blobs", "index.json", "oci-layout"]:
        fail(f"The OCI layout has unexpected entries: {entries}")
    tar = [
        "tar",
        "--numeric-owner",
        "--owner=0",
        "--group=0",
        "--xattrs",
        "--acls",
        "--sort=name",
        "--pax-option=delete=atime,delete=ctime",
        # buildah's oci-archive transport stamps every entry with wall-clock
        # mtimes. The layout's bytes are already reproducible, so rebuild the
        # tarball with the same normalized metadata as the bootstrap archive.
        f"--mtime=@{epoch}",
        "-C",
        str(layout),
        "-c",
        *entries,
    ]
    environment = dict(os.environ, TZ="UTC", LC_ALL="C")
    with tarball.open("wb") as stream:
        run(*tar, stdout=stream, stderr=subprocess.PIPE, env=environment)
    if not tarball.is_file() or tarball.stat().st_size == 0:
        fail("The OCI image tarball was not created")


def build_image(root: Path, output: Path, plan: dict[str, Any]) -> Path:
    require_tools(("buildah",))
    tarball = output / f"devario-{plan['version']}.oci.tar"
    layout = output / ".oci-layout"
    image_ref = f"localhost/devario-build-{os.getpid()}:{plan['version']}"
    container = f"devario-container-base-{os.getpid()}"
    labels = image_labels(plan)
    try:
        run("buildah", "from", "--name", container, "scratch")
        run("buildah", "copy", "--timestamp", plan["sourceDateEpoch"], container, f"{root}/.", "/")
        config = [
            "buildah",
            "config",
            "--env",
            "LANG=C.UTF-8",
            "--entrypoint",
            '["/usr/bin/devario-container-entrypoint"]',
            "--cmd",
            '["/usr/bin/bash"]',
        ]
        for key, value in labels.items():
            config.extend(["--label", f"{key}={value}"])
        config.append(container)
        run(*config)
        identifier = output / ".image-id"
        run(
            "buildah",
            "commit",
            "--format",
            "oci",
            "--omit-history",
            "--source-date-epoch",
            plan["sourceDateEpoch"],
            "--rewrite-timestamp",
            "--compression-format",
            "zstd",
            "--compression-level",
            "19",
            "--iidfile",
            identifier,
            container,
            image_ref,
        )
        digest_file = output / ".image-digest"
        run(
            "buildah",
            "push",
            "--format",
            "oci",
            "--compression-format",
            "zstd",
            "--compression-level",
            "19",
            "--digestfile",
            digest_file,
            image_ref,
            f"oci:{layout}",
        )
        create_oci_tarball(layout, tarball, plan["sourceDateEpoch"])
        digest = digest_file.read_text().strip()
        image_id = identifier.read_text().strip()
        identifier.unlink(missing_ok=True)
        digest_file.unlink(missing_ok=True)
    finally:
        shutil.rmtree(layout, ignore_errors=True)
        run("buildah", "rm", container, check=False, capture_output=True, text=True)
        run("buildah", "rmi", image_ref, check=False, capture_output=True, text=True)
    if not tarball.is_file() or tarball.stat().st_size == 0:
        fail("The OCI image tarball was not created")
    write_checksum(tarball)
    write_json(
        output / IMAGE_LABELS,
        {
            "tarball": tarball.name,
            "tarballSha256": sha256_file(tarball),
            "imageId": image_id,
            "manifestDigest": digest,
            "labels": labels,
        },
    )
    return tarball


def signing_home_outside(path: Path, trees: tuple[Path | None, ...]) -> None:
    for tree in trees:
        if tree is None:
            continue
        if path == tree or tree in path.parents or path in tree.parents:
            fail("The signing home must be outside the source, work and output trees")


def release_artifacts(output: Path) -> list[Path]:
    inputs = output / BUILD_INPUTS
    if not inputs.is_file() or inputs.is_symlink():
        fail(f"No build inputs to resolve the release artifacts: {inputs}")
    version = json.loads(inputs.read_text()).get("version")
    if not isinstance(version, str) or not re.fullmatch(r"base-[0-9]{8}", version):
        fail(f"The build inputs have no usable container version: {inputs}")
    return [output / ARCHIVE, output / f"devario-{version}.oci.tar"]


def sign_release(
    output: Path, signing_home: Path | str | None, signing_key: str, keyring: Path
) -> list[Path]:
    if not signing_home or not signing_key:
        fail("Signing requires --signing-home and --signing-key")
    signing_home = Path(signing_home).expanduser().resolve()
    if not signing_home.is_dir() or signing_home.is_symlink():
        fail(f"The signing home is not a real directory: {signing_home}")
    if stat_mode(signing_home) != SIGNING_HOME_MODE:
        fail("The external signing home must be mode 0700")
    if signing_home.stat().st_uid != os.getuid():
        fail("The external signing home must be owned by the invoking user")
    archive, image = release_artifacts(output)
    for artifact, label in ((archive, "archive"), (image, "image")):
        if not artifact.is_file() or artifact.is_symlink():
            fail(f"No assembled container {label} to sign: {artifact}")
        signature = Path(str(artifact) + ".sig")
        if signature.exists() or signature.is_symlink():
            fail(f"Refusing to overwrite an existing signature: {signature}")
    verify_checksum(archive)
    verify_checksum(image)
    try:
        run(
            "bash",
            "-euc",
            'source "$1"; devario_validate_keyring_bundle "$2" devario-core production; '
            'devario_require_active_secret_signer "$3" "$4"; '
            'for artifact in "$5" "$6"; do '
            'GNUPGHOME="$3" gpg --batch --yes --detach-sign '
            '--local-user "$DEVARIO_SIGNING_FINGERPRINT" '
            '--output "$artifact.sig.new" "$artifact"; '
            'devario_gpgv_active_signature "$artifact.sig.new" "$artifact"; '
            'done; '
            'for artifact in "$5" "$6"; do '
            'mv -f -- "$artifact.sig.new" "$artifact.sig"; '
            'chmod 0444 "$artifact" "$artifact.sig"; '
            'done',
            "container-producer",
            REPOSITORY_LIBRARY,
            keyring,
            signing_home,
            signing_key,
            archive,
            image,
        )
    except subprocess.CalledProcessError:
        # A failed signature must not leave a partial release behind, not even
        # as temporary files.
        for artifact in (archive, image):
            Path(str(artifact) + ".sig.new").unlink(missing_ok=True)
        raise
    return [Path(str(artifact) + ".sig") for artifact in (archive, image)]


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def chown_tree(path: Path, uid: int, gid: int) -> None:
    os.chown(path, uid, gid)
    for directory, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            os.chown(Path(directory) / name, uid, gid, follow_symlinks=False)


def provision(args: argparse.Namespace) -> None:
    if os.geteuid() != 0:
        fail("Container provisioning requires root")
    plan = json.loads((args.output / BUILD_INPUTS).read_text())
    uid, gid = plan["uid"], plan["gid"]
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        fail("The container build requires a non-root owner")
    if str(uid) != os.environ.get("SUDO_UID"):
        fail("Container owner must match the invoking sudo user")
    root = args.work / "root"
    root.mkdir()
    for relative in ("var/lib/shelly", "var/cache/shelly/pkg", "var/log", "etc/shelly.d/hooks"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    builder = load_builder(args.work)
    shelly = args.work / "cli/usr/bin/shelly"
    shelly_key = args.work / "cli/usr/bin/shelly-key"
    keyring = build_keyring(shelly_key, args, args.work)
    config = args.work / "bootstrap.conf"
    builder.isolated_config(CONTAINER_CONF, root, keyring, config)
    requested = [f"{entry['name']}={entry['version']}" for entry in plan["packages"]]
    requested = list(dict.fromkeys([*requested, *plan["requested"]]))
    with builder.mounted_root(root):
        run(shelly, "--config", config, "sync", "standard", "--no-confirm")
        compare_repository_bytes(root, plan, args.work)
        run(shelly, "--config", config, "install", "standard", "--no-confirm", *requested)
        installed = builder.inventory(shelly, config, [entry["name"] for entry in plan["packages"]])
        local = local_inventory(root)
        assert_inventory(plan, installed, local)
        overlay_payload(root)
        run_finalizers(root)
        inject_version(root, plan["version"])
    shutil.rmtree(keyring)
    normalize_install_dates(root, plan["sourceDateEpoch"])
    prune_root(root)
    assert_no_key_material(root)
    write_json(args.output / CONTAINER_INVENTORY, local, compact=True)
    isa_gate(root, args.output)
    write(args.output / ROOT_DIGEST, root_digest(root) + "\n")
    archive = create_archive(root, args.output, plan)
    archive_listing(archive)
    write_checksum(archive)
    build_image(root, args.output, plan)
    chown_tree(args.output, uid, gid)
    print(f"Container archive and image assembled in {args.output}", flush=True)


def prepares(args: argparse.Namespace, entries: list[dict[str, str]], epoch: int) -> None:
    plan = preflight(args, entries, epoch)
    if args.prepare_only:
        print(
            f"Resolved {len(plan['packages'])} container packages from verified repositories",
            flush=True,
        )
        for name in (FILESYSTEM, SHELLY_CLI, "glibc", "bash"):
            entry = package(plan, name)
            print(f"  {name}: {entry['version']}", flush=True)
        return
    fetch_cli(args, plan)
    config_home = args.work / "config"
    write(config_home / "shelly/config.json", '{"NativePackageBackend":"rlpm"}\n')
    sudo_options = ["-n"] if os.environ.get("DEVARIO_SUDO_NONINTERACTIVE") == "1" else []
    command = [
        "sudo",
        *sudo_options,
        "--",
        "env",
        "TZ=UTC",
        f"XDG_CONFIG_HOME={config_home}",
        f"SOURCE_DATE_EPOCH={epoch}",
        "unshare",
        "--mount",
        "--propagation",
        "private",
        sys.executable,
        str(Path(__file__).resolve()),
        "--privileged",
        "--work",
        str(args.work),
        "--output",
        str(args.output),
        "--keyring",
        str(args.keyring),
        "--source-date-epoch",
        str(epoch),
    ]
    run(*command)
    if args.sign:
        sign_release(args.output, args.signing_home, args.signing_key, args.keyring)


def prepare(args: argparse.Namespace, epoch: int) -> None:
    if os.geteuid() == 0:
        fail("Run as a regular user; the helper elevates only the target-root transaction")
    tools = ["bash", "curl", "gpg", "gpgv", "zstd"]
    if not args.prepare_only:
        tools += ["bsdtar", "readelf", "tar", "chroot", "sudo", "unshare", "buildah"]
    require_tools(tools)
    if args.work.exists():
        fail(f"Container work must be fresh: {args.work}")
    if args.output.exists() and not args.output.is_dir():
        fail(f"Container output is not a directory: {args.output}")
    if args.output.exists() and any(args.output.iterdir()):
        fail(f"Container output must be fresh and empty: {args.output}")
    if (
        args.work == args.output
        or args.work in args.output.parents
        or args.output in args.work.parents
    ):
        fail("Container work and output must be separate trees")
    if args.sign:
        if not args.signing_home or not args.signing_key:
            fail("Signing requires --signing-home and --signing-key")
        signing_home_outside(args.signing_home, (PROJECT, args.work, args.output))
    args.work.mkdir(parents=True)
    args.output.mkdir(parents=True, exist_ok=True)
    signer = validate_keyring(args.keyring)
    entries = repositories(signer)
    prepares(args, entries, epoch)


def sign_only(args: argparse.Namespace) -> None:
    require_tools(("bash", "gpg", "gpgv"))
    if not args.signing_home or not args.signing_key:
        fail("Signing requires --signing-home and --signing-key")
    if not args.output.is_dir():
        fail(f"The container output directory does not exist: {args.output}")
    signing_home_outside(args.signing_home, (PROJECT, args.output))
    for signature in sign_release(args.output, args.signing_home, args.signing_key, args.keyring):
        artifact = signature.with_name(signature.name.removesuffix(".sig"))
        print(f"Signed {artifact} -> {signature}", flush=True)


def execute(args: argparse.Namespace) -> int:
    args.output = canonical(args.output, "output")
    args.keyring = canonical(args.keyring, "keyring")
    if args.signing_home is not None:
        args.signing_home = canonical(args.signing_home, "signing home")
    elif args.sign and os.environ.get("DEVARIO_GNUPGHOME"):
        args.signing_home = canonical(os.environ["DEVARIO_GNUPGHOME"], "signing home")
    if args.sign and not args.signing_key:
        args.signing_key = os.environ.get("DEVARIO_SIGNING_KEY", "")
    epoch = epoch_from(args.source_date_epoch)
    if args.privileged:
        if args.work is None:
            fail("Privileged provisioning requires --work")
        args.work = canonical(args.work, "work")
        provision(args)
        return 0
    if args.prepare_only and args.sign:
        fail("--prepare-only cannot also sign")
    if args.work is None:
        if not args.sign:
            fail(
                "Assembly requires --work (or use --sign without --work to sign an existing output)"
            )
        sign_only(args)
        return 0
    args.work = canonical(args.work, "work")
    prepare(args, epoch)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--work",
        type=Path,
        help="Fresh build tree (required for assembly; omit for sign-only)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="One output directory for the archive, image and attestations",
    )
    parser.add_argument(
        "--keyring",
        type=Path,
        default=PROJECT / "packages/devario-keyring",
    )
    parser.add_argument("--source-date-epoch", type=int)
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Verify repositories and write the pinned plan without a transaction",
    )
    parser.add_argument(
        "--sign",
        action="store_true",
        help="Sign after assembly, or sign an existing output when --work is omitted",
    )
    parser.add_argument("--signing-home", type=Path)
    parser.add_argument("--signing-key", default="")
    parser.add_argument("--privileged", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        return execute(args)
    except (KeyError, ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"Container base build failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
