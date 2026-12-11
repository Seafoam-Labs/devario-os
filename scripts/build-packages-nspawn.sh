#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_dir="$(cd -- "$script_dir/.." && pwd)"
# shellcheck source=lib/repository.sh
source "$script_dir/lib/repository.sh"

if [[ "${1:-}" == --managed-build ]]; then
  shift
  exec "$script_dir/build-external-packages-nspawn.sh" "$@"
fi

container_root="${DEVARIO_NSPAWN_ROOT:-/var/lib/machines/devario-builder}"
bootstrap_url="${DEVARIO_BOOTSTRAP_URL:-}"
bootstrap_cache="${DEVARIO_BOOTSTRAP_CACHE:-/var/cache/devario/bootstrap}"
bootstrap_keyring="${DEVARIO_BOOTSTRAP_KEYRING:-$project_dir/packages/devario-keyring/devario.gpg}"
repository_snapshot_url="${DEVARIO_REPOSITORY_SNAPSHOT_URL:-}"

container_user="devario-build"
container_project_dir="/build"
marker_name=".devario-nspawn-builder-v2"
prepare_only=0
release_build="${DEVARIO_RELEASE_BUILD:-0}"
release_output=''

usage() {
  cat <<'EOF'
Usage: sudo ./scripts/build-packages-nspawn.sh [--prepare-only] [--output DIR] [package-directory ...]

Create or reuse a Devario systemd-nspawn package builder, bootstrap it
with the repository's Shelly package, and build baseline Devario packages into
repo/core/. Package transactions are performed through Shelly.

Options:
  --prepare-only  Prepare the container without building packages.
  --output DIR    Fresh controlled release output (required with
                  DEVARIO_RELEASE_BUILD=1)
  -h, --help      Show this help text.

Package directories:
  When supplied, build only those directories and refresh the repository with
  the existing artifacts for all other packages.

Environment:
  DEVARIO_NSPAWN_ROOT       Container root (default: /var/lib/machines/devario-builder)
  DEVARIO_BOOTSTRAP_URL     Devario bootstrap archive URL
  DEVARIO_BOOTSTRAP_CACHE   Download cache directory
  DEVARIO_BOOTSTRAP_KEYRING      Devario bootstrap public-key bundle
  DEVARIO_GNUPGHOME         Optional external signing-key home to bind into the container
  DEVARIO_SIGNING_KEY       Optional signing-key fingerprint passed to the package build
EOF
}

requested_packages=()
while (( $# )); do
  case "$1" in
    --prepare-only)
      prepare_only=1
      ;;
    --output)
      (( $# >= 2 )) || { echo '--output requires a directory.' >&2; exit 2; }
      release_output="$2"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      requested_packages+=("$1")
      ;;
  esac
  shift
done

if (( prepare_only && ${#requested_packages[@]} != 0 )); then
  echo "--prepare-only cannot be combined with package directories." >&2
  exit 2
fi
if [[ "$release_build" != 0 && "$release_build" != 1 ]]; then
  echo 'DEVARIO_RELEASE_BUILD must be 0 or 1.' >&2
  exit 2
fi
if (( release_build && ! prepare_only )) && { [[ -z "$release_output" ]] || (( ${#requested_packages[@]} )); }; then
  echo 'A controlled release requires --output and the complete package set.' >&2
  exit 2
fi
if (( ! release_build )) && [[ -n "$release_output" ]]; then
  echo '--output is reserved for DEVARIO_RELEASE_BUILD=1 controlled builds.' >&2
  exit 2
fi
if (( release_build )); then
  if ! devario_validate_https_url "$bootstrap_url" \
    || [[ "$bootstrap_url" == */latest || "$bootstrap_url" == */latest/* ]]; then
    echo 'Controlled releases require an immutable HTTPS Devario bootstrap URL (not /latest/).' >&2
    exit 1
  fi
  if [[ ! "$repository_snapshot_url" =~ ^https://[a-z0-9.-]+(:[0-9]{1,5})?/snapshots/[A-Za-z0-9._-]+/$ ]]; then
    echo 'DEVARIO_REPOSITORY_SNAPSHOT_URL must select an exact named immutable repository snapshot.' >&2
    exit 1
  fi
  if [[ -d "$container_root" ]] \
    && [[ -n "$(find "$container_root" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
    echo 'A controlled release requires a fresh, empty DEVARIO_NSPAWN_ROOT; builder reuse is forbidden.' >&2
    exit 1
  fi
fi

if (( EUID != 0 )); then
  echo "Run this script through sudo so it can create and enter the container." >&2
  exit 1
fi
if [[ "$container_root" != /* || "$bootstrap_cache" != /* ]]; then
  echo "DEVARIO_NSPAWN_ROOT and DEVARIO_BOOTSTRAP_CACHE must be absolute paths." >&2
  exit 1
fi

if [[ ! -d "$project_dir/.git" ]]; then
  echo "Could not identify the Devario project root at $project_dir." >&2
  exit 1
fi

for command_name in awk bsdtar curl find getent gpg gpgv grep install sort stat systemd-nspawn; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    echo "Missing required host command: $command_name" >&2
    exit 1
  fi
done
# shellcheck source=lib/python-env.sh
source "$script_dir/lib/python-env.sh"
devario_use_validation_python

if [[ ! -r "$bootstrap_keyring" ]]; then
  echo "The Devario bootstrap keyring is unavailable: $bootstrap_keyring" >&2
  exit 1
fi

build_uid="$(stat -c '%u' "$project_dir")"
build_gid="$(stat -c '%g' "$project_dir")"
if [[ ! "$build_uid" =~ ^[0-9]+$ || ! "$build_gid" =~ ^[0-9]+$ ]]; then
  echo "Could not determine numeric ownership for $project_dir." >&2
  exit 1
fi
if (( build_uid == 0 || build_gid == 0 )); then
  echo "The project must be owned by a regular user before package building." >&2
  exit 1
fi

bootstrap_shelly_repo="${DEVARIO_SHELLY_BOOTSTRAP_REPO:-$project_dir/repo/core}"
bootstrap_keyring_dir="${DEVARIO_BOOTSTRAP_KEYRING_DIR:-$project_dir/packages/devario-keyring}"
mapfile -t shelly_packages < <(
  find "$bootstrap_shelly_repo" -maxdepth 1 -type f \
    -name 'shelly-cli-[0-9]*.pkg.tar.zst' -print | sort -V
)
if (( ${#shelly_packages[@]} == 0 )); then
  echo "No Shelly bootstrap package exists in $bootstrap_shelly_repo." >&2
  echo "Place a trusted shelly-cli-*.pkg.tar.zst there before creating the builder." >&2
  exit 1
fi
shelly_package="${shelly_packages[-1]}"
if ! bsdtar -xOf "$shelly_package" .PKGINFO \
  | grep -Fqx 'pkgname = shelly-cli'; then
  echo "The selected bootstrap archive is not a Shelly package: $shelly_package" >&2
  exit 1
fi
if (( release_build )); then
  shelly_signature="$shelly_package.sig"
  [[ -f "$shelly_signature" && ! -L "$shelly_signature" ]] || {
    echo 'The controlled Shelly bootstrap package requires a detached signature.' >&2
    exit 1
  }
  devario_validate_keyring_bundle "$bootstrap_keyring_dir" devario-core production
  devario_gpgv_active_signature "$shelly_signature" "$shelly_package"
fi

run_container_root() {
  systemd-nspawn \
    --quiet \
    --register=no \
    --console=pipe \
    --resolv-conf=replace-host \
    --directory="$container_root" \
    "$@"
}

container_marker="$container_root/$marker_name"
if [[ -e "$container_root" && ! -d "$container_root" ]]; then
  echo "The requested container root is not a directory: $container_root" >&2
  exit 1
fi

if [[ ! -f "$container_marker" ]]; then
  if [[ -d "$container_root" ]] \
    && [[ -n "$(find "$container_root" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
    echo "Refusing to overwrite an unrecognized nonempty container root:" >&2
    echo "  $container_root" >&2
    echo "Choose an empty DEVARIO_NSPAWN_ROOT or move the existing directory." >&2
    exit 1
  fi

  install -d -m 0755 "$container_root" "$bootstrap_cache"
  bootstrap_archive="$bootstrap_cache/devario-bootstrap-x86_64.tar.zst"
  bootstrap_signature="$bootstrap_archive.sig"
  download_archive="$bootstrap_archive.part"
  download_signature="$bootstrap_signature.part"
  verification_dir="$(mktemp -d /tmp/devario-bootstrap-gpg.XXXXXX)"
  verification_keyring="$verification_dir/bootstrap.gpg"

  cleanup_downloads() {
    rm -f -- "$download_archive" "$download_signature"
    rm -rf -- "$verification_dir"
  }
  trap cleanup_downloads EXIT

  [[ -n "$bootstrap_url" ]] || { echo "Set DEVARIO_BOOTSTRAP_URL to a signed Devario bootstrap archive." >&2; exit 1; }
  devario_validate_https_url "$bootstrap_url"
  echo "Downloading the Devario bootstrap filesystem..."
  curl --fail --location --show-error \
    --output "$download_archive" "$bootstrap_url"
  curl --fail --location --show-error \
    --output "$download_signature" "$bootstrap_url.sig"

  echo "Verifying the Devario bootstrap signature..."
  # Verify against the pinned binary Devario public-key bundle.
  cp -- "$bootstrap_keyring" "$verification_keyring"
  gpgv --keyring "$verification_keyring" \
    "$download_signature" "$download_archive"
  mv -f -- "$download_archive" "$bootstrap_archive"
  mv -f -- "$download_signature" "$bootstrap_signature"
  rm -rf -- "$verification_dir"
  trap - EXIT

  echo "Extracting the container filesystem at $container_root..."
  bsdtar --numeric-owner --strip-components=1 \
    -xpf "$bootstrap_archive" -C "$container_root"
  printf '%s\n' 'Devario systemd-nspawn baseline package builder' \
    > "$container_marker"
else
  echo "Reusing the Devario builder at $container_root"
fi

bootstrap_archive="$bootstrap_cache/devario-bootstrap-x86_64.tar.zst"
bootstrap_signature="$bootstrap_archive.sig"
if (( release_build )); then
  # Preserve and verify the exact signed repository databases used for
  # dependency resolution. Shelly's sync cache is compared byte-for-byte below.
  snapshot_id="${repository_snapshot_url##*/snapshots/}"
  snapshot_id="${snapshot_id%/}"
  snapshot_id="${snapshot_id//\//-}"
  repository_snapshot_dir="$bootstrap_cache/repository-snapshot-$snapshot_id"
  install -d -m 0755 "$repository_snapshot_dir"
  verification_dir="$(mktemp -d /tmp/devario-repository-snapshot-gpg.XXXXXX)"
  verification_keyring="$verification_dir/bootstrap.gpg"
  cp -- "$bootstrap_keyring" "$verification_keyring"
  for repository_name in devario-core; do
    for suffix in db db.sig; do
      destination="$repository_snapshot_dir/$repository_name.$suffix"
      curl --fail --location --show-error \
        --output "$destination.part" \
        "$repository_snapshot_url$repository_name/x86_64/$repository_name.$suffix"
      mv -f -- "$destination.part" "$destination"
    done
    gpgv --keyring "$verification_keyring" \
      "$repository_snapshot_dir/$repository_name.db.sig" \
      "$repository_snapshot_dir/$repository_name.db"
  done
  rm -rf -- "$verification_dir"
fi

# Native bootstrap roots use Shelly storage directly. The signed archive already
# carries the container policy: it sets no DownloadUser (nothing in this package
# set creates shelly-downloader, so the RLPM download sandbox cannot start) and
# it disables the hook worker's network namespace. Replacing that with the
# installed-system copy breaks sync inside an ephemeral root. Only a bootstrap
# that ships no configuration falls back to the installed-system copy.
if [[ ! -f "$container_root/etc/shelly.conf" ]]; then
  echo 'The bootstrap archive carries no Shelly configuration; installing the installed-system copy.' >&2
  install -Dm644 "$project_dir/packages/devario-base/shelly.conf" \
    "$container_root/etc/shelly.conf"
fi
if (( release_build )); then
  python3 - "$container_root/etc/shelly.conf" "$repository_snapshot_url" <<'PYCONF'
import pathlib,sys
p=pathlib.Path(sys.argv[1]); text=p.read_text()
text=text.replace('https://mirrors.seafoam-labs.org/devario-core/$arch',sys.argv[2]+'devario-core/$arch')
p.write_text(text)
PYCONF
fi
install -Dm644 "$bootstrap_keyring" "$container_root/usr/share/shelly/keyrings/devario-core.gpg"
install -Dm644 "$project_dir/packages/devario-keyring/devario-trusted" "$container_root/usr/share/shelly/keyrings/devario-core-trusted"
install -Dm644 "$project_dir/packages/devario-keyring/devario-revoked" "$container_root/usr/share/shelly/keyrings/devario-core-revoked"
install -d -m 0755 \
  "$container_root/etc/shelly.d" \
  "$container_root/var/cache/shelly"
install -d -m 0755 "$container_root/var/lib/shelly" \
  "$container_root/var/cache/shelly/pkg" "$container_root/etc/shelly.d/gnupg" \
  "$container_root/etc/shelly.d/hooks"
if ! grep -Eq '^ID=("devario"|devario)$' "$container_root/etc/os-release"; then
  echo 'The bootstrap must identify as Devario; a foreign bootstrap is not a native build input.' >&2
  exit 1
fi

# The current locally trusted Shelly binary is only a bootstrap tool. It is
# replaced by the package freshly compiled against the Devario userspace.
echo "Installing the Shelly bootstrap into the container..."
bsdtar --numeric-owner -xpf "$shelly_package" -C "$container_root"
run_container_root /usr/bin/shelly --version
key_help="$(run_container_root /usr/bin/shelly-key --help)"
if [[ "$key_help" != *'/usr/share/shelly/keyrings'* ]]; then
  echo 'The Shelly bootstrap predates the Devario public-key directory patch. Rebuild the Devario-profile shelly-cli package.' >&2
  exit 1
fi

echo "Initializing the Devario package trust store through Shelly..."
run_container_root /usr/bin/shelly keyring init
run_container_root /usr/bin/shelly keyring populate devario-core
run_container_root /usr/bin/shelly sync standard --no-confirm
if (( release_build )); then
  for repository_name in devario-core; do
    if ! cmp -s "$repository_snapshot_dir/$repository_name.db" \
      "$container_root/var/lib/shelly/sync/$repository_name.db"; then
      echo "Shelly resolved against unexpected $repository_name database bytes." >&2
      exit 1
    fi
  done
fi
run_container_root /usr/bin/shelly upgrade standard --no-confirm
run_container_root /usr/bin/shelly install standard --no-confirm \
  devario-devel git sudo python

# Prepare Python tooling inside the container, before any root-tree attestation.
# The host virtualenv is not portable across Python ABIs or filesystem roots.
validation_wheelhouse="${DEVARIO_VALIDATION_WHEELHOUSE:-${VIRTUAL_ENV%/envs/*}/wheels}"
if [[ ! -d "$validation_wheelhouse" ]]; then
  if [[ "${DEVARIO_VALIDATION_OFFLINE:-0}" == 1 ]]; then
    echo "Offline container preparation requires a wheel cache: $validation_wheelhouse" >&2
    exit 1
  fi
  install -d -m 0755 "$validation_wheelhouse"
fi
validation_wheelhouse="$(realpath -e -- "$validation_wheelhouse")"
validation_prepare_options=()
if [[ "${DEVARIO_VALIDATION_OFFLINE:-0}" == 1 ]]; then
  validation_prepare_options+=(--offline)
fi
run_container_root --bind-ro="$script_dir:/run/devario-python-source" \
  --bind-ro="$validation_wheelhouse:/run/devario-python-wheels" \
  /usr/bin/bash -c '
    set -euo pipefail
    install -d -m 0755 /opt/devario/validation-python/wheels
    for wheel in /run/devario-python-wheels/*.whl; do
      [[ -f "$wheel" ]] || continue
      cp -- "$wheel" /opt/devario/validation-python/wheels/
    done
    exec /usr/bin/python3 -I -B /run/devario-python-source/prepare-validation-env.py \
      --cache-dir /opt/devario/validation-python "$@"
  ' prepare-validation "${validation_prepare_options[@]}"

# The package lane supplies its own Shelly build policy (baseline ISA, distro
# hardening, packager identity) as a private XDG configuration layer, so host or
# administrator fragments cannot raise the generated package ISA above original
# x86-64.

echo "Configuring container user $container_user ($build_uid:$build_gid)..."
run_container_root /usr/bin/bash -s -- \
  "$container_user" "$build_uid" "$build_gid" <<'EOF'
set -euo pipefail
requested_user="$1"
requested_uid="$2"
requested_gid="$3"

existing_user="$(getent passwd "$requested_uid" | awk -F: '{ print $1 }' || true)"
if [[ -n "$existing_user" && "$existing_user" != "$requested_user" ]]; then
  echo "Container UID $requested_uid is already owned by $existing_user." >&2
  exit 1
fi

existing_group="$(getent group "$requested_gid" | awk -F: '{ print $1 }' || true)"
if [[ -z "$existing_group" ]]; then
  groupadd --gid "$requested_gid" "$requested_user"
  existing_group="$requested_user"
fi

if [[ -z "$existing_user" ]]; then
  useradd --create-home --uid "$requested_uid" \
    --gid "$existing_group" "$requested_user"
fi

groupadd --force wheel
usermod --append --groups wheel "$requested_user"
install -d -m 0750 /etc/sudoers.d
printf '%s ALL=(ALL:ALL) NOPASSWD: ALL\n' "$requested_user" \
  > /etc/sudoers.d/devario-builder
chmod 0440 /etc/sudoers.d/devario-builder
EOF

if (( prepare_only )); then
  echo "Baseline builder is ready at $container_root"
  echo "Run this script again without --prepare-only to build packages."
  exit 0
fi

if (( release_build )); then
  # Release construction never binds the mutable checkout into the builder.
  # Export the exact committed tree, mount all inputs read-only, copy into a
  # fresh internal work directory, and bind only a fresh output directory RW.
  for release_command in python3 sha256sum; do
    command -v "$release_command" >/dev/null 2>&1 || {
      echo "Missing release command: $release_command" >&2
      exit 1
    }
  done
  release_output="$(realpath -m -- "$release_output")"
  if [[ -e "$release_output" ]] \
    && [[ -n "$(find "$release_output" -mindepth 1 -print -quit)" ]]; then
    echo "Release output must be fresh and empty: $release_output" >&2
    exit 1
  fi
  install -d -o "$build_uid" -g "$build_gid" -m 0755 "$release_output"
  release_temp="$(mktemp -d /tmp/devario-core-nspawn.XXXXXX)"
  container_release_work=''
  cleanup_release() {
    if [[ -n "$container_release_work" \
      && "$container_release_work" == /var/tmp/devario-core.* ]]; then
      run_container_root /usr/bin/rm -rf -- "$container_release_work" >/dev/null 2>&1 || true
    fi
    rm -rf -- "$release_temp"
  }
  trap cleanup_release EXIT

  core_archive="$release_temp/devario-os.tar"
  core_report="$release_temp/devario-os.json"
  "$script_dir/verify-repository-boundary.sh" --repository "$project_dir" \
    --archive "$core_archive" --report "$core_report"
  core_snapshot="$release_temp/devario-os"
  install -d -m 0755 "$core_snapshot"
  bsdtar -xf "$core_archive" -C "$core_snapshot"
  core_commit="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["commit"])' "$core_report")"
  source_date_epoch="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sourceDateEpoch"])' "$core_report")"
  bootstrap_archive="$bootstrap_cache/devario-bootstrap-x86_64.tar.zst"
  [[ -f "$bootstrap_archive" && ! -L "$bootstrap_archive" ]] || {
    echo 'Verified bootstrap archive is unavailable.' >&2
    exit 1
  }
  signing_args=()
  signing_env=()
  if [[ -z "${DEVARIO_GNUPGHOME:-}" || -z "${DEVARIO_SIGNING_KEY:-}" ]]; then
    echo 'A controlled release requires an external signing home and exact active key.' >&2
    exit 1
  fi
  signing_home="$(realpath -e -- "$DEVARIO_GNUPGHOME")"
  signing_mode="$(stat -c '%a' "$signing_home")"
  signing_owner="$(stat -c '%u' "$signing_home")"
  if [[ "$signing_mode" != 700 || "$signing_owner" != "$build_uid" ]]; then
    echo 'The external signing home must be owned by the invoking build user and mode 0700.' >&2
    exit 1
  fi
  for forbidden_root in "$project_dir" "$release_output" "$container_root" "$bootstrap_cache"; do
    forbidden_root="$(realpath -m -- "$forbidden_root")"
    if [[ "$signing_home" == "$forbidden_root" || "$signing_home" == "$forbidden_root/"* ]]; then
      echo 'The signing home must be physically outside source, output, builder, and input roots.' >&2
      exit 1
    fi
  done
  source "$script_dir/lib/repository.sh"
  devario_validate_keyring_bundle "$project_dir/packages/devario-keyring" devario-core production
  devario_require_active_secret_signer "$signing_home" "$DEVARIO_SIGNING_KEY"
  signing_key="$DEVARIO_SIGNING_FINGERPRINT"
  signing_args+=(--bind="$signing_home:/signing")
  signing_env+=(
    --setenv=DEVARIO_GNUPGHOME=/signing
    --setenv="DEVARIO_SIGNING_KEY=$signing_key"
  )

  # Resolve and install the complete package build dependency closure before
  # freezing the one-shot builder identity. This mode cannot emit artifacts.
  prepare_nspawn=(
    --quiet --register=no --console=pipe --resolv-conf=replace-host
    --directory="$container_root"
    --bind-ro="$core_snapshot:/input/devario-os"
  )
  run_prepare_root() { systemd-nspawn "${prepare_nspawn[@]}" "$@"; }
  container_release_work="$(run_prepare_root /usr/bin/mktemp -d /var/tmp/devario-core.XXXXXX)"
  [[ "$container_release_work" == /var/tmp/devario-core.* ]] || {
    echo 'The container returned an unsafe release-work path.' >&2
    exit 1
  }
  run_prepare_root /usr/bin/install -d -m 0755 \
    "$container_release_work/source" "$container_release_work/package-work" \
    "$container_release_work/repo" "$container_release_work/sources"
  run_prepare_root /usr/bin/cp -a /input/devario-os/. "$container_release_work/source/"
  run_prepare_root /usr/bin/chown -R "$build_uid:$build_gid" "$container_release_work"
  systemd-nspawn "${prepare_nspawn[@]}" \
    --user="$container_user" \
    --chdir="$container_release_work/source" \
    --setenv="DEVARIO_PACKAGE_OUTPUT_DIR=$container_release_work/repo" \
    --setenv="DEVARIO_SOURCE_OUTPUT_DIR=$container_release_work/sources" \
    --setenv="DEVARIO_PACKAGE_WORK_DIR=$container_release_work/package-work" \
    --setenv=DEVARIO_RELEASE_BUILD=1 \
    --setenv=DEVARIO_BUILDER_PREPARE=1 \
    --setenv=DEVARIO_VERIFIED_SOURCE=1 \
    --setenv=DEVARIO_KEY_POLICY=production \
    --setenv="DEVARIO_CORE_COMMIT=$core_commit" \
    --setenv="DEVARIO_CORE_SOURCE_DATE_EPOCH=$source_date_epoch" \
    --setenv="SOURCE_DATE_EPOCH=$source_date_epoch" \
    /usr/bin/env -u LD_PRELOAD ./scripts/build-packages.sh

  run_prepare_root /usr/bin/rm -rf -- "$container_release_work"
  container_release_work=''
  for repository_name in devario-core; do
    cmp -s "$repository_snapshot_dir/$repository_name.db" \
      "$container_root/var/lib/shelly/sync/$repository_name.db" || {
      echo "Prepared builder drifted from locked $repository_name database." >&2
      exit 1
    }
  done

  dependency_closure="$release_temp/dependency-closure.json"
  CONTAINER_ROOT="$container_root" python3 - > "$dependency_closure" <<'PY'
import json, os, pathlib
root=pathlib.Path(os.environ["CONTAINER_ROOT"])/"var/lib/shelly/local"
records=[]
for desc in sorted(root.glob("*/desc")):
 lines=desc.read_text(encoding="utf-8").splitlines(); fields={}; i=0
 while i < len(lines):
  if lines[i].startswith("%") and lines[i].endswith("%") and i+1 < len(lines): fields[lines[i][1:-1]]=lines[i+1]; i+=2
  else: i+=1
 if not all(fields.get(key) for key in ("NAME","VERSION","ARCH")): raise SystemExit(f"incomplete local package record: {desc}")
 records.append({"name":fields["NAME"],"version":fields["VERSION"],"architecture":fields["ARCH"]})
records.sort(key=lambda item:item["name"])
if not records or len({item["name"] for item in records}) != len(records): raise SystemExit("invalid builder dependency closure")
print(json.dumps(records,sort_keys=True,separators=(",",":")))
PY
  container_manifest="$container_root/etc/devario/controlled-builder.json"
  install -d -m 0755 "$(dirname -- "$container_manifest")"
  builder_root_digest="$($script_dir/tree-closure-digest.py --root "$container_root" \
    --exclude dev --exclude proc --exclude sys --exclude run --exclude tmp \
    --exclude var/tmp --exclude input --exclude output --exclude signing \
    --exclude etc/resolv.conf --exclude etc/devario/controlled-builder.json \
    --exclude etc/devario/controlled-builder.json.sig)"
  "$script_dir/write-controlled-builder-manifest.py" \
    --root-tree-sha256 "$builder_root_digest" \
    --repository-snapshot-url "$repository_snapshot_url" \
    --repository-snapshot-dir "$repository_snapshot_dir" \
    --bootstrap-archive "$bootstrap_archive" \
    --bootstrap-signature "$bootstrap_signature" \
    --bootstrap-url "$bootstrap_url" \
    --shelly-bootstrap "$shelly_package" \
    --shelly-bootstrap-signature "$shelly_signature" \
    --dependency-closure "$dependency_closure" \
    --output "$container_manifest"
  GNUPGHOME="$signing_home" gpg --batch --yes --detach-sign \
    --local-user "$signing_key" --output "$container_manifest.sig" "$container_manifest"
  chmod 0444 "$container_manifest" "$container_manifest.sig"
  devario_gpgv_active_signature "$container_manifest.sig" "$container_manifest"

  normalized_bootstrap_keyring="$release_temp/bootstrap.gpg"
  cp -- "$bootstrap_keyring" "$normalized_bootstrap_keyring"
  input_lock="$release_temp/CORE-INPUT-LOCK.json"
  lock_args=(
    --operation packages --core "$project_dir"
    --edition "$project_dir/editions/community"
    --bootstrap-archive "$bootstrap_archive" --bootstrap-signature "$bootstrap_signature"
    --bootstrap-url "$bootstrap_url" --repository-snapshot-dir "$repository_snapshot_dir"
    --repository-snapshot-url "$repository_snapshot_url" --bootstrap-keyring "$normalized_bootstrap_keyring"
    --shelly-bootstrap "$shelly_package" --shelly-bootstrap-signature "$shelly_signature"
    --builder-manifest "$container_manifest" --builder-manifest-signature "$container_manifest.sig"
    --builder-keyring "$project_dir/packages/devario-keyring" --builder-repository devario-core
    --dependency-closure "$dependency_closure" --source-date-epoch "$source_date_epoch"
    --core-keyring "$project_dir/packages/devario-keyring"
  )
  lock_args+=(--core-repo "$bootstrap_shelly_repo")
  "$script_dir/create-core-input-lock.sh" "${lock_args[@]}" --output "$input_lock"
  install -m 0444 "$input_lock" "$release_output/CORE-INPUT-LOCK.json"

  observed_root_digest="$($script_dir/tree-closure-digest.py --root "$container_root" \
    --exclude dev --exclude proc --exclude sys --exclude run --exclude tmp \
    --exclude var/tmp --exclude input --exclude output --exclude signing \
    --exclude etc/resolv.conf --exclude etc/devario/controlled-builder.json \
    --exclude etc/devario/controlled-builder.json.sig)"
  [[ "$observed_root_digest" == "$builder_root_digest" ]] || {
    echo 'Controlled builder root changed before construction.' >&2; exit 1;
  }
  release_nspawn=(
    --quiet --register=no --console=pipe --resolv-conf=replace-host
    --directory="$container_root"
    --bind-ro="$core_snapshot:/input/devario-os"
    --bind-ro="$input_lock:/input/CORE-INPUT-LOCK.json"
    --bind-ro="$container_manifest:/run/devario-controlled-builder/manifest.json"
    --bind-ro="$container_manifest.sig:/run/devario-controlled-builder/manifest.json.sig"
    --bind="$release_output:/output" "${signing_args[@]}"
  )
  run_release_root() { systemd-nspawn "${release_nspawn[@]}" "$@"; }
  container_release_work="$(run_release_root /usr/bin/mktemp -d /var/tmp/devario-core.XXXXXX)"
  [[ "$container_release_work" == /var/tmp/devario-core.* ]] || { echo 'Unsafe container work path.' >&2; exit 1; }
  run_release_root /usr/bin/install -d -m 0755 "$container_release_work/source" "$container_release_work/package-work"
  run_release_root /usr/bin/cp -a /input/devario-os/. "$container_release_work/source/"
  run_release_root /usr/bin/chown -R "$build_uid:$build_gid" "$container_release_work"
  systemd-nspawn "${release_nspawn[@]}" --user="$container_user" \
    --chdir="$container_release_work/source" \
    --setenv=DEVARIO_CONTROLLED_NSPAWN=1 --setenv=DEVARIO_EXPECTED_OPERATION=packages \
    --setenv=DEVARIO_INPUT_LOCK=/input/CORE-INPUT-LOCK.json \
    --setenv=DEVARIO_PACKAGE_OUTPUT_DIR=/output/devario-core \
    --setenv=DEVARIO_SOURCE_OUTPUT_DIR=/output/sources \
    --setenv="DEVARIO_PACKAGE_WORK_DIR=$container_release_work/package-work" \
    --setenv=DEVARIO_RELEASE_BUILD=1 --setenv=DEVARIO_VERIFIED_SOURCE=1 \
    --setenv=DEVARIO_KEY_POLICY=production --setenv=DEVARIO_REPOSITORY_NAME=devario-core \
    --setenv="DEVARIO_CORE_COMMIT=$core_commit" \
    --setenv="DEVARIO_CORE_SOURCE_DATE_EPOCH=$source_date_epoch" \
    --setenv="SOURCE_DATE_EPOCH=$source_date_epoch" "${signing_env[@]}" \
    /usr/bin/env -u LD_PRELOAD ./scripts/build-packages.sh

  install -m 0444 "$container_manifest" "$release_output/CONTROLLED-BUILDER.json"
  install -m 0444 "$container_manifest.sig" "$release_output/CONTROLLED-BUILDER.json.sig"
  "$script_dir/write-builder-attestation.sh" \
    --input-lock "$input_lock" \
    --output-tree "$release_output" \
    --builder-marker "$container_manifest" \
    --builder-packages "$dependency_closure" \
    --operation packages \
    --keyring-dir "$project_dir/packages/devario-keyring" \
    --repository-name devario-core \
    --signing-home "$signing_home" --signing-key "$signing_key" \
    --output "$release_output/BUILDER-ATTESTATION.json"
  printf '%s\n' "consumed core build $core_commit" > "$container_root/.devario-controlled-builder-consumed"
  chmod 0444 "$container_root/.devario-controlled-builder-consumed"
  echo "Controlled core package output: $release_output"
  exit 0
fi

build_container_args=(
  --quiet
  --register=no
  --console=pipe
  --resolv-conf=replace-host
  --directory="$container_root"
  --bind="$project_dir:$container_project_dir"
  --chdir="$container_project_dir"
  --user="$container_user"
)

if [[ -n "${DEVARIO_SIGNING_KEY:-}" ]]; then
  build_container_args+=(--setenv="DEVARIO_SIGNING_KEY=$DEVARIO_SIGNING_KEY")
fi
if [[ -n "${DEVARIO_PACKAGE_OUTPUT_DIR:-}" ]]; then
  build_container_args+=(--setenv="DEVARIO_PACKAGE_OUTPUT_DIR=$DEVARIO_PACKAGE_OUTPUT_DIR")
fi
if [[ -n "${DEVARIO_GNUPGHOME:-}" ]]; then
  if [[ ! -d "$DEVARIO_GNUPGHOME" ]]; then
    echo "DEVARIO_GNUPGHOME is not a directory: $DEVARIO_GNUPGHOME" >&2
    exit 1
  fi
  build_container_args+=(
    --bind="$DEVARIO_GNUPGHOME:/devario-signing"
    --setenv=DEVARIO_GNUPGHOME=/devario-signing
  )
fi

echo "Building Devario packages in the baseline container..."
systemd-nspawn "${build_container_args[@]}" \
  /usr/bin/env -u LD_PRELOAD \
  ./scripts/build-packages.sh "${requested_packages[@]}"

echo "Baseline package build completed. Repository: $project_dir/repo/core"
echo "The container shares the host CPU; retain explicit baseline flags and"
echo "verify package ELF requirements before publishing."
