# Devario Container Images

Status: packaging is settled and published. `devario-container-base` `1-3` is live in
`devario-core`, verified against the repository signing key and gated by
`scripts/verify-container-base-package.sh` (from `scripts/validate.sh` and
`scripts/stage-installer-packages.sh`). Work items 1–3 and 6–9 below are done or reduced
to constraints. What remains: item 4, the producer for the bootstrap archive and OCI
image, and item 5, the registry/signing decision. No container pipeline is implemented in
this repository yet; the constraints below come from a non-authoritative reference build.

This document describes how Devario can publish OCI container images
(`ghcr.io/seafoam-labs/devario:base`) in the way Arch Linux publishes `archlinux:base`,
and how the same build produces the signed root filesystem archive that the controlled
nspawn builders already know how to consume.

Out of scope: running containers *on* an installed Devario system. The runtime packages
are published (`podman`, `docker`, `buildah`, …); what is missing there is policy — none
is in `iso/packages.x86_64`, rootless subuid/subgid ranges are empty, and UFW's default
forward policy conflicts with published container ports. That belongs in a separate plan.

## Principles

- Images are assembled by a Shelly package transaction against signed repositories, not
  by unpacking archives by hand: resolution, scriptlets, hooks, file ownership and the
  local package database all stay inside the supported transaction path.
- The image must contain a valid Shelly local package database for everything it ships;
  Shelly resolves hook `Depends` entries and every later transaction against it.
- A distributed image never contains a private signing key. `shelly keyring init`
  generates a GnuPG master key, so the keyring is created at first use inside the
  container (see *Configuration and state the base image has to own*).
- Container images are convenience artifacts on their own lane: not promotion candidates,
  and they must not consume or produce the release input-lock inputs under `release/`.
- The published image must update itself: `shelly sync` and `shelly install` work out of
  the box inside the running container.

## How other distributions build their images

Researched on 2026-12-02 from primary sources. Every major distribution converges on the
same shape this document proposes: a package-manager transaction into a directory, a
deterministic rootfs tarball, and a `FROM scratch` image (or a direct tarball import) on
top. Arch ([archlinux-docker][]) is the closest model; Debian ([debuerreotype][]) is the
reference for snapshot pinning and reproducibility.

What Devario takes from them:

- Arch's tag scheme (`base-<date>.<job>`, with `base` and `latest` tracking the newest
  build), cosign keyless signing from the CI OIDC identity, OCI labels, and the
  `ldconfig` + `os-release` injection in the image stage.
- Arch needs `fakechroot`/`fakeroot`/`--noscriptlet` and hook masking because pacman has
  no clean alternate-root mode. Shelly's `RootDir` plus `HookDirMode = Replace` provides
  the same isolation natively, so this design needs none of those wrappers.
- Arch's `repro` variant strips the keyring and expects `pacman-key --init` on first
  run — the same reasoning as the never-bake-`GPGDir` principle above.
- Debian and Arch's `repro` pin a point-in-time repository snapshot. Devario has no
  archive mirror yet, so the recorded database `etag` plus the pinned inventory is the
  substitute.
- Arch locks the root password after sysusers (CVE-2019-5021); `devario-filesystem`
  already ships a locked root account (`root:!*`), so the image inherits that.
- The Docker Hub library requires externally hosted, checksum-verified rootfs tarballs
  ([docker-library][]). This matters only if Devario ever applies for official-image
  status; the ghcr.io/quay.io lanes do not need it.

## Building blocks that already exist

| Asset | Location | Role for images |
| --- | --- | --- |
| Isolated target-root transaction | `isolated_config()`, `mounted_root()`, `inventory()` in `builder.py` inside the pinned tarball under `tools/devario-iso-builder/` (see `source.lock.json`) | Renders `RootDir`, `DBPath`, `CacheDir`, `GPGDir`, `HookDirMode = Replace`, `HookDir`; mounts `proc/sys/dev/pts/shm/run/tmp`; asserts that every requested package was installed |
| Same primitive, second caller | `scripts/build-packages-core.py` (`config_text()`, `provision()`) | Proves the primitive also builds a headless, non-bootable Devario root |
| Shelly bootstrap extraction | `scripts/build-iso.sh` (`bsdtar -xf … usr/bin/shelly usr/bin/shelly-key`) | Builder needs only the Shelly CLI, not a host package-manager integration |
| Keyring bootstrap recipe | `scripts/build-iso.sh` (`shelly-key --init`, `--populate-from … --populate devario`) | Per-build keyring outside the target root |
| Runtime configuration template | `iso/shelly.runtime.conf` | Becomes `/etc/shelly.conf` in the image with `@DEVARIO_CORE_*@` substituted |
| Signed rootfs archive contract (consumer only) | `scripts/build-packages-nspawn.sh`; `scripts/build-iso-controlled-nspawn.sh` delegates to it | Expects `devario-bootstrap-x86_64.tar.zst` signed at `<url>.sig`, verifies with `gpgv` against `packages/devario-keyring/devario.gpg`, and extracts with `bsdtar --numeric-owner --strip-components=1`, so the tarball must have exactly one top-level directory. The root must identify as `ID=devario` (`devario-filesystem` supplies it). The consumer then overwrites `/etc/shelly.conf` with `packages/devario-base/shelly.conf`, reinstalls the keyring files, recreates the Shelly state directories, extracts the current `shelly-cli` over the root, and installs `base-devel git sudo python` itself. No producer exists in this repository |
| Package repository API | [OpenAPI schema][repo-openapi] | Read-only index over the same published repositories (next section) |
| Published-root ISA gate | `scripts/verify-root-isa.py`, `tests/test-root-isa.py` | Scans every ELF file in a directory or archive, gates on the `x86 ISA needed` GNU property, and states how much of the root the notes cannot prove |
| Assembled-image ISA gate | `scripts/verify-image-isa.sh`, `tests/test-image-isa.py` | Called by `scripts/build-iso.sh`; gates the assembled root at v3, writes `IMAGE-ISA.json`, deletes the ISO if the root exceeds the baseline |
| Container-base publication gate | `scripts/verify-container-base-package.sh`, `tests/test-container-base-package.py` | Gates the `devario-container-base` archive: payload, metadata, dependency order, container overrides, byte-equality with `packages/` |

The rootfs archive stage below closes the producer gap, so one build feeds both the
container registry and the controlled builders. `DEVARIO_BOOTSTRAP_URL` must be an
immutable HTTPS URL, never a `/latest` path.

## The repository API

The API at `https://repo.seafoam-labs.org/api/v1` (schema at [repo-openapi][]) is an index
over the published repositories, not a second trust root: an image build resolves against
the signed `.db` files. Use it for pre-flight resolution and human verification of an
inventory. Routes are anonymous, cached ~15 s, rate-limited to 60 requests/min per
address, and return RFC 9457 problem details on error.

- `GET /repositories` — the fourteen published repositories with `id`, `serverUrl`,
  `syncPrefix`, `gpgKeyFingerprint`, `packageCount`, `lastIndexed`. All publish `x86_64`
  only, under one signing key (`BB62CD2725FD8E25558F900A84F94F672976872C`).
- `GET /packages?q=&repository=&arch=&name=&group=&signed=` — flat JSON array, no
  pagination; rows carry `repo`, `name`, `version`, `fileName`, `downloadUrl`,
  `sha256Sum`, sizes and `hasPgpSignature`.
- `GET /repositories/{repository}/packages/{arch}/{name}` — one package's detail, adding
  `depends`, `conflicts`, `replaces`, `files`, `requiredBy`. The `files` list is the
  cheapest way to see what a package installs without reading its recipe. For an `any`
  package the `{arch}` segment selects nothing: `any` and `x86_64` return the same record.

Three naming traps, verified against the live API:

1. **Repository routes are keyed on the repository `id`, not its display name.** The
   default repository has `id: "default"` but `name: "seafoam-labs"`, and the bare
   `/packages/{arch}/{name}` route searches only `default`. `repositories/defaults.json`
   does not enable that repository at all — only the eight `devario-*` repositories also
   present in `iso/shelly.runtime.conf`.
2. **Some packages are published in more than one repository at different versions**
   (`shelly`/`shelly-cli` in `devario-core` and `default`; `shelly-git` in both).
   Repository order and exact pinning decide which one a transaction gets.
3. **Not every package is in `devario-core`.** Container tooling (`podman`, `docker`,
   `buildah`, `skopeo`, …), `python` and `nodejs` are in `devario-development`; `htop`,
   `time` and `unzip` in `devario-utilities`. A build enabling only `devario-core` and
   `devario-libs` cannot resolve the ISO profile, let alone a container tooling variant.

Shelly also has `shelly build --isolated` and its `shellystrap` helper
(`docs/isolated-builds.md` in [Shelly-ALPM][shelly-alpm]), but they are not usable for
Devario guests yet: under the `pacman` path profile, guest hook discovery reads only the
libalpm hook directories, so Devario's RLPM hooks under `<root>/usr/share/rlpm/hooks`
never run (`isolated-bootstrap-hook-discovery-investigation.md` in that tree documents
the cause and an unmerged fix). The assembler's `isolated_config()` already sets
`HookDirMode = Replace` plus both RLPM hook directories; the image pipeline reuses it
rather than shellystrap.

## Pipeline

1. **Rootfs stage.** Resolve and install an explicit, pinned package list into a fresh
   directory via the assembler primitive (`isolated_config()` + `mounted_root()`).
   Verify the repository database signature with `gpgv --keyring
   packages/devario-keyring/devario.gpg` before any transaction, then assert the installed
   inventory twice: `inventory()` from the assembler, and `shelly -Q` against the target
   root's `DBPath`. Gate the root with `scripts/verify-root-isa.py --max-level 3 --json
   <inventory-directory>/isa.json` and keep the report beside the image digest.
2. **Archive stage.** `tar --numeric-owner --xattrs --acls --sort=name
   --mtime=@$SOURCE_DATE_EPOCH --clamp-mtime` piped to `zstd --long -19`, plus `sha256sum`
   and a detached GPG signature. This is the artifact the nspawn bootstrap contract
   consumes.
3. **Image stage.** `FROM scratch`, `COPY` the unpacked rootfs, then
   `RUN ldconfig && update-ca-trust`, `os-release` version injection, `ENV LANG=C.UTF-8`,
   `ENTRYPOINT ["/usr/bin/devario-container-entrypoint"]`, `CMD ["/usr/bin/bash"]`,
   and the standard `org.opencontainers.image.*` labels (title, version, revision,
   created, source, licenses).
4. **Signing and attestation.** Keyless cosign from the CI OIDC identity for the image,
   detached GPG for the archive, and an inventory JSON beside the image digest following
   the shape produced by `scripts/verify-image-boundary.sh --write-inventory`.
5. **Publication.** One registry to start (GitHub Container Registry), tags encoding date
   and job id (`base-20261202.0.14`), with `base` and `latest` tracking the newest build.
   Docker Hub and quay.io can be added later without changing the build.

## Package set and variants

Start with a single image, the `base` tag on `ghcr.io/seafoam-labs/devario`. A second
variant is deliberately deferred until the first is published and stable.

`devario-base` is not a usable container base: it depends on the `shelly` meta package,
which pulls the desktop stack (`shelly -> gtk4 -> … -> mesa -> llvm-libs`, 194 MiB, plus
`flatpak`), and it `provides`/`conflicts`/`replaces` `base` — which the container recipe
must not do, because two packages claiming `base` makes every later dependency statement
ambiguous.

The approved set is the `depends` list of the published `devario-container-base` `1-3`
(`devario-core/x86_64`, built 2026-12-04T19:31:49Z,
`sha256:0cd771944205544414f85c2bdcbd59066a527de4ed5cfa6bebd4bc4d41edfb19`): 38 entries,
resolving to **114 packages / 184 MiB download / 633 MiB installed**. Measured on
2026-12-04 against the signed `.db` files of the eight enabled repositories with a
resolver ported from `Shelly.Rlpm/src/structs/Resolver.zig`; every archive in the set was
downloaded and matched its database `%SHA256SUM%` (114/114). The build's own recorded
inventory remains the authority — only a live transaction can surface the silently
skipped packages of *Constraints verified by a reference build* item 7.

| Set | Packages | Download | Installed |
| --- | --- | --- | --- |
| `devario-base` (the ISO base profile) | 304 | 557 MiB | 1957 MiB |
| `shelly` meta alone (GUI stack) | 261 | 513 MiB | 1755 MiB |
| Shelly floor: `shelly-cli` + `devario-filesystem` + `devario-keyring` | 88 | 156 MiB | 532 MiB |
| **approved container base set** (`devario-container-base` 1-3) | 114 | 184 MiB | 633 MiB |
| approved set + `devario-devel` | 152 | 440 MiB | 1472 MiB |
| approved set + `podman buildah skopeo` | 148 | 352 MiB | 1117 MiB |

The set is a shell plus `shelly-cli`, `devario-filesystem` (provides the `filesystem`
hierarchy), `devario-keyring`, CA certificates, `curl`, `gnupg`, `libarchive`, `sqlite`,
`openssl`, `shadow`/`pam`, the usual file and text tools, and eight CI conveniences
(`jq`, `ripgrep`, `less`, `rsync`, `unzip`, `zip`, `time`, `strace`). Selecting
`shelly-cli` instead of `shelly` keeps `git`, `gnupg`, `curl`, `sqlite`, `sudo` and
`openssl` and drops `gtk4`, `mesa`, `llvm-libs` and `flatpak`.

**The set cannot be shrunk much further: its size is Shelly's dependency graph, not the
list.** The floor alone costs 532 of the 633 MiB installed; the eight conveniences add
15 MiB. The installed-size leaders are transitive:

| Installed | Chain |
| --- | --- |
| 74 MiB `perl`, 7 MiB `db5.3` | `shelly-cli -> git -> perl -> db5.3` |
| 45 MiB `icu`, 3 MiB `libxml2` | recipe `libarchive -> libxml2>=2.7.3 -> icu` |
| 44 MiB `leancrypto`, 9 MiB `gnutls` | `shelly-cli -> gnupg -> gnutls -> leancrypto` |
| 39 MiB `glib2`, 1 MiB `pinentry` | `shelly-cli -> gnupg -> pinentry -> libsecret -> glib2` |
| 12 MiB `tpm2-tss` | `shelly-cli -> gnupg -> tpm2-tss` |

`libarchive` is the one entry a future variant could reconsider (dropping it removes
`libxml2` and `icu`, 51 MiB), but it stays: the same recipe feeds the nspawn bootstrap
root, which runs package builds that need `bsdtar`, and Shelly's CLI links a private
`libarchive-shelly.so.13` that satisfies nothing else.

If a second variant returns, prefer a hand-written list over the `devario-devel` meta:
the meta is 172 MiB installed heavier for `systemd`, `dbus`, `gdb`, `kbd`, `kmod`,
`cpio`, `gettext` and `texinfo`, which a container has no use for. Two properties of the
published set shape any hand-written list: there is no `base` or `base-devel` (the
development meta is `devario-devel`), and dozens of dependency bundles publish
`%ISIZE% = 0` because they ship only metadata — `gcc-libs` gets its runtime libraries
through its own dependencies (`libgcc` provides `libgcc_s.so=1-64`). Shelly resolves
that indirection correctly; a build that fetches archives itself must not assume a
package name implies files.

### The recipe

The set is expressed once as `devario-container-base`, so the image, the nspawn
bootstrap root, and any later container tooling share one dependency list. Home:
`devario-core/devario-container-base/` in the upstream recipe tree
([devario-custom-packagbuilds][]), with a byte-identical copy under this repository's
`packages/devario-container-base/` — the copy `scripts/build-packages-core.py` actually
builds, kept in step by hand. (`devario-installer/` is not a published repository, so
the recipe must not go there even though `devario-keyring` lives in that directory.)
The recipe is data-only: no compiled code, no `provide`/`replace` of `base`; its content
is the 38-name `depends` list plus the container `/etc/shelly.conf`, the Shelly state
directories, and the first-run entrypoint (next section). It is listed in `RECIPES`
(`scripts/build-packages-core.py:16`) **and** in the data-only skip tuple (line 43), so
its runtime dependencies are not pulled into the compiler root.

Three of the 38 names resolve outside `devario-core` — `zip` in `devario-development`,
`time` and `unzip` in `devario-utilities` — so a build enabling only `devario-core` and
`devario-libs` cannot install it. `pinentry` and `pam` arrive transitively through
`gnupg` and `shadow` and are not repeated.

The `depends` entries stay bare names or minimums: the repositories roll continuously,
and exact cross-package pins inside the recipe would break the meta on every dependency
bump. Exact pins belong to the image build's requested set and recorded inventory
(*Repository snapshots and pinning*), in the form `name=epoch:version-pkgrel`, or
repository-qualified (`devario-core/shelly-cli=3.4.2-1`) when a name is published in more
than one repository (trap 2 of *The repository API*). Two ordering rules apply to the
requested set:

- Request `devario-container-base` (or its `depends` order), never an alphabetized list.
  `glibc` and `fakeroot` depend on the bare name `filesystem`, and the resolver's
  `choose()` prefers a literal package over a virtual provider unless a selected package
  already satisfies the dependency. `devario-filesystem` provides `filesystem` and
  conflicts with it, so it wins only by being requested first.
- Never resolve a bare name where a `-git` package provides it: `shelly-git` provides
  `shelly`, `shelly-cli-git` provides `shelly-cli`. The approved set is safe because
  `choose()` takes the literal `devario-core/shelly-cli` before consulting providers and
  `shelly-cli` conflicts with `shelly-cli-git`; re-assert both from every build's
  recorded inventory.

### Configuration and state the base image has to own

Most of what makes `shelly` work inside a root is not supplied by `shelly-cli`:

| Provider | What it installs |
| --- | --- |
| `shelly-cli` | binaries, `/etc/shellybuild.conf`, `libarchive-shelly.so.13`, completions, man page, polkit policy — no `/etc/shelly.conf`, no keyring directory |
| `devario-keyring` | `/usr/share/shelly/keyrings/devario-core{.gpg,-trusted,-revoked}` and the active-signer file that `shelly keyring populate devario-core` reads |
| `devario-base` | `/etc/shelly.conf`, the directories `/etc/shelly.d/gnupg`, `/etc/shelly.d/hooks`, `/usr/share/rlpm/hooks`, `/var/cache/shelly/pkg`, `/var/lib/shelly`, and `sockets.target.wants` symlinks for the `@etc-shelly.d-gnupg` gpg-agent/dirmngr/keyboxd sockets |

Since the container base excludes `devario-base`, the `devario-container-base` recipe
owns that configuration instead of the image stage hand-writing files:

- **`/etc/shelly.conf`** is the `devario-base` copy with exactly two overrides:
  `DisableSandboxNetwork` added (RLPM's hook worker unshares a network namespace unless
  this is set, which a container without `CAP_SYS_ADMIN` cannot do — see *Constraints
  verified by a reference build* item 5; the worker still `chroot`s, so the runtime must
  keep `CAP_SYS_CHROOT`, granted by default in Docker/Podman), and `DownloadUser`
  removed (the packaged copy names `shelly-downloader`, which nothing in this set
  creates; RLPM only enters its download sandbox when `DownloadUser` names a user —
  `DownloadSandbox.applicable` in `Shelly.Rlpm/src/structs/DownloadSandbox.zig` — so an
  ephemeral root downloads as root). The recipe does not duplicate `devario-base`'s
  `alpm` sysusers entry: it belongs to Arch's packaging, where `DownloadUser = alpm`
  names it; `1-3` is the first version without it.
- **State directories and gpg-agent socket links** are inert inside an OCI container
  (no systemd) but required by the nspawn bootstrap root, which `systemd-nspawn` boots.
- **`/usr/bin/devario-container-entrypoint`** creates the keyring once, because a
  container does not boot systemd: if `/var/lib/devario/shelly-keyring.ready` is absent,
  run `shelly keyring init -n`, `shelly keyring populate -n devario-core`, create the
  marker, then `exec "$@"` (falling back to `/usr/bin/bash` with no arguments). A runtime
  with a read-only root cannot run the init, so its documentation must name the same
  commands and marker as the required first-run step. Without one of the two paths,
  `shelly sync`/`install` do not work out of the box.

The upstream `tests/test-container-base-recipe.py` keeps the recipe honest: config
sections compared against `devario-base`, staged `package()` output guarding the state
directories and socket links, the `alpm` entry asserted absent, data-only metadata, no
`shelly`/`devario-base` in `depends`, and `.SRCINFO` checked against
`shelly build --makesrcinfo`. Note the packaged config and `iso/shelly.runtime.conf` are
near-copies that have already drifted (`ParallelDownloads`, `DownloadUser`,
`RestartPolicy`); `scripts/build-packages-core.py` holds two more partial copies.

### Where recipe provenance is checkable

The full upstream recipe tree is [devario-custom-packagbuilds][], laid out as
`<repository>/<pkgbase>/`. This repository's `packages/` is the subset that
`scripts/build-packages-core.py` builds. Directories are keyed on `pkgbase`, not package
name: the `shelly` pkgbase publishes `shelly`, `shelly-cli`, `shelly-flatpak-backend`
and more, so looking for `shelly-cli/` finds nothing. When deciding what belongs in an
image, read the recipe or the API `files` list — dependency metadata alone hides what a
package actually installs.

Two caveats:

1. **A recipe directory is not a publication target.** `devario-keyring` lives under
   `devario-installer/` but is published in `devario-core`; `devario-installer` is not a
   published repository at all.
2. **The devario-profile Shelly recipe lives in Shelly-ALPM, not in the packages tree.**
   `Shelly-ALPM/packaging/devario/` (PKGBUILD + `libarchive-shelly-cmake.patch`,
   `.SRCINFO` regenerated beside them) is the single source of the `devario-core`
   `shelly` family at 3.4.2-1: `_shelly_path_profile=devario`, `_shelly_libalpm=false`,
   vendored libarchive. The recipes in the packages tree (`default/shelly` 3.3.0,
   `devario-bleeding-edge/shelly` 3.4.2) build the `pacman` path profile and are **not
   interchangeable**: the guard in `scripts/build-iso.sh` rejects any `shelly-key
   --help` that does not report `/usr/share/shelly/keyrings`, which is exactly the
   pacman-profile failure mode. Image builds must consume the published `devario-core`
   artifact or rebuild from `Shelly-ALPM/packaging/devario/`, never the pacman-profile
   recipes.

## Trust model

- Repository databases are detached-signed (`<repo>.db.sig`), gzip-compressed tarballs
  named after their repository (`devario-core/x86_64/devario-core.db` on
  `mirrors.seafoam-labs.org`), one `<package>-<version>/desc` per package, each carrying
  `%SHA256SUM%` and `%PGPSIG%`. `SigLevel = Required DatabaseOptional` inside a container
  was verified against the live repositories.
- `packages/devario-keyring/` is the verification root at build time; its key verifies as
  `Remora Repository Signing <remora@localhost>`.
- Never bake `GPGDir` (`/etc/shelly.d/gnupg`) into an image: `shelly keyring init`
  creates a master key and revocation certificate that would be redistributed to every
  container. Ship `devario-keyring` and run `shelly keyring init -n && shelly keyring
  populate -n devario-core` from the entrypoint at first start. The `-n` matters: an
  unanswered key-import prompt makes `shelly sync` fail with `SyncDbFailed`.
- Select the RLPM backend explicitly when the installed Shelly build does not default to
  it: write `{"NativePackageBackend":"rlpm"}` to `$XDG_CONFIG_HOME/shelly/config.json`,
  as `scripts/build-packages-core.py` does, and check that `shelly-key --help` reports
  `/usr/share/shelly/keyrings` so an unpatched build is rejected rather than silently
  used.

## Repository snapshots and pinning

The repositories roll continuously and are republished in place — `devario-core.db`
served four generations in one day (2026-12-02), with package counts and even the
database encoding changing between fetches; `GET /api/v1/repositories` tracks the same
rotation in `lastIndexed`. An image build must treat a repository snapshot as a recorded
input:

- Pin `name=epoch:version-pkgrel` for every package in the requested set (the recipe's
  `depends` stays unpinned) and store the resolved inventory (name, version, filename,
  SHA256) next to the image digest.
- Record the database `etag`/`last-modified` in the OCI `version`/`revision` labels and
  in the inventory document.
- Fail the build when a requested name does not resolve: a Shelly transaction logs
  unresolved dependencies and continues (documented at `scripts/build-iso.sh`).

A verified snapshot, for shape: all 127 names in `iso/packages.x86_64` resolve across the
eight enabled repositories, every `.db` verifies with `gpgv` against
`packages/devario-keyring/devario.gpg`, and `base`, `base-devel` and `cronie` are not
published by any of the fourteen repositories.

## Constraints verified by a reference build

A non-authoritative experiment on 2026-12-02 assembled 99 packages into a root, imported
it with `podman import`, and ran it: `ID=devario`, `shelly 3.4.2`, and inside the
container `shelly keyring init`, `keyring populate devario-core`, `sync` and `install`
all succeeded against the live signed repositories. Everything below was observed there.

1. **Downloads belong to Shelly.** Package names containing `+` (e.g. `glibc-2.44+r50+…`)
   fetch correctly through Shelly; a hand-written `curl` step gets 404 until `+` is
   percent-encoded as `%2B`. Any separate fetcher must encode.
2. **Bare names can resolve to a `-git` provider**, and the published `shelly-cli-git`
   is not built with the Devario path profile — the `scripts/build-iso.sh` guard rejects
   it.
3. **Extraction without transactions produces a broken image.** The CA bundle behind
   `/etc/ssl/certs/ca-certificates.crt` is generated content; without it every TLS
   operation fails with `SslError`. `ldconfig` and `update-ca-trust` fix it, which is why
   the image stage keeps both steps even when hooks already ran.
4. **An extracted root has no usable package database.** `runHook` resolves each hook's
   `Depends =` entries against the local database and `AssumeInstalled` does not satisfy
   them (`Shelly.Rlpm/src/structs/TransactionActions.zig`); the next install failed with
   `HookDependencyMissing` on glibc's locale-gen hook. This is the mechanism behind the
   database assertion in the rootfs stage.
5. **Hook workers unshare a network namespace by default**
   (`Shelly.Rlpm/src/actions/worker.zig`); without the privilege the transaction aborts
   (`Worker setup: network (errno 1)`, `Exit status 125`). `DisableSandboxNetwork` in the
   package-manager config makes the worker skip the unshare — hence the container
   config override. Building on the host with `RootDir`, as the ISO path does, needs no
   such change.
6. **Hooks must be read from the target root.** With `HookDirMode = Replace` but the two
   target-relative `HookDir` entries omitted, the build host's own hooks are inherited
   and the transaction fails with `FileNotFound` / `CommitFailed`.
7. **An alternate-root transaction can silently skip packages.** Requesting 103 packages
   installed 97 and reported success; the six missing were all installed in the builder
   image itself (environment-specific; a full Devario host installs them). Already
   documented at `scripts/build-iso.sh`; this makes the post-transaction inventory
   assertion mandatory.
8. **Repository binaries carry an x86-64-v3 baseline; this repository is not what sets
   it.** `scripts/build-packages-core.py:180` passes `-march=x86-64-v3`, and so do the
   workers building the published archives: measured 2026-12-04 with
   `scripts/verify-root-isa.py` over the assembled published container-base closure
   (114 packages, 1092 ELF files), the highest declared `x86 ISA needed` anywhere is
   x86-64-v3. Some libraries (`glibc`, `openssl`, `leancrypto`, …) also contain AVX-512
   instructions visible only in `x86 ISA used` — runtime-dispatched paths a v3 CPU never
   executes; the gate lists them without failing. Consequences: images advertise
   x86-64-v3; a v2/v1 image cannot be produced here at all (the floor belongs to the
   repositories, so a second baseline needs an upstream build profile, not a variant
   tag); and absence of the needed property is not proof of compatibility — Zig, Rust
   and Go objects generally do not emit it, leaving ~32% of scanned files (including
   `shelly-cli` and `ripgrep`) unproven rather than clean, which is why the gate reports
   coverage alongside its verdict and scans the whole root instead of trusting a
   build-time flag (externally built packages default to `-march=x86-64`,
   `scripts/build-packages-nspawn.sh`).

## Reproducibility

Fix `TZ=UTC`, export `SOURCE_DATE_EPOCH`, use the deterministic tar options above, and
build with `podman build --source-date-epoch --rewrite-timestamp`. Compare rebuilt
archives with `diffoscope` and images with `diffoci`. Reproducibility requires a pinned
package list; the revision label carries the pinned list digest, not the image ID (two
builds of the same list with different `SOURCE_DATE_EPOCH` produced different image IDs
in the reference experiment, as expected).

## CI placement

The only workflow today is `.github/workflows/validate.yml`, which builds nothing that is
published. A container build should be a separate, scheduled workflow (for example
`container-images.yml`) that uploads the rootfs archive and its checksum and pushes
signed images to a registry. It must not read or write the release inputs under
`release/`, and its runner needs privileges for mounts and device nodes in the target
root — a VM-style runner, not a plain container runner.

## Work required before the first image

Done (details in the sections above):

1. Inventory assertion — reduced to a constraint: reuse the assembler's `inventory()`
   (`tools/devario-iso-builder/builder.py`), which already fails when any requested
   package was not installed; both existing consumers call it. A hand-rolled
   `shelly install` into a target root would not have that guard.
2. Container package set — `devario-container-base` `1-3`, published in `devario-core`,
   byte-identical recipe copies in both trees, owning the container `/etc/shelly.conf`
   (two overrides), state directories and entrypoint; guarded by the upstream recipe
   test. Exact pins stay in the image inventory, not in `depends`.
3. Shelly recipe provenance — the devario-profile recipe stays in
   `Shelly-ALPM/packaging/devario/` as its single source (`.SRCINFO` regenerated at
   3.4.2-1); the packages tree's pacman-profile recipes are not interchangeable.
6. ISA baseline — images advertise x86-64-v3, the measured repository floor;
   `scripts/verify-root-isa.py` gates every assembled root with coverage stated. No
   v2/v1 lane exists or is planned.
7. Approved set — the 38-name `depends` list (original 30 plus the eight CI
   conveniences), 114 packages / 184 MiB / 633 MiB, published as `1-3`. A second variant
   stays deferred with the measured comparison in *Package set and variants*.
8. Resolution trust root — the signed `.db` files drive resolution; the API is
   pre-flight only. Builds record the resolved inventory and database
   `etag`/`last-modified`.
9. Publication gate — `scripts/verify-container-base-package.sh` checks payload,
   metadata, all 38 `depends` in recipe order, both container overrides, and
   byte-equality with `packages/`; run from `scripts/validate.sh` over `repo/core`
   artifacts and from `scripts/stage-installer-packages.sh` on the freshly built
   archive. `tests/test-container-base-package.py` proves each rejection; the published
   `1-3` archive passes unchanged. The two recipe copies are still synced by hand.

Remaining:

4. **Write the producer** for `devario-bootstrap-x86_64.tar.zst` plus its signature
   (`scripts/build-packages-nspawn.sh` already requires an immutable URL for it). Build
   on the assembler primitive from item 1 and match the contract in *Building blocks
   that already exist*: one top-level directory, a detached signature at `<url>.sig`,
   and the same script emitting the OCI image so both lanes share one build.
5. **Confirm registry, signing credentials and tag scheme**; the examples assume GitHub
   Container Registry and `ghcr.io/seafoam-labs/devario`.

## References

- [shelly-alpm][] — Shelly source tree (`development` branch); see
  `docs/isolated-builds.md`, `docs/native-package-backends.md` and
  `isolated-bootstrap-hook-discovery-investigation.md`.
- [devario-custom-packagbuilds][] — full upstream recipe tree, `<repository>/<pkgbase>/`.
- [repo-openapi][] — OpenAPI schema of the published-repository API.
- [archlinux-docker][] — Arch Linux OCI image scripts, the model for this design.
- [debuerreotype][] — reproducible Debian rootfs builds against [snapshot.debian.org][].
- [docker-library][] — Docker Official Images program (externally hosted rootfs rule).

[archlinux-docker]: https://gitlab.archlinux.org/archlinux/archlinux-docker
[shelly-alpm]: https://github.com/Seafoam-Labs/Shelly-ALPM
[devario-custom-packagbuilds]: https://github.com/Seafoam-Labs/devario-custom-packagbuilds
[repo-openapi]: https://repo.seafoam-labs.org/openapi/v1.json
[debuerreotype]: https://github.com/debuerreotype/debuerreotype
[snapshot.debian.org]: https://snapshot.debian.org
[docker-library]: https://github.com/docker-library/official-images
