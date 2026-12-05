#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_dir="$(cd -- "$script_dir/.." && pwd)"
repo_dir="${DEVARIO_PACKAGE_OUTPUT_DIR:-$project_dir/repo/core}"
repository_name=devario-core
keyring_dir="${DEVARIO_KEYRING_DIR:-$project_dir/packages/devario-keyring}"
signing_key="${DEVARIO_SIGNING_KEY:-}"
signing_home="${DEVARIO_GNUPGHOME:-$project_dir/.devario-signing}"
key_policy="${DEVARIO_KEY_POLICY:-development}"
release_build="${DEVARIO_RELEASE_BUILD:-0}"
package_work_dir="${DEVARIO_PACKAGE_WORK_DIR:-}"
source_output_dir="${DEVARIO_SOURCE_OUTPUT_DIR:-}"
prepare_dependencies_only="${DEVARIO_BUILDER_PREPARE:-0}"
expected_packager='ZoeyErinBauer <40698010+ZoeyErinBauer@users.noreply.github.com>'
package_order=(
  devario-filesystem
  devario-keyring
  devario-base
  devario-container-base
  devario-boot
  devario-system-integration
  ckbcomp
  calamares
)

usage() {
  cat <<'EOF'
Usage: ./scripts/build-packages.sh [package-directory ...]

Build every Devario package when no package directory is specified. Otherwise,
build only the requested package directories in the repository's canonical
order and refresh the repository database with all existing artifacts.

Package construction uses Shelly's native PKGBUILD builder (`shelly build`);
dependencies are resolved by Shelly before the build.

Release builds set DEVARIO_RELEASE_BUILD=1, use a production public-key bundle,
require the exact clean committed source tree, build the full package set into
fresh output/work directories, and emit corresponding source archives.
EOF
}

requested_packages=("$@")
declare -A known_package_directories=()
for package_name in "${package_order[@]}"; do
  known_package_directories["$package_name"]=1
done

declare -A requested_package_directories=()
for requested_package in "${requested_packages[@]}"; do
  case "$requested_package" in
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $requested_package" >&2
      usage >&2
      exit 2
      ;;
  esac
  # Accept both the canonical package name and the repository-relative
  # directory the nspawn builder forwards (`packages/<name>`).
  package_name="${requested_package#./}"
  package_name="${package_name%/}"
  if [[ "$package_name" == packages/* ]]; then
    package_name="${package_name#packages/}"
  fi
  if [[ -z "${known_package_directories[$package_name]:-}" ]]; then
    echo "Unknown package directory: $requested_package" >&2
    usage >&2
    exit 2
  fi
  requested_package_directories["$package_name"]=1
done

selected_package_order=()
if (( ${#requested_package_directories[@]} == 0 )); then
  selected_package_order=("${package_order[@]}")
else
  for package_name in "${package_order[@]}"; do
    if [[ -n "${requested_package_directories[$package_name]:-}" ]]; then
      selected_package_order+=("$package_name")
    fi
  done
fi

if [[ "$release_build" != 0 && "$release_build" != 1 ]]; then
  echo 'DEVARIO_RELEASE_BUILD must be 0 or 1.' >&2
  exit 2
fi
if [[ "$prepare_dependencies_only" != 0 && "$prepare_dependencies_only" != 1 ]]; then
  echo 'DEVARIO_BUILDER_PREPARE must be 0 or 1.' >&2
  exit 2
fi
if (( release_build )) && (( ${#requested_package_directories[@]} != 0 )); then
  echo 'A release package build must rebuild the complete canonical package set.' >&2
  exit 1
fi

# shellcheck source=lib/repository.sh
source "$script_dir/lib/repository.sh"
devario_validate_keyring_bundle "$keyring_dir" "$repository_name" "$key_policy"

if [[ -n "$signing_key" ]]; then
  export GNUPGHOME="$signing_home"
  devario_require_active_secret_signer "$signing_home" "$signing_key"
  signing_key="$DEVARIO_SIGNING_FINGERPRINT"
fi

if (( release_build )); then
  if [[ "$key_policy" != production ]]; then
    echo 'A release package build requires the production key policy.' >&2
    exit 1
  fi
  if (( ! prepare_dependencies_only )) && [[ -z "$signing_key" ]]; then
    echo 'An artifact-producing release package build requires the active signer.' >&2
    exit 1
  fi
  if (( ! prepare_dependencies_only )); then
    if [[ "${DEVARIO_CONTROLLED_NSPAWN:-0}" != 1 \
      || "${DEVARIO_INPUT_LOCK:-}" != /input/CORE-INPUT-LOCK.json ]]; then
      echo 'Native or unauthenticated release package construction is forbidden.' >&2
      exit 1
    fi
    DEVARIO_KEYRING_DIR="$keyring_dir" DEVARIO_REPOSITORY_NAME="$repository_name" \
      "$script_dir/verify-controlled-builder.sh"
  fi
  if [[ "${DEVARIO_VERIFIED_SOURCE:-0}" != 1 ]]; then
    "$script_dir/verify-repository-boundary.sh" --repository "$project_dir"
  fi
  if [[ "${DEVARIO_VERIFIED_SOURCE:-0}" == 1 ]]; then
    "$script_dir/reject-secret-material.py" --tree "$project_dir"
  else
    "$script_dir/reject-secret-material.py" --git-tracked "$project_dir"
  fi
  expected_epoch="${DEVARIO_CORE_SOURCE_DATE_EPOCH:-}"
  if [[ -z "$expected_epoch" ]]; then
    expected_epoch="$(git -C "$project_dir" show -s --format=%ct HEAD 2>/dev/null || true)"
  fi
  if [[ ! "$expected_epoch" =~ ^[0-9]+$ \
    || "${SOURCE_DATE_EPOCH:-}" != "$expected_epoch" ]]; then
    echo 'Release SOURCE_DATE_EPOCH must equal the verified core commit timestamp.' >&2
    exit 1
  fi
fi

if (( EUID == 0 )); then
  echo "Build packages as a regular user; Shelly will request privilege for dependencies." >&2
  exit 1
fi

# shellcheck source=lib/python-env.sh
source "$script_dir/lib/python-env.sh"
devario_use_validation_python

for command_name in awk bsdtar find gpg gpgv python3 shelly sort tar zstd; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    echo "Missing required command: $command_name" >&2
    exit 1
  fi
done

if ! shelly build --help >/dev/null 2>&1; then
  echo "The installed Shelly does not provide the native PKGBUILD builder." >&2
  exit 1
fi

if [[ -z "$package_work_dir" ]]; then
  package_work_dir="$(mktemp -d /tmp/devario-package-build.XXXXXX)"
  cleanup_package_work=1
else
  package_work_dir="$(realpath -m -- "$package_work_dir")"
  cleanup_package_work=0
  if [[ -e "$package_work_dir" ]] \
    && [[ -n "$(find "$package_work_dir" -mindepth 1 -print -quit)" ]]; then
    echo "Package work directory must be fresh and empty: $package_work_dir" >&2
    exit 1
  fi
  install -d -m 0755 "$package_work_dir"
fi
cleanup() {
  if (( cleanup_package_work )); then
    rm -rf -- "$package_work_dir"
  fi
}
trap cleanup EXIT
package_artifact_dir="$package_work_dir/artifacts"
package_source_dir="$package_work_dir/sources"
package_build_dir="$package_work_dir/build"
package_log_dir="$package_work_dir/logs"
build_config_home="$package_work_dir/config"
install -d -m 0755 \
  "$package_artifact_dir" "$package_source_dir" "$package_build_dir" "$package_log_dir" \
  "$build_config_home/shelly" \
  "$package_work_dir/xdg-cache" "$package_work_dir/xdg-data" "$package_work_dir/xdg-state"

if (( release_build )); then
  if [[ -e "$repo_dir" ]] && [[ -n "$(find "$repo_dir" -mindepth 1 -print -quit)" ]]; then
    echo "Release repository output must be fresh and empty: $repo_dir" >&2
    exit 1
  fi
  [[ -n "$source_output_dir" ]] || source_output_dir="$(dirname -- "$repo_dir")/sources"
  if [[ -e "$source_output_dir" ]] \
    && [[ -n "$(find "$source_output_dir" -mindepth 1 -print -quit)" ]]; then
    echo "Release source output must be fresh and empty: $source_output_dir" >&2
    exit 1
  fi
  install -d -m 0755 "$source_output_dir"
fi

die() {
  echo "$*" >&2
  exit 1
}

# The build policy is a private configuration layer for this build, so host or
# administrator fragments cannot raise the generated package ISA. Values mirror
# the retired build fragment: original x86-64 baseline, distro hardening, and
# the required packager identity recorded in .PKGINFO/.BUILDINFO.
write_build_config() {
  local sign_value=false sign_key_line=''
  if [[ -n "$signing_key" ]]; then
    sign_value=true
    sign_key_line="sign_key = \"$signing_key\""
  fi
  cat > "$build_config_home/shelly/shellybuild.conf" <<EOF
[build]
carch = "x86_64"
chost = "x86_64-pc-linux-gnu"
cflags = ["-march=x86-64", "-mtune=generic", "-O2", "-pipe", "-fno-plt", "-fexceptions", "-Wp,-D_FORTIFY_SOURCE=3", "-Wformat", "-Werror=format-security", "-fstack-clash-protection", "-fcf-protection"]
cxxflags = ["-march=x86-64", "-mtune=generic", "-O2", "-pipe", "-fno-plt", "-fexceptions", "-Wp,-D_FORTIFY_SOURCE=3", "-Wformat", "-Werror=format-security", "-fstack-clash-protection", "-fcf-protection", "-Wp,-D_GLIBCXX_ASSERTIONS"]
ldflags = ["-Wl,-O1,--sort-common,--as-needed,-z,relro,-z,now"]
ccache = false
distcc = false

[build.env]
RUSTFLAGS = "-C target-cpu=x86-64 -C opt-level=2"
GOAMD64 = "v1"

[package]
packager = "$expected_packager"
extension = ".pkg.tar.zst"
options = ["strip", "docs", "emptydirs", "zipman", "purge"]
sign = $sign_value
$sign_key_line

[destinations]
build = "$package_build_dir"
sources = "$package_source_dir"
packages = "$package_artifact_dir"
logs = "$package_log_dir"
EOF
}

# Evaluate a PKGBUILD the way the native builder does, without a package
# manager. The recipe is trusted repository content already covered by the
# source-boundary and secret-material gates above.
package_metadata() {
  local package_dir="$1"
  (
    cd -- "$package_dir"
    CARCH=x86_64 CHOST=x86_64-pc-linux-gnu SHELL=/usr/bin/bash \
      bash --noprofile --norc -euo pipefail -c '
        source ./PKGBUILD
        printf "pkgbase=%s\n" "${pkgbase:-${pkgname[0]}}"
        for name in "${pkgname[@]}"; do printf "pkgname=%s\n" "$name"; done
        for dependency in "${depends[@]}" "${makedepends[@]}" "${checkdepends[@]}"; do
          [[ -n "$dependency" ]] && printf "dependency=%s\n" "$dependency"
        done
        for source in "${source[@]}"; do
          [[ -n "$source" ]] && printf "source=%s\n" "$source"
        done
        exit 0
      '
  )
}

metadata_field() {
  local metadata="$1" field="$2"
  awk -F '=' -v key="$field" '$1 == key { sub(/^[^=]*=/, ""); print; exit }' <<< "$metadata"
}

declare -A local_package_names=()
for package_name in "${selected_package_order[@]}"; do
  package_dir="$project_dir/packages/$package_name"
  if [[ ! -f "$package_dir/PKGBUILD" ]]; then
    echo "Missing package recipe: $package_dir/PKGBUILD" >&2
    exit 1
  fi
  package_metadata_text="$(package_metadata "$package_dir")" \
    || die "Could not evaluate the PKGBUILD metadata for $package_name."
  while IFS= read -r local_package_name; do
    [[ -n "$local_package_name" ]] || continue
    local_package_names["$local_package_name"]=1
  done < <(awk -F '=' '$1 == "pkgname" { print $2 }' <<< "$package_metadata_text")
done

reported_dependencies=()
while IFS= read -r dependency; do
  [[ -n "$dependency" ]] || continue
  dependency_name="${dependency%%[<>=]*}"
  if [[ -n "${local_package_names[$dependency_name]:-}" ]]; then
    continue
  fi
  reported_dependencies+=("$dependency")
done < <(
  for package_name in "${selected_package_order[@]}"; do
    package_metadata "$project_dir/packages/$package_name" \
      | awk -F '=' '$1 == "dependency" { print $2 }'
  done | sort -u
)

# The compiler, make, binutils and the rest of the implicit build toolchain are
# not repeated in every recipe. No repository publishes the full build-toolchain metapackage; devario-devel
# is the Devario meta that provides that subset.
build_dependencies=('devario-devel')
build_dependencies+=("${reported_dependencies[@]}")

echo "Synchronizing repositories through Shelly..."
shelly sync standard --no-confirm
echo "Installing package build dependencies through Shelly..."
shelly install standard --no-confirm "${build_dependencies[@]}"

if (( prepare_dependencies_only )); then
  echo 'Builder dependency preparation completed without producing artifacts.'
  exit 0
fi

write_build_config

mkdir -p "$repo_dir"

printf 'Building package directories:'
printf ' %s' "${selected_package_order[@]}"
printf '\n'

for package_name in "${selected_package_order[@]}"; do
  package_dir="$project_dir/packages/$package_name"
  package_metadata_text="$(package_metadata "$package_dir")" \
    || die "Could not evaluate the PKGBUILD metadata for $package_name."
  package_base="$(metadata_field "$package_metadata_text" pkgbase)"
  [[ -n "$package_base" ]] || die "Could not determine the package base for $package_name."

  # Every recipe builds into its own fresh directory, so a forced rebuild can
  # never reuse an archive or signature from a previous run.
  artifact_dir="$package_artifact_dir/$package_name"
  install -d -m 0755 "$artifact_dir"

  build_args=(--reviewed --check --no-confirm --package-destination "$artifact_dir")
  if [[ -n "$signing_key" ]]; then
    build_args+=(--sign --key "$signing_key")
  else
    build_args+=(--nosign)
  fi

  echo "Building $package_name with shelly build..."
  (
    cd -- "$package_dir"
    XDG_CONFIG_HOME="$build_config_home" \
      XDG_CACHE_HOME="$package_work_dir/xdg-cache" \
      XDG_DATA_HOME="$package_work_dir/xdg-data" \
      XDG_STATE_HOME="$package_work_dir/xdg-state" \
      TZ=UTC \
      shelly build "${build_args[@]}" ./PKGBUILD
  )

  mapfile -t artifacts < <(
    find "$artifact_dir" -maxdepth 1 -type f -name '*.pkg.tar.zst' -print | sort
  )
  if (( ${#artifacts[@]} == 0 )); then
    echo "$package_name built successfully, but no package artifact was produced." >&2
    exit 1
  fi

  declare -A built_artifact_basenames=()
  declare -A artifact_package_names=()
  for artifact in "${artifacts[@]}"; do
    # Drain both metadata streams: exiting awk at the first match can leave
    # bsdtar writing a large .BUILDINFO into a closed pipe, and pipefail would
    # then reject a successfully built package.
    artifact_packager="$(bsdtar -xOf "$artifact" .PKGINFO | awk -F ' = ' '$1 == "packager" {print $2}')"
    buildinfo_packager="$(bsdtar -xOf "$artifact" .BUILDINFO | awk -F ' = ' '$1 == "packager" {print $2}')"
    if [[ "$artifact_packager" != "$expected_packager" || "$buildinfo_packager" != "$expected_packager" ]]; then
      echo "Package attribution differs from the required ZoeyErinBauer identity: $artifact" >&2
      exit 1
    fi
    artifact_basename="$(basename -- "$artifact")"
    built_artifact_basenames["$artifact_basename"]=1
    artifact_pkgname="$(
      bsdtar -xOf "$artifact" .PKGINFO \
        | awk -F ' = ' '$1 == "pkgname" { print $2; exit }'
    )"
    if [[ -z "$artifact_pkgname" ]]; then
      echo "Could not determine the package name for $artifact" >&2
      exit 1
    fi
    artifact_package_names["$artifact_pkgname"]=1
  done

  if (( release_build )); then
    # Corresponding-source archive from the same evaluated inputs: PKGBUILD,
    # .SRCINFO and every local source file. Remote sources stay referenced by
    # URL in the PKGBUILD, matching the source-tarball shape the lane emitted
    # before the native builder.
    source_stage="$package_work_dir/source-stage/$package_name"
    install -d -m 0755 "$source_stage"
    cp -- "$package_dir/PKGBUILD" "$source_stage/PKGBUILD"
    (
      cd -- "$package_dir"
      XDG_CONFIG_HOME="$build_config_home" \
        XDG_CACHE_HOME="$package_work_dir/xdg-cache" \
        XDG_DATA_HOME="$package_work_dir/xdg-data" \
        XDG_STATE_HOME="$package_work_dir/xdg-state" \
        TZ=UTC \
        shelly build --makesrcinfo ./PKGBUILD
    ) > "$source_stage/.SRCINFO"
    while IFS= read -r source_entry; do
      [[ -n "$source_entry" ]] || continue
      if [[ "$source_entry" == *::* ]]; then
        source_name="${source_entry%%::*}"
      elif [[ "$source_entry" == *://* ]]; then
        source_name=""
      else
        source_name="$source_entry"
      fi
      [[ -n "$source_name" ]] || continue
      if [[ -e "$package_dir/$source_name" ]]; then
        cp -a -- "$package_dir/$source_name" "$source_stage/$source_name"
      fi
    done < <(awk -F '=' '$1 == "source" { print $2 }' <<< "$package_metadata_text")
    package_version="$(bsdtar -xOf "${artifacts[0]}" .PKGINFO | awk -F ' = ' '$1 == "pkgver" {print $2; exit}')"
    package_release="$(bsdtar -xOf "${artifacts[0]}" .PKGINFO | awk -F ' = ' '$1 == "pkgrel" {print $2; exit}')"
    if [[ -z "$package_version" || -z "$package_release" ]]; then
      die "Could not read pkgver/pkgrel from the $package_name artifact."
    fi
    source_destination="$source_output_dir/$package_base-$package_version-$package_release.src.tar.zst"
    tar --numeric-owner --owner=0 --group=0 --sort=name \
      --pax-option=delete=atime,delete=ctime \
      --mtime="@${SOURCE_DATE_EPOCH:?release builds require SOURCE_DATE_EPOCH}" \
      -C "$source_stage" -cf - . \
      | zstd --long -19 -T1 -q -o "$source_destination" -
    chmod 0444 "$source_destination"
    GNUPGHOME="$signing_home" gpg --batch --yes --detach-sign \
      --local-user "$signing_key" --output "$source_destination.sig" "$source_destination"
    chmod 0444 "$source_destination.sig"
    devario_gpgv_active_signature "$source_destination.sig" "$source_destination"
  fi

  # Keep only the just-built version of every output package. shelly repo-db add
  # updates database entries but intentionally leaves superseded archives on
  # disk; those stale files make the release directory ambiguous and can be
  # selected accidentally by later glob-based tooling.
  shopt -s nullglob
  for artifact_pkgname in "${!artifact_package_names[@]}"; do
    repository_artifacts=(
      "$repo_dir/${artifact_pkgname}-"*.pkg.tar.zst
      "$repo_dir/${artifact_pkgname}-"*.pkg.tar.zst.sig
    )
    for repository_artifact in "${repository_artifacts[@]}"; do
      repository_basename="$(basename -- "$repository_artifact")"
      unsigned_basename="${repository_basename%.sig}"
      if [[ -z "${built_artifact_basenames[$unsigned_basename]:-}" ]]; then
        rm -f -- "$repository_artifact"
      fi
    done
  done
  shopt -u nullglob

  for artifact in "${artifacts[@]}"; do
    install -Dm644 "$artifact" "$repo_dir/$(basename -- "$artifact")"
    if [[ -n "$signing_key" ]]; then
      if [[ ! -f "$artifact.sig" ]]; then
        echo "Expected package signature is missing: $artifact.sig" >&2
        exit 1
      fi
      install -Dm644 "$artifact.sig" "$repo_dir/$(basename -- "$artifact").sig"
    else
      # Optional signature checking still rejects an invalid signature when
      # one is present, so never retain a signature from an older build.
      rm -f -- "$repo_dir/$(basename -- "$artifact").sig"
    fi
  done
done

shopt -s nullglob
repo_packages=("$repo_dir"/*.pkg.tar.zst)
if (( ${#repo_packages[@]} == 0 )); then
  echo "No package artifacts are available for the Devario repository." >&2
  exit 1
fi

# shelly repo-db must never reuse a signature for the previous database
# contents, and its lock file is build state, not repository output.
rm -f -- \
  "$repo_dir/$repository_name.db.tar.zst.sig" \
  "$repo_dir/$repository_name.db.sig" \
  "$repo_dir/$repository_name.files.tar.zst.sig" \
  "$repo_dir/$repository_name.files.sig" \
  "$repo_dir/$repository_name.db.tar.zst.lock" \
  "$repo_dir/$repository_name.files.tar.zst.lock"
repo_args=(--no-confirm)
if [[ -n "$signing_key" ]]; then
  repo_args+=(--sign --key "$signing_key")
fi
shelly repo-db add "${repo_args[@]}" \
  "$repo_dir/$repository_name.db.tar.zst" "${repo_packages[@]}"
rm -f -- \
  "$repo_dir/$repository_name.db.tar.zst.lock" \
  "$repo_dir/$repository_name.files.tar.zst.lock" \
  "$repo_dir/$repository_name.db.tar.zst.old" \
  "$repo_dir/$repository_name.db.tar.zst.old.sig" \
  "$repo_dir/$repository_name.files.tar.zst.old" \
  "$repo_dir/$repository_name.files.tar.zst.old.sig"
core_package_policy=strict
if (( ! release_build )) && [[ -z "$signing_key" ]]; then core_package_policy=local-installer; fi
devario_verify_repository "$repo_dir" "$repository_name" "$keyring_dir" "$key_policy" "$core_package_policy"
echo "Local repository is ready at $repo_dir"