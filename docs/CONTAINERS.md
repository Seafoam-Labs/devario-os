# Devario Container Images

Status: design proposal whose packaging work is settled — items 2, 3, 6, 7, 8 and 9 of the
work list below. The `devario-container-base` recipe (item 2) is implemented in the upstream
recipe tree and under `packages/`; `1-3` is published in `devario-core`, verified against
the repository signing key, and drops the `alpm` sysusers entry inherited from Arch's
packaging. The publication gate for that artifact (item 9) runs from
`scripts/validate.sh` and from `scripts/stage-installer-packages.sh`, which also stages the
meta package into the local core repository so an ISO build carries it. Item 1 narrows to a
constraint the build inherits from the assembler; item 4 (the producer) is the remaining
implementation work and item 5 is the registry decision. No container pipeline is implemented
in this repository, and the constraints below come from a non-authoritative reference build.

This document describes how Devario can publish OCI container images
(`ghcr.io/seafoam-labs/devario:base`) in the way Arch Linux publishes `archlinux:base`,
and how the same build produces the signed root filesystem archive that the controlled
nspawn builders already know how to consume.

Out of scope: running containers *on* an installed Devario system. The runtime packages
are already published (`podman`, `docker`, `containerd`, `runc`, `crun`, `buildah`,
`skopeo`, `netavark`, `aardvark-dns`, `conmon`, `passt`), and the remaining work there is
policy rather than packaging: none of them is in `iso/packages.x86_64`, rootless
subuid/subgid ranges are empty in `devario-filesystem`, and UFW is enabled by default
(`README.md`) while UFW's default forward policy conflicts with published container
ports. That belongs in a separate plan.

## Principles

- Images are assembled by a Shelly package transaction against signed repositories, not
  by unpacking package archives by hand. That keeps dependency resolution, scriptlets,
  ALPM/RLPM hooks, file ownership and the local package database inside the supported
  transaction path.
- The image must contain a valid Shelly local package database for everything it ships.
  A root assembled by extraction has no database, and Shelly resolves hook `Depends`
  entries and every later transaction against it.
- A distributed image never contains a private signing key. `shelly keyring init`
  generates a GnuPG master key, so the keyring directory is created at first use inside
  the container, with the same commands as the installed-system unit
  (`iso/airootfs/etc/systemd/system/shelly-keyring-init.service`) but run from the
  container entrypoint (see *Configuration and state the base image has to own*).
- Container images are convenience artifacts on their own lane. They are not promotion
  candidates and must not consume or produce the release input-lock inputs described in
  `release/`.
- The published image must be able to update itself: `shelly sync` and `shelly install`
  have to work out of the box inside the running container.

## How other distributions build their images

Researched on 2026-12-02 from the primary sources collected in *References*. Every major
distribution converges on the same shape this document proposes: a package-manager
transaction into a directory, a deterministic rootfs tarball, and a `FROM scratch` image
(or a direct tarball import) on top.

| Distribution | Rootfs producer | Image assembly and notes |
| --- | --- | --- |
| Arch Linux | [archlinux-docker][]: `pacman -r` under `fakechroot -- fakeroot` with `--noscriptlet`; every host libalpm hook masked by a `/dev/null` symlink in a build hookdir; then chroot for `update-ca-trust`, `pacman-key --init/--populate`, `systemd-sysusers` | Two-stage Dockerfile: an Alpine stage downloads the externally hosted rootfs and checks its SHA256, then `FROM scratch` with OCI labels, `ldconfig`, `os-release` injection, `LANG`, `CMD`. Variants `base`/`base-devel`/`multilib-devel`/`repro`; tags encode date and job number; cosign keyless signing from GitLab CI OIDC |
| Debian | [debuerreotype][]: `debootstrap` against [snapshot.debian.org][] at a recorded epoch, deterministic tar, minimizing config | Rootfs tarballs consumed by [docker-library][]; `slim` variants produced by stripping docs |
| Ubuntu | [livecd-rootfs][] builds on Launchpad (≤ 25.04); [Rockcraft][rockcraft] from the [ubuntu-base][] recipe (25.10+) | Tarballs tracked per release in the ubuntu-base repository, imported into the official image |
| Alpine | Release minirootfs tarballs per architecture; [alpine-make-rootfs][] (≈300 lines of shell, `apk` into a root directory, optional chroot script) for custom sets | [docker-alpine][] imports the minirootfs; [sloci-image][] can pack a single-layer OCI image without a daemon |
| Fedora | [KIWI descriptions built in Koji][fedora-kiwi] via pungi (`Container-Base-Generic` / `-Minimal` profiles) | Docker tar.xz produced by the compose |
| openSUSE | [KIWI recipes in OBS][opensuse-containers] (`openSUSE:Containers:*` projects) | Published to registry.opensuse.org after openQA gating |
| AlmaLinux | [livemedia-creator + kickstart][almalinux-docker] | Rootfs tarballs imported into the official image |
| Rocky Linux | Kickstart-built rootfs tarballs | [`FROM scratch` + `ADD layer.tar.xz /`][rocky-sig-cloud]; `nodocs` by default, `-minimal` variant with microdnf |
| Gentoo | Official stage3 tarballs | [Dockerfile imports, cron-built][gentoo-docker]; the portage tree ships as a separate volume image |
| Void Linux | [void-mklive][] `mkrootfs.sh` (xbps into a root directory) | Per-architecture ROOTFS tarballs, imported |
| NixOS | [dockerTools.buildLayeredImage][nix-dockertools] | Pure build, no Docker daemon; layers derived from store paths, reproducible by construction |
| Wolfi / Chainguard | [apko][]: declarative YAML over APK packages, no `RUN` equivalent | Direct OCI output, reproducible by default, SBOMs and keyless signing |

What Devario takes from them:

- Arch is the closest model, and the pipeline below already adopts its tag scheme
  (`base-<date>.<job>`, with `base` and `latest` tracking the newest build), cosign
  keyless signing from the CI OIDC identity, OCI labels, and the `ldconfig` +
  `os-release` injection in the image stage.
- Arch needs `fakechroot`/`fakeroot`/`--noscriptlet` and hook masking because pacman has
  no clean alternate-root mode. Shelly's `RootDir` plus `HookDirMode = Replace` provides
  the same isolation natively, which is why this design needs none of those wrappers.
- Arch's `repro` variant strips the pacman keyring and expects `pacman-key --init` on
  first run — the same reasoning as the never-bake-`GPGDir` principle above.
- Debian and Arch's `repro` pin a point-in-time repository snapshot
  (snapshot.debian.org, archive.archlinux.org). Devario has no archive mirror yet, so the
  recorded database `etag` plus the pinned inventory is the substitute.
- Arch locks the root password after running sysusers (CVE-2019-5021).
  `devario-filesystem` already ships a locked root account (`root:!*` in `/etc/shadow`),
  so the image inherits that.
- The Docker Hub library requires externally hosted, checksum-verified rootfs tarballs
  (Arch's Alpine verify stage exists for exactly that rule). This matters only if
  Devario ever applies for official-image status; the ghcr.io/quay.io lanes do not need
  it.

## Building blocks that already exist

| Asset | Location | Role for images |
| --- | --- | --- |
| Isolated target-root transaction | `isolated_config()`, `mounted_root()`, `inventory()` in `builder.py` inside the pinned tarball under `tools/devario-iso-builder/` (see `source.lock.json`) | Renders `RootDir`, `DBPath`, `CacheDir`, `GPGDir`, `HookDirMode = Replace`, `HookDir`; mounts `proc/sys/dev/pts/shm/run/tmp`; asserts that every requested package was installed |
| Same primitive, second caller | `scripts/build-packages-core.py` (`config_text()`, `provision()`) | Proves the primitive also builds a headless, non-bootable Devario root |
| Shelly bootstrap extraction | `scripts/build-iso.sh` (`bsdtar -xf … usr/bin/shelly usr/bin/shelly-key`) | Builder needs only the Shelly CLI, not a host package-manager integration |
| Keyring bootstrap recipe | `scripts/build-iso.sh` (`shelly-key --init`, `--populate-from … --populate devario`) | Per-build keyring outside the target root |
| Runtime configuration template | `iso/shelly.runtime.conf` | Becomes `/etc/shelly.conf` in the image with `@DEVARIO_CORE_*@` substituted |
| Signed rootfs archive contract (consumer only) | `scripts/build-packages-nspawn.sh`; `scripts/build-iso-controlled-nspawn.sh` delegates to it | Expects `devario-bootstrap-x86_64.tar.zst` signed at `<url>.sig`, verifies the archive with `gpgv` against `packages/devario-keyring/devario.gpg`, and extracts it with `bsdtar --numeric-owner --strip-components=1`, so the tarball must have exactly one top-level directory. The root must identify as `ID=devario`, which `devario-filesystem` already supplies. The consumer then overwrites `/etc/shelly.conf` with `packages/devario-base/shelly.conf`, reinstalls the keyring files, recreates the Shelly state directories, extracts the current `shelly-cli` package over the root, and installs `base-devel git sudo python` itself. No producer exists in this repository |
| Package repository API | [OpenAPI schema][repo-openapi] | Read-only index over the same published repositories (next section) |
| Published-root ISA gate | `scripts/verify-root-isa.py`, `tests/test-root-isa.py` | Scans every ELF file in a directory or package archive, gates on the `x86 ISA needed` GNU property, and states how much of the root the notes cannot prove |
| Assembled-image ISA gate | `scripts/verify-image-isa.sh`, `tests/test-image-isa.py` | Called by `scripts/build-iso.sh` after the builder succeeds; gates the assembled root at v3, writes `IMAGE-ISA.json` beside the image, and deletes the ISO if the root exceeds the baseline |

The rootfs archive stage below closes that producer gap, so one build feeds both the
container registry and the controlled builders. `DEVARIO_BOOTSTRAP_URL` must be an
immutable HTTPS URL, never a `/latest` path.

## The repository API

The API at `https://repo.seafoam-labs.org/api/v1` (schema at [repo-openapi][]) is an index
over the published repositories, not a second trust root: an image build resolves against
the signed `.db` files. It is still worth wiring into the pipeline, for pre-flight resolution
of a package set and for human verification of an inventory. All routes are anonymous,
cached for about 15 seconds, rate-limited to 60 requests per minute per address, and
return RFC 9457 problem details on error.

- `GET /api/v1/repositories` returns the fourteen published repositories with `id`,
  `name`, `packageCount`, `architectures`, `gpgKeyFingerprint`, `publicKeyUrl`,
  `serverUrl`, `syncPrefix` and `lastIndexed`. As of 2026-12-02: `devario-libs` 1342
  packages, `devario-core` 1230, `devario-development` 395, `devario-utilities` 349,
  every repository publishing `x86_64` only, all under one signing key
  (`BB62CD2725FD8E25558F900A84F94F672976872C`).
- `GET /api/v1/packages?q=&repository=&arch=&sort=&name=&group=&signed=` returns a flat
  JSON array (no pagination). `q` is a substring match over name, description, provides
  and groups; `name` and `group` are exact matches. Each row carries `repo`, `name`,
  `version`, `fileName`, `downloadUrl`, `sha256Sum`, `compressedSize`, `installedSize`,
  `licenses`, `groups`, `provides` and `hasPgpSignature`.
- `GET /api/v1/repositories/{repository}/packages/{arch}/{name}` gives detail for one
  package, adding `depends`, `conflicts`, `replaces`, `files` and `requiredBy`. The
  `files` list is the cheapest way to check what a package actually installs without
  reading its recipe. `GET /api/v1/packages/{arch}/{name}` is the same route against the
  default repository only. On a repository-scoped route the `{arch}` segment selects nothing
  for an `any` package: `…/packages/any/devario-container-base` and
  `…/packages/x86_64/devario-container-base` both return the same record, so a pre-flight
  script can pass either (verified 2026-12-04).

Three naming traps, all verified against the live API on 2026-12-02:

1. **Repository routes are keyed on the repository `id`, not its display name.**
   The default repository has `id: "default"` but `name: "seafoam-labs"`, so
   `/api/v1/repositories/default/packages/x86_64/shelly` works while
   `/api/v1/repositories/seafoam-labs/…` returns 404, and the bare
   `/api/v1/packages/{arch}/{name}` route searches only `default`. This repository's
   `repositories/defaults.json` does not list that repository at all — it enables the
   eight `devario-*` repositories also present in `iso/shelly.runtime.conf`.
2. **Some packages are published in more than one repository at different versions.**
   `shelly` and `shelly-cli` are 3.4.2-1 in `devario-core` but 3.4.1-1 in `default`, and
   `shelly-git` exists in both. Repository order and exact pinning decide which one a
   transaction gets.
3. **Not every package is in `devario-core`.** `python`, `nodejs`, `podman`, `docker`,
   `crun`, `runc`, `containerd`, `containers-common`, `netavark`, `aardvark-dns`,
   `conmon`, `catatonit`, `passt`, `buildah`, `skopeo`, `podman-compose` and `zip` are in
   `devario-development`; `htop`, `inetutils`, `time` and `unzip` are in
   `devario-utilities`; `rsync` is in `devario-core`. A build that enables only
   `devario-core` and `devario-libs` cannot resolve the ISO profile, let alone a
   container tooling variant.

Shelly also has its own root-provisioning primitive, `shelly build --isolated` and its
`shellystrap` helper, documented in `docs/isolated-builds.md` of the Shelly source tree
([Shelly-ALPM][shelly-alpm]). It is not usable for Devario guests yet: under the `pacman`
path profile that the published Shelly build uses, guest hook discovery reads only
`<root>/usr/share/libalpm/hooks` and `<root>/etc/pacman.d/hooks`, so Devario's RLPM hooks
under `<root>/usr/share/rlpm/hooks` never run.
`isolated-bootstrap-hook-discovery-investigation.md` in that tree documents the cause and
an unmerged fix. The Devario assembler's `isolated_config()` already sets
`HookDirMode = Replace` plus both RLPM hook directories, which is why the ISO path is
unaffected, and the image pipeline should reuse it rather than shellystrap.

## Pipeline

1. **Rootfs stage.** Resolve and install an explicit, pinned package list into a fresh
   directory using a rendered config with `RootDir`, `DBPath`, `CacheDir`, `GPGDir`, and
   `HookDirMode = Replace` plus `HookDir` entries pointing inside the target root. Verify
   the repository database signature with `gpgv --keyring
   packages/devario-keyring/devario.gpg` before any transaction, then assert the installed
   inventory twice: with `inventory()` from the assembler, and with `shelly -Q` run against
   the target root's `DBPath`. Gate the assembled root with
   `scripts/verify-root-isa.py --max-level 3 --json <inventory-directory>/isa.json` and keep
   the JSON report beside the image digest (item 8 of *Constraints verified by a reference
   build*).
2. **Archive stage.** `tar --numeric-owner --xattrs --acls --sort=name
   --mtime=@$SOURCE_DATE_EPOCH --clamp-mtime` piped to `zstd --long -19`, plus `sha256sum`
   and a detached GPG signature. This is the artifact the nspawn bootstrap contract
   consumes.
3. **Image stage.** `FROM scratch`, `COPY` the unpacked rootfs, then
   `RUN ldconfig && update-ca-trust`, `os-release` version injection, `ENV LANG=C.UTF-8`,
   `ENTRYPOINT ["/usr/bin/devario-container-entrypoint"]`, `CMD ["/usr/bin/bash"]`,
   and the standard `org.opencontainers.image.*` labels (title, version, revision,
   created, source, licenses).
4. **Signing and attestation.** Keyless cosign signing from the CI OIDC identity for the
   image, detached GPG for the archive, and an inventory JSON document beside the image
   digest following the shape already produced by
   `scripts/verify-image-boundary.sh --write-inventory`.
5. **Publication.** Start with one registry (GitHub Container Registry) and a scheduled tag
   scheme that encodes date and job id, e.g. `base-20261202.0.14`, with both `base` and
   `latest` tracking the newest build. Docker Hub and quay.io can be added later without
   changing the build.

## Package set and variants

Start with a single image, the `base` tag on `ghcr.io/seafoam-labs/devario`. A second
variant is deliberately deferred until the first is published and stable.

`devario-base` is not a usable container base, because it depends on the `shelly` meta
package, which pulls the desktop stack:

```text
devario-base -> shelly -> gtk4 -> gst-plugins-bad-libs -> mesa -> llvm-libs   (194 MiB)
devario-base -> shelly -> shelly-flatpak-backend -> flatpak
devario-base -> shelly -> shelly-cli -> git -> perl
devario-base -> inxi -> perl, pciutils
```

`devario-base` also `provides`/`conflicts`/`replaces` `base` in its recipe, which is
why the container recipe below must not do the same: two packages claiming `base`
makes every later dependency statement ambiguous.

Measured on 2026-12-04 against the signed `.db` files of the eight repositories enabled
by `repositories/defaults.json` and `iso/shelly.runtime.conf` (each database verifies with
`gpgv` against `packages/devario-keyring/devario.gpg`); download and installed columns are
sums of `%CSIZE%` and `%ISIZE%`, and every row includes the meta package it requests. The
resolver is a port of `Shelly.Rlpm/src/structs/Resolver.zig`, `PackageRelation.zig` and
`Version.zig`: a dependency already satisfied by a selected package is skipped, a literal
package name is preferred over a virtual provider, provider lists follow repository order,
and `Version.compareStrings` lets `name=1.2` match version `1.2-4` because pkgrel is
ignored when the dependency omits it. Each archive in the approved set was then downloaded
and compared to its database `%SHA256SUM%` (114 of 114 matched), so these are published
numbers rather than estimates. The build's own recorded inventory remains the authority:
only a live transaction can surface the silently skipped packages of *Constraints verified
by a reference build* item 7. The published approved set is `devario-container-base` `1-3`
(`devario-core/x86_64`, built 2026-12-04T19:31:49Z,
`sha256:0cd771944205544414f85c2bdcbd59066a527de4ed5cfa6bebd4bc4d41edfb19`), whose `.db`
record and the repository API at `https://repo.seafoam-labs.org/api/v1/packages` agree on
all 38 `depends` entries and their order. `1-3` differs from `1-2` only by dropping the
inherited `alpm` sysusers entry and correcting the `DownloadUser` comment in
`/etc/shelly.conf`, so the measured counts and sizes below describe both.

| Set | Packages | Download | Installed |
| --- | --- | --- | --- |
| `devario-base` (the ISO base profile) | 304 | 557 MiB | 1957 MiB |
| `shelly` meta alone (GUI stack) | 261 | 513 MiB | 1755 MiB |
| `devario-devel` meta alone | 133 | 400 MiB | 1342 MiB |
| `podman` alone | 124 | 258 MiB | 826 MiB |
| Shelly floor: `shelly-cli` + `devario-filesystem` + `devario-keyring` | 88 | 156 MiB | 532 MiB |
| previous `devario-container-base` 1-1 | 102 | 179 MiB | 618 MiB |
| **approved container base set** (published `devario-container-base` 1-3) | 114 | 184 MiB | 633 MiB |
| approved set + build essentials | 120 | 313 MiB | 1054 MiB |
| approved set + dev tools, hand-written list | 140 | 406 MiB | 1300 MiB |
| approved set + `devario-devel` | 152 | 440 MiB | 1472 MiB |
| approved set + `podman buildah skopeo` | 148 | 352 MiB | 1117 MiB |

The approved base set is a shell plus `shelly-cli`, `devario-filesystem` (which provides
the `filesystem` hierarchy), `devario-keyring`, CA certificates, `curl`, `gnupg`,
`pinentry`, `libarchive`, `sqlite`, `openssl`, `shadow`/`pam`, the usual file and text
tools, and eight CI conveniences (`jq`, `ripgrep`, `less`, `rsync`, `unzip`, `zip`, `time`,
`strace`) added by the item 7 decision. Selecting `shelly-cli` instead of `shelly` keeps
`git`, `gnupg`, `curl`, `sqlite`, `sudo` and `openssl`, which a build or CI image needs,
and drops `gtk4`, `mesa`, `llvm-libs` and `flatpak`.

**The set cannot be shrunk much further, because its size is Shelly's dependency graph, not
the list.** The floor costs 532 MiB installed of the approved 633 MiB, so every tool the
recipe names beyond those three packages accounts for about 100 MiB in total, and the eight
conveniences cost 15 MiB over recipe `1-1`. The installed-size leaders are transitive, and
each traces back either to `shelly-cli` or to an explicit entry of this recipe:

| Installed | Chain |
| --- | --- |
| 74 MiB `perl`, 7 MiB `db5.3` | `shelly-cli -> git -> perl -> db5.3` |
| 45 MiB `icu`, 3 MiB `libxml2` | recipe `libarchive -> libxml2>=2.7.3 -> icu` |
| 44 MiB `leancrypto`, 9 MiB `gnutls` | `shelly-cli -> gnupg -> gnutls -> leancrypto` |
| 39 MiB `glib2`, 1 MiB `pinentry` | `shelly-cli -> gnupg -> pinentry -> libsecret -> glib2` |
| 12 MiB `tpm2-tss` | `shelly-cli -> gnupg -> tpm2-tss` |

`libarchive` is the one entry a future image-only variant could reconsider — dropping it
removes `libxml2` and `icu` with it, 51 MiB installed — but it stays, because the same
recipe feeds the nspawn bootstrap root, which runs package builds that need `bsdtar`.
Shelly's own CLI links a private `libarchive-shelly.so.13` and publishes no `libarchive.so`
provision, so nothing else in the set can satisfy that dependency either.

A second image variant stays deferred, as decided in item 7. If it returns, prefer a
hand-written list over the `devario-devel` meta: the meta is 172 MiB installed heavier for
`systemd`, `dbus`, `gdb`, `kbd`, `kmod`, `cpio`, `gettext` and `texinfo`, which a container
has no use for, while `devario-devel` is the option that needs no list to maintain.

Two properties of the published set shape any hand-written list. There is no `base`
or `base-devel`: the development meta is `devario-devel`. And dozens of dependency
bundles publish `%ISIZE% = 0` because they ship only `.PKGINFO`, `.MTREE` and
`.BUILDINFO` — `gcc-libs`, `devario-devel` and `ca-certificates` are examples.
`gcc-libs` gets its runtime libraries through its own dependencies on `libgcc`,
`libstdc++`, `libasan` and friends (`libgcc` provides `libgcc_s.so=1-64`). Shelly
resolves that indirection correctly; a build that fetches archives itself must not
assume that a package name implies files.

That set is expressed once as the `devario-container-base` recipe, so the
image, the nspawn bootstrap root, and any later container tooling share one dependency
list. Its home in the upstream recipe tree is `devario-core/devario-container-base/`
(`devario-installer/` is not a published repository, so it must not go there even though
`devario-keyring` lives in that directory), with a byte-identical copy under this
repository's `packages/devario-container-base/`, which is what
`scripts/build-packages-core.py` actually builds. Following `packages/devario-base/PKGBUILD`,
and unlike it, the recipe does not `provide`/`replace` `base`; it stays free of compiled
code, and its content is the dependency list plus the container copy of `/etc/shelly.conf`,
the Shelly state directories, and the first-run entrypoint script (section *Configuration
and state the base image has to own*):

```sh
# Maintainer: Devario maintainers
pkgname=devario-container-base
pkgver=1
pkgrel=2
pkgdesc="Package set for a Devario OCI base image and nspawn bootstrap root"
arch=('any')
url="https://github.com/Seafoam-Labs/devario-os"
license=('GPL-3.0-or-later')
depends=(
  'devario-filesystem' 'devario-keyring' 'shelly-cli' 'bash' 'coreutils' 'grep' 'sed'
  'tar' 'gawk' 'findutils' 'diffutils' 'file' 'procps-ng' 'psmisc' 'which' 'shadow'
  'bzip2' 'gzip' 'xz' 'zstd' 'licenses' 'ca-certificates-mozilla'
  'ca-certificates-utils' 'curl' 'openssl' 'libarchive' 'gnupg' 'git' 'sudo' 'sqlite'
  'jq' 'ripgrep' 'less' 'rsync' 'unzip' 'zip' 'time' 'strace'
)
backup=('etc/shelly.conf')
# source=('shelly.conf' 'devario-container-entrypoint') and package() are omitted:
# package() installs the generated container shelly.conf and the entrypoint script,
# and creates the state directories listed in *Configuration and state the base image
# has to own*.
```

Every name in the `depends` list exists in the published repositories, re-checked against
the signed databases on 2026-12-04: thirty-five of the thirty-eight resolve in
`devario-core`, while `zip` is published in `devario-development` and `time` and `unzip` in
`devario-utilities`. That is intentional and it is a load-bearing fact about the recipe:
`devario-container-base` lives in `devario-core` but pulls from three repositories, so a
build that enables only `devario-core` and `devario-libs` cannot install it. The entries
stay bare names or minimums, like `devario-base`: the repositories roll continuously and the
upstream recipe tree has no precedent for exact cross-package version pins, so pinning every
entry to `name=epoch:version-pkgrel` inside the recipe would break the meta package on every
dependency bump. Exact pins belong to the image build's requested set and recorded
inventory instead (section *Repository snapshots and pinning*). `pinentry` and `pam` arrive
transitively through `gnupg` and `shadow`, so they are not repeated in the list. The recipe
is listed in `RECIPES` in `scripts/build-packages-core.py:16`,
the list that decides which `packages/` recipes get built and published, **and** in the
data-only skip tuple at `scripts/build-packages-core.py:43` (alongside `devario-filesystem`,
`devario-keyring`, `devario-base` and `devario-system-integration`), so its runtime
dependencies are not pulled into the compiler root. A recipe that is not listed in `RECIPES`
never reaches the repository the image stage resolves against.

Pin exact package names and versions for reproducibility, in the form
`name=epoch:version-pkgrel` that `scripts/build-packages-core.py` already passes to Shelly.
These pins apply to the image build's requested set and inventory, not to the recipe's
`depends` list. `Resolver.zig` also accepts a repository-qualified target,
`devario-core/shelly-cli=3.4.2-1`, which is the form to pin when a name is published in more
than one repository at different versions (trap 2 of *The repository API*). Two ordering
rules follow from the same file and both belong to the requested set, not only to the
recipe:

- Request `devario-container-base` (or the packages in its `depends` order) rather than an
  alphabetized list. `glibc` and `fakeroot` depend on the bare name `filesystem`, and
  `choose()` prefers a literal package of that name over a virtual provider unless a
  selected package already satisfies the dependency. `devario-filesystem` provides
  `filesystem=2026.09.23` and conflicts with `filesystem`, so it wins only by being
  requested first — otherwise the transaction installs the package it conflicts with.
- Never resolve a bare name where a `-git` package provides it. That is not hypothetical:
  `shelly-git` provides `shelly=3.1.6.r85.gf264eae4`, so `devario-base`'s dependency
  `shelly>=3.1.6-2` is satisfiable by either package, and the published metas already avoid
  the ambiguity by pinning exactly — `shelly` 3.4.2-1 depends on `shelly-cli=3.4.2-1` and
  `shelly-flatpak-backend=3.4.2-1`. `shelly-cli-git` provides `shelly-cli=3.1.6.r85.gf264eae4`,
  so the risk reaches this recipe too; the approved set is safe because `choose()` takes the
  literal `devario-core/shelly-cli` 3.4.2-1 before consulting any provider, and because
  `shelly-cli` 3.4.2-1 lists `shelly-cli-git` in its conflicts. Both facts are worth
  re-asserting from the recorded inventory of every image build.

### Configuration and state the base image has to own

Most of what makes `shelly` work inside a root is not supplied by `shelly-cli`. Checked
against the published archives (the API's `files` list) and the upstream recipe tree:

| Provider | What it installs |
| --- | --- |
| `shelly-cli` | binaries, `/etc/shellybuild.conf`, `libarchive-shelly.so.13`, shell completions, man page and polkit policy — no `/etc/shelly.conf`, no sysusers entry, no keyring directory |
| `devario-keyring` | `/usr/share/shelly/keyrings/devario-core{.gpg,-trusted,-revoked}` and `/usr/share/devario/keyrings/devario-core-active-signer`, which is what `shelly keyring populate devario-core` reads |
| `devario-base` | `/etc/shelly.conf` (with `backup=('etc/shelly.conf')`), the directories `/etc/shelly.d/gnupg`, `/etc/shelly.d/hooks`, `/usr/share/rlpm/hooks`, `/var/cache/shelly/pkg`, `/var/lib/shelly`, `/usr/lib/sysusers.d/alpm.conf` (`u alpm - "Shelly Package Management" -`), and `sockets.target.wants` symlinks for the `@etc-shelly.d-gnupg` gpg-agent/dirmngr/keyboxd sockets |

Since a container base deliberately excludes `devario-base`, the image build owns that
configuration: the `devario-container-base` recipe ships a container-appropriate
`/etc/shelly.conf` and creates the state directories, instead of the image stage
hand-writing files. Two facts about that copy matter. The packaged
`/etc/shelly.conf` and this repository's `iso/shelly.runtime.conf` are near-copies of the
same policy that have already drifted — `ParallelDownloads = 5` versus `100`, and the ISO
copy drops `DownloadUser` and `RestartPolicy` — and `scripts/build-packages-core.py` holds
two more partial copies (`config_text()` and the inline block in `provision()`). The
shipped container copy is the `devario-base` config with exactly two overrides
(`DisableSandboxNetwork` added, `DownloadUser` removed), and
`tests/test-container-base-recipe.py` in the upstream tree keeps the copies honest: it
compares every config section against `devario-base` and stages both recipes' `package()`
to guard the duplicated state directories and socket activation links, and to assert that the
container set does not ship the `alpm` sysusers entry. It also requires the recipe to declare
only the metadata a data-only meta package may carry, refuses `shelly` and `devario-base` in
`depends`, and checks the committed `.SRCINFO` against `shelly build --makesrcinfo PKGBUILD`.
`devario-core/devario-container-base/README.md`
puts the same summary beside the recipe.
The removal has a reason: the packaged copy sets `DownloadUser = shelly-downloader`, and
nothing in this dependency set creates that user. RLPM only enters its download sandbox when
`DownloadUser` names one (`DownloadSandbox.applicable` in
`Shelly.Rlpm/src/structs/DownloadSandbox.zig`), so an ephemeral root downloads as root,
which is what the reference build did with a working `shelly sync`. Which package owns
`shelly-downloader` stays a question for an installed system, not for a root that is
thrown away.

The duplicated state directories and gpg-agent socket links are inert inside an OCI
container, which has no systemd. They are there for the nspawn bootstrap root, which
`systemd-nspawn` does boot and which then needs the same `/etc/shelly.d/gnupg` socket
activation as an installed system. The `alpm` sysusers entry that `devario-base` ships is
not duplicated: it belongs to Arch's packaging, where `DownloadUser = alpm` names it, and
RLPM resolves its download sandbox user from `DownloadUser` instead (see the override
above). `devario-container-base` `1-3` is the first version without it.

The container copy also has to set `DisableSandboxNetwork` in `[options]`. RLPM runs
hooks and scriptlets in a worker that unshares a network namespace unless this option is
set (`Shelly.Rlpm/src/actions/worker.zig`), and a container without `CAP_SYS_ADMIN`
cannot create one, so the transaction aborts with `Package setup post_hook failed`,
`Worker setup: network (errno 1)` and `Exit status 125` (see *Constraints verified by a
reference build*). With the option set the worker skips the unshare and runs the hook. The
worker still changes root with `chroot`, so the runtime must keep `CAP_SYS_CHROOT`; Docker
and Podman grant it by default, but a stricter runtime profile has to be documented with
the image.

The image also needs an entrypoint that creates the keyring once, because a container
does not boot systemd and the installed-system unit cannot run. If
`/var/lib/devario/shelly-keyring.ready` is absent, run `shelly keyring init -n`,
`shelly keyring populate -n devario-core`, and create the marker with
`install -Dm644 /dev/null /var/lib/devario/shelly-keyring.ready`; finish with
`exec "$@"`. Invoked with no command arguments, the entrypoint falls back to
`/usr/bin/bash`, mirroring the image's `CMD`. The upstream test suite covers the
once-only init, the failure path and the fallback.
The `devario-container-base` recipe ships this script as
`/usr/bin/devario-container-entrypoint`, so it is versioned, testable, and equally
available to the nspawn bootstrap root; the image stage only sets `ENTRYPOINT` to it.
`CMD` stays `/usr/bin/bash`, so an interactive run still opens a shell. A runtime started with a
read-only root filesystem cannot run the init, so its documentation has to name the same
commands and marker as the required first-run step. Without one of the two paths,
`shelly sync` and `shelly install` do not work out of the box, and the principle above is
not met.

### Where recipe provenance is checkable

The full upstream recipe tree is [devario-custom-packagbuilds][], laid out as
`<repository>/<pkgbase>/`, mirroring the repository names in
`repositories/defaults.json`: `devario-core/devario-base/PKGBUILD`,
`devario-development/podman/PKGBUILD`, `default/shelly/PKGBUILD`. This repository's
`packages/` is the subset that `scripts/build-packages-core.py` builds — for
`devario-base` both carry the same version (`3-22`), and the published package confirms it.
When deciding what belongs in an image, read the upstream recipe (or the API `files`
list) to see what a package actually installs; the dependency metadata alone hides facts
like the table above. Recipe directories are keyed on `pkgbase`, not on package name:
the `shelly` pkgbase in `default/shelly/PKGBUILD` publishes `shelly`, `shelly-cli`,
`shelly-flatpak-backend`, `shelly-notify` and `shelly-notify-none`, so looking for
`shelly-cli/` finds nothing. Shelly itself is [Shelly-ALPM][shelly-alpm], whose default
branch is `development`; its devario-profile recipe stays in that tree rather than being
copied here (see the second caveat below).

Two provenance caveats, verified on 2026-12-03:

1. **A recipe directory is not a publication target.** `devario-keyring` lives under
   `devario-installer/` in the upstream tree but is published in `devario-core`, and
   `devario-installer` is not among the fourteen published repositories at all. Place
   `devario-container-base` under `devario-core/` so directory and publication target agree.
2. **The devario-profile Shelly recipe lives in Shelly-ALPM, not in this tree.**
   `packaging/devario/PKGBUILD` and `libarchive-shelly-cmake.patch` are the source of the
   `devario-core` `shelly` family at 3.4.2-1: `_shelly_path_profile=devario`,
   `_shelly_libalpm=false`, vendored libarchive 3.8.11, and a `.SRCINFO` regenerated beside
   them. `Shelly-ALPM/docs/native-package-backends.md` documents
   `shelly build ./packaging/devario/PKGBUILD`. The recipes in this tree —
   `default/shelly/PKGBUILD` (3.3.0) and `devario-bleeding-edge/shelly/PKGBUILD` (3.4.2) —
   both build `_shelly_path_profile=pacman` from a release tarball and ship no private
   libarchive, so they are not interchangeable with it, and this tree cannot reproduce the
   published `devario-core` Shelly artifacts: those are rebuilt from Shelly-ALPM. The guard
   in `scripts/build-iso.sh` rejects any `shelly-key --help` that does not report
   `/usr/share/shelly/keyrings`, which is exactly the pacman-profile failure mode. Since the
   container's first-run keyring init and `shelly sync`/`install` depend on that CLI, image
   builds must consume the published `devario-core` artifact (or rebuild from
   `Shelly-ALPM/packaging/devario/`), never the pacman-profile recipes.

## Trust model

- Repository databases are detached-signed (`<repo>.db.sig`) by the active signer listed in
  `repositories/defaults.json`, and each database entry carries `%SHA256SUM%` and
  `%PGPSIG%`. The published databases are gzip-compressed tarballs named after their
  repository — `devario-core.db` at
  `https://mirrors.seafoam-labs.org/devario-core/x86_64/devario-core.db`, with
  `devario-core.db.sig` beside it — holding one `<package>-<version>/desc` file per package.
  `SigLevel = Required DatabaseOptional` inside a container was verified to work against
  the live repositories.
- `packages/devario-keyring/` is the verification root at build time; its key verifies as
  `Remora Repository Signing <remora@localhost>`.
- Do not bake `GPGDir` (`/etc/shelly.d/gnupg`) into an image. `shelly keyring init` creates
  a master key and a revocation certificate, so a baked keyring would be redistributed to
  every container started from that image. Ship `devario-keyring` (which installs
  `/usr/share/shelly/keyrings/devario-core.gpg`) and run
  `shelly keyring init -n && shelly keyring populate -n devario-core` from the entrypoint
  at first container start (see *Configuration and state the base image has to own*).
  Note that an unanswered key-import prompt makes `shelly sync` fail with `SyncDbFailed`,
  so the entrypoint must run non-interactively (`-n`).
- The image must select the RLPM backend explicitly when the installed Shelly build does not
  default to it: write `{"NativePackageBackend":"rlpm"}` to
  `$XDG_CONFIG_HOME/shelly/config.json`, as `scripts/build-packages-core.py` does, and check
  that `shelly-key --help` reports `/usr/share/shelly/keyrings` so an unpatched build is
  rejected rather than silently used.

## Repository snapshots and pinning

The repositories roll continuously and are republished in place. On 2026-12-02 alone,
`devario-core.db` on `mirrors.seafoam-labs.org` served at least four generations
(`last-modified` 11:22:19Z, 11:42:55Z, 11:59:32Z, 12:32:49Z), the package count moved
between fetches (1213 entries, then 1230), and the database encoding changed between
generations. `GET /api/v1/repositories` tracks the same rotation in `lastIndexed`, so
index and mirror move together. An image build must therefore treat a repository
snapshot as a recorded input:

- Select `name=epoch:version-pkgrel` for every package in the build's requested set (the
  recipe's `depends` stays unpinned), and store the resolved inventory (name, version,
  filename, SHA256) next to the image digest.
- Record the database `etag` or `last-modified` used by the build in the OCI
  `version`/`revision` labels and in the inventory document.
- Fail the build when a requested name does not resolve. A Shelly transaction logs
  unresolved dependencies and continues, which is the failure mode already documented at
  `scripts/build-iso.sh`.

What a verified snapshot looks like, so the shape is known rather than assumed: all 127
names in `iso/packages.x86_64` resolve across the eight enabled repositories; every
enabled repository's `.db` verifies with `gpgv` against
`packages/devario-keyring/devario.gpg`; and `base`, `base-devel` and `cronie` are not
published by any of the fourteen repositories.

## Constraints verified by a reference build

A non-authoritative experiment on 2026-12-02 assembled 99 packages into a root filesystem,
imported it with `podman import`, and ran it: 655 MiB unpacked, 145 MiB compressed rootfs.
`/etc/os-release` reported `ID=devario`, `shelly --version` reported `3.4.2`, and inside the
container `shelly keyring init`, `shelly keyring populate devario-core`,
`shelly sync standard` and `shelly install standard patch` all succeeded against the live
signed repositories. Everything below was observed in that setup.

1. Shelly downloads package names containing `+` correctly; a hand-written fetch step does
   not. Shelly retrieved `glibc-2.44+r50+g1848099f063e-2-x86_64.pkg.tar.zst` and
   `libgcc-16.2.1+r23+gd564253eb6c8-2-x86_64.pkg.tar.zst` without trouble, while a `curl`
   step in the same experiment got HTTP 404 until `+` was percent-encoded as `%2B`.
   Downloads therefore belong to Shelly; any separate fetcher must encode.
2. Bare names can resolve to a `-git` provider. The published `shelly-cli-git` build is not
   built with the Devario path profile and still points at `/etc/pacman.d/gnupg` and
   `/usr/share/pacman/keyrings`, which the guard in `scripts/build-iso.sh` rejects.
3. Unpacking archives without running transactions produces a broken image: the CA bundle
   behind `/etc/ssl/certs/ca-certificates.crt` is generated content, so every TLS operation
   fails with `SslError`. Running `ldconfig` and `update-ca-trust` fixes it, which is why the
   image stage keeps both steps even when hooks already ran.
4. An extracted root has no Shelly package database. `/var/lib/shelly` was empty and
   `shelly -Q` listed 24 entries while the files of 99 packages were present. That breaks
   later transactions rather than only reporting: `runHook` resolves each hook's
   `Depends =` entries against the local database, and `AssumeInstalled` does not satisfy
   them (`Shelly.Rlpm/src/structs/TransactionActions.zig`), so the next install failed with
   `HookDependencyMissing` on glibc's `10-glibc-locale-gen.hook`, which declares
   `Depends = bash` and `Depends = glibc`. This is the mechanism behind the database
   assertion in the rootfs stage.
5. By default, hook and scriptlet execution requires the ability to create a network
   namespace. Shelly runs hooks in a worker it spawns from its own executable, and that
   worker unshares the network namespace unless the hook opts out
   (`Shelly.Rlpm/src/actions/worker.zig`, `Shelly.Rlpm/src/structs/ActionProcess.zig`). In
   a container without that privilege the worker reports a setup failure and the
   transaction aborts, observed as `Package setup post_hook failed:
   11-glibc-ldconfig.hook`, `Exit status 125`, `Worker setup: network (errno 1)`.
   `DisableSandboxNetwork` in the package-manager config makes the worker skip the unshare
   entirely (`DisableSandbox`, `DisableSandboxFilesystem`, `DisableSandboxSyscalls`,
   `DisableSandboxNetwork` are parsed in
   `Shelly.PackageManager/src/alpm/configuration.zig` and applied to the RLPM backend in
   `Shelly.PackageManager/src/rlpm/configuration.zig`), which is what a containerized build
   step needs. Building the root on the host with `RootDir`, as the ISO path does, needs no
   such change.
6. Hooks and scriptlets must be read from the target root. If `HookDirMode = Replace` and the
   two target-relative `HookDir` entries are omitted, the build host's own
   `/etc/shelly.d/hooks` are inherited and the transaction fails with `FileNotFound` /
   `CommitFailed`.
7. An alternate-root transaction can silently skip packages. Requesting 103 packages into a
   target root installed 97 and reported success; the six missing were `shelly-cli`, `glib2`,
   `gnupg`, `pinentry`, `libsecret`, and `zlib`, all of which were installed in the builder
   image itself. A real ISO build from a full Devario host does install those same names, so
   the cause is environment-specific. This is the behaviour already documented at
   `scripts/build-iso.sh` ("Shelly currently succeeds even when an explicitly requested
   package is not available"), and it makes the post-transaction inventory assertion
   mandatory, not optional.
8. Repository binaries carry an x86-64-v3 baseline, and this repository is not what sets
   it. `scripts/build-packages-core.py:180` passes `-march=x86-64-v3`, and so do the workers
   that build the published archives: measured 2026-12-04 with `scripts/verify-root-isa.py`
   over the assembled published `devario-container-base` 1-2 closure (114 packages
   extracted into one root, 1092 ELF files), 68.1% of the files declare a needed level, the
   highest declared anywhere is x86-64-v3, and nothing declares anything above it. The 1-3
   closure resolves the same 114 packages and the removed sysusers file is not ELF, so the
   measurement carries over. The earlier 1-1 closure gave the same verdict (102 packages,
   1067 files, 68.3% declared).
   Spot checks across the other repositories agree:
   `python`, `nodejs`, `gcc`, `podman`, `buildah`, `skopeo`, `crun`, `runc`, `conmon` and
   `iptables` all declare v3, and so do the eight CI conveniences in the approved set.
   `glibc`, `coreutils`, `openssl`, `libgcrypt`, `leancrypto` and the new `xxhash` also
   contain x86-64-v4 (AVX-512) instructions, visible only in the `x86 ISA used` property, so
   they are runtime-dispatched paths that a v3 CPU never executes; the gate lists them
   (`usr/bin/cksum`, `usr/bin/wc`, `usr/lib/libc.so.6`, `usr/lib/libmvec.so.1`,
   `usr/lib/xxhsum`, …) without failing on them.

   Three consequences. Images advertise x86-64-v3 and state it in their documentation. A v2
   or v1 image cannot be produced here at all: the floor belongs to the repositories, so a
   second baseline needs a v2 build profile upstream, not a variant tag downstream. And the
   absence of the needed property is not proof of compatibility — binutils and GCC emit it,
   Zig, Rust and Go objects generally do not, which is why 31.9% of the scanned files
   (including `shelly-cli`, `ripgrep`, `libunwind`, `libonig` and `libpopt`) are unproven
   rather than clean. `scripts/verify-root-isa.py` therefore reports its coverage alongside
   its verdict; `packages/calamares/verify-isa.py` applies the same rule to one recipe's
   payload at build time. Externally built packages default to `-march=x86-64`
   (`scripts/build-packages-nspawn.sh`), so a root assembled from both producers is still
   held to whatever the highest archive in it requires — which is why the gate scans the
   whole root instead of trusting a build-time flag.

## Reproducibility

Follow the Arch pattern: fix `TZ=UTC`, export `SOURCE_DATE_EPOCH`, use the deterministic tar
options above, and build the image with `podman build --source-date-epoch
--rewrite-timestamp`. Compare a rebuilt archive with `diffoscope` and a rebuilt image with
`diffoci`. Reproducibility requires a pinned package list: a rolling repository snapshot and
a reproducible image cannot both be unpinned. Two builds of the same package list with
different `SOURCE_DATE_EPOCH` produced different image IDs in the reference experiment,
which is expected and is why the revision label has to carry the pinned list digest rather
than the image ID.

## CI placement

The only workflow today is `.github/workflows/validate.yml`, which builds nothing that is
published. A container build should be a separate, scheduled workflow (for example
`container-images.yml`) that uploads the rootfs archive and its checksum as a downloadable
package and pushes signed images to a registry. It must not read or write the release inputs
under `release/`, and its runner needs privileges for mounts and device nodes in the target
root, so a VM-style runner rather than a plain container runner.

## Work required before the first image

1. Narrowed to a constraint: `inventory()` in the pinned assembler
   (`tools/devario-iso-builder/`, `builder.py`) already fails when any requested package was
   not installed, and both existing consumers call it — the ISO path right after
   `shelly install`, and `scripts/build-packages-core.py` with an additional set-equality
   assertion. Reusing that primitive gives the image pipeline the same guard; a hand-rolled
   `shelly install` into a target root would not. The skip itself remains an upstream Shelly
   note (see *Constraints verified by a reference build* item 7) and no longer blocks the
   first image.
2. Done: the container package set is expressed once as
   `devario-core/devario-container-base` in the upstream recipe tree, with a byte-identical
   copy in this repository's `packages/`. The recipe owns the container `/etc/shelly.conf`
   (the `devario-base` copy with two overrides), the Shelly state directories, and
   the `/usr/bin/devario-container-entrypoint` script, because those come from `devario-base`
   on an installed system and the image deliberately excludes that package. It is listed in
   `RECIPES` and in the data-only skip tuple in `scripts/build-packages-core.py`, and
   `tests/test-container-base-recipe.py` in the upstream tree guards its invariants (no
   `base` provides/replaces, `DisableSandboxNetwork` set, `DownloadUser` absent, state
   directories and entrypoint installed, config and shared state in lockstep with
   `devario-base`). Exact version pins stay in the image inventory, not in `depends`.
   `devario-container-base` `1-3` is published in `devario-core` and carries the recipe's
   `depends` order, `/etc/shelly.conf` and entrypoint byte for byte. It drops the inherited
   `alpm` sysusers entry, which RLPM never resolves.
3. Done: the devario-profile Shelly recipe stays in Shelly-ALPM's `packaging/devario/` as
   its single source and is not duplicated into the packages tree. Its stale `.SRCINFO` is
   regenerated at 3.4.2-1, `Shelly-ALPM/docs/native-package-backends.md` records that the
   `devario-core` packages are built from it, and the provenance is written down here (see
   *Where recipe provenance is checkable*). The `devario-core` artifacts `shelly`,
   `shelly-cli`, `shelly-flatpak-backend`, `shelly-tui`, `shelly-notify` and
   `shelly-notify-none` at 3.4.2-1 are rebuilt from that directory, not from the tree.
4. Write the producer for `devario-bootstrap-x86_64.tar.zst` plus its signature, since
   `scripts/build-packages-nspawn.sh` already requires an immutable URL for it. Build it on
   the assembler primitive from item 1 and match the contract in *Building blocks that
   already exist*: one top-level directory, a detached signature at `<url>.sig`, and the same
   script emitting the OCI image so both lanes share one build.
5. Confirm registry, signing credentials and tag scheme; the examples above assume GitHub
   Container Registry and `ghcr.io/seafoam-labs/devario`.
6. Done: published images advertise **x86-64-v3**. It is the measured floor of the
   repositories (item 8 above), it applies to the ISO for the same reason, and
   `scripts/verify-root-isa.py` gates every assembled root at that level with its coverage
   stated; `scripts/build-iso.sh` enforces it on the ISO root through
   `scripts/verify-image-isa.sh`, which removes the image if the gate fails. No v2/v1 lane exists or is planned: that would take a repository build profile,
   not an image variant.
7. Done: the approved container base set is the `devario-container-base` `depends` list of
   2026-12-04 — the original 30 names plus `jq`, `ripgrep`, `less`, `rsync`, `unzip`, `zip`,
   `time` and `strace` — at 114 packages / 184 MiB download / 633 MiB installed, and `1-3`
   is published so an image build can request it directly.
   The list was written against the repository as it is (no `base`, `base-devel` or
   `cronie`; `devario-devel` as the development meta; container tooling in
   `devario-development`; file-less bundles such as `gcc-libs` and `devario-filesystem`),
   and a second image variant stays deferred with the measured comparison recorded in
   *Package set and variants*.
8. Done: package resolution is driven by the signed `.db` files, which are the trust root;
   the repository API stays a pre-flight check and the easier way for a human to verify what
   a build pulled. The build records the resolved inventory and the database
   `etag`/`last-modified` it resolved against (section *Repository snapshots and pinning*).
9. Done: `scripts/verify-container-base-package.sh` gates the published artifact the way the
   `devario-base` block in `scripts/validate.sh` gates that package; `scripts/validate.sh`
   runs it over every `repo/core/devario-container-base-[0-9]*.pkg.tar.zst` it finds, and
   `scripts/stage-installer-packages.sh` runs it on the freshly built archive before staging
   it into the local core repository, so an ISO build gates the artifact even when no
   repository snapshot was present during validation. It checks
   the payload (`etc/shelly.conf`, the state directories, the six `sockets.target.wants`
   links and their targets, and an executable `usr/bin/devario-container-entrypoint`), the
   metadata (`arch = any`, `backup = etc/shelly.conf`, no `provides`/`conflicts`/`replaces`,
   no `base`, `devario-base` or `filesystem` dependency, and all 38 `depends` entries in
   recipe order), and the two container overrides (`DisableSandboxNetwork` set, `DownloadUser`
   absent). It also compares the packaged config and entrypoint byte for byte with
   `packages/`. That copy is still kept in step with `devario-core/devario-container-base/`
   by hand, and neither tree guards that step. `tests/test-container-base-package.py` builds
   archives from the recipe and proves each rejection. The published `1-3` archive passes the
   gate unchanged (verified 2026-12-04), as `1-2` did before the sysusers cleanup. The
   upstream test still stops at the staging directory, so this gate and the repository
   signature check are what stand between a packaging regression and a base image without a
   package manager configuration.

## References

Devario and Seafoam Labs:

- [shelly-alpm][] — Shelly source tree (`development` branch); see
  `docs/isolated-builds.md` and `isolated-bootstrap-hook-discovery-investigation.md`.
- [devario-custom-packagbuilds][] — full upstream recipe tree, `<repository>/<pkgbase>/`.
- [repo-openapi][] — OpenAPI schema of the published-repository API.

Other distributions (researched 2026-12-02):

- [archlinux-docker][] — Arch Linux OCI image scripts (the model for this design);
  GitHub mirror at <https://github.com/archlinux/archlinux-docker>.
- [debuerreotype][] — reproducible Debian rootfs builds; [snapshot.debian.org][] — the
  point-in-time archive it pins; [docker-library][] — Docker Official Images program.
- [ubuntu-base][] — Canonical's OCI rootfs recipes and tarball tags;
  [livecd-rootfs][] — the Launchpad project behind ≤ 25.04 builds;
  [rockcraft][] — the tool used from 25.10 on.
- [alpine-make-rootfs][] — Alpine rootfs builder script; [docker-alpine][] — official
  Alpine image imports; [sloci-image][] — daemonless single-layer OCI packer.
- [fedora-kiwi][] — Fedora's KIWI-in-Koji cloud/container image change; pungi-fedora
  composes carry the `Container-Base-*` profiles.
- [opensuse-containers][] — openSUSE wiki on KIWI/OBS container builds.
- [almalinux-docker][] — AlmaLinux livemedia-creator + kickstart build scripts.
- [rocky-sig-cloud][] — Rocky Linux `FROM scratch` Dockerfiles and rootfs tarballs.
- [gentoo-docker][] — Gentoo stage3/portage image Dockerfiles.
- [void-mklive][] — Void Linux image/rootfs maker (`mkrootfs.sh`).
- [nix-dockertools][] — nixpkgs `dockerTools` documentation.
- [apko][] — Chainguard's declarative APK-to-OCI builder (Wolfi).

[archlinux-docker]: https://gitlab.archlinux.org/archlinux/archlinux-docker
[shelly-alpm]: https://github.com/Seafoam-Labs/Shelly-ALPM
[devario-custom-packagbuilds]: https://github.com/Seafoam-Labs/devario-custom-packagbuilds
[repo-openapi]: https://repo.seafoam-labs.org/openapi/v1.json
[debuerreotype]: https://github.com/debuerreotype/debuerreotype
[snapshot.debian.org]: https://snapshot.debian.org
[docker-library]: https://github.com/docker-library/official-images
[ubuntu-base]: https://git.launchpad.net/cloud-images/+oci/ubuntu-base
[livecd-rootfs]: https://launchpad.net/livecd-rootfs
[rockcraft]: https://github.com/canonical/rockcraft
[alpine-make-rootfs]: https://github.com/alpinelinux/alpine-make-rootfs
[docker-alpine]: https://github.com/alpinelinux/docker-alpine
[sloci-image]: https://github.com/jirutka/sloci-image
[fedora-kiwi]: https://fedoraproject.org/wiki/Changes/KiwiBuiltCloudImages
[opensuse-containers]: https://en.opensuse.org/Building_derived_containers
[almalinux-docker]: https://github.com/AlmaLinux/docker-images
[rocky-sig-cloud]: https://github.com/rocky-linux/sig-cloud-instance-images
[gentoo-docker]: https://github.com/gentoo/gentoo-docker-images
[void-mklive]: https://github.com/void-linux/void-mklive
[nix-dockertools]: https://github.com/NixOS/nixpkgs/blob/master/doc/build-helpers/images/dockertools.section.md
[apko]: https://github.com/chainguard-dev/apko
