#!/usr/bin/env bash
# Verify a bootstrap release asset set before publication.
#
# Release assets are untrusted input: both detached signatures must verify
# against the maintained keyring bundle's active signer, the checksums and
# metadata must agree with the signed bytes, and the OCI manifest digest must
# match image-labels.json. Prints one JSON summary to stdout. Never extracts
# the archive, contacts a registry or modifies the assets.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

fail() {
  printf 'Release asset error: %s\n' "$*" >&2
  exit 1
}

usage() {
  echo 'Usage: verify-container-release-assets.sh --assets DIR --tag bootstrap-YYYYMMDD.n --keyring DIR' >&2
  exit 2
}

assets='' tag='' keyring=''
while (( $# )); do
  case "$1" in
    --assets) (( $# >= 2 )) || usage; assets="$2"; shift 2 ;;
    --tag) (( $# >= 2 )) || usage; tag="$2"; shift 2 ;;
    --keyring) (( $# >= 2 )) || usage; keyring="$2"; shift 2 ;;
    *) usage ;;
  esac
done
[[ -n "$assets" && -n "$tag" && -n "$keyring" ]] || usage

[[ "$tag" =~ ^bootstrap-([0-9]{8})\.([0-9]+)$ ]] || fail "invalid release tag: $tag"
version="base-${BASH_REMATCH[1]}"
version_tag="base-${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"

[[ -d "$assets" ]] || fail "asset directory does not exist: $assets"
assets="$(cd -- "$assets" && pwd)"
[[ -d "$keyring" ]] || fail "keyring directory does not exist: $keyring"
keyring="$(cd -- "$keyring" && pwd)"

archive_name=devario-bootstrap-x86_64.tar.zst
oci_name="devario-${version}.oci.tar"
required=(
  "$archive_name" "$archive_name.sig" "$archive_name.sha256"
  "$oci_name" "$oci_name.sig" "$oci_name.sha256"
  build-inputs.json repository-snapshot.json dependency-audit.json
  CONTAINER-INVENTORY.json isa.json root-digest.txt image-labels.json
)
for name in "${required[@]}"; do
  [[ -f "$assets/$name" && ! -L "$assets/$name" ]] || fail "missing release asset: $name"
done

# shellcheck source=lib/repository.sh
source "$script_dir/lib/repository.sh"
devario_validate_keyring_bundle "$keyring" devario-core production || exit 1
archive="$assets/$archive_name"
oci="$assets/$oci_name"
devario_gpgv_active_signature "$archive.sig" "$archive" || exit 1
devario_gpgv_active_signature "$oci.sig" "$oci" || exit 1

# The sidecars name bare files, so check them from inside the asset directory.
# Keep their OK lines off stdout, which carries only the JSON summary.
if ! (cd -- "$assets" && sha256sum -c --strict "$archive_name.sha256" "$oci_name.sha256" >&2); then
  fail 'checksum verification failed'
fi

labels="$assets/image-labels.json"
inputs="$assets/build-inputs.json"

tarball_field="$(jq -er '.tarball' "$labels")" || fail 'image-labels.json has no tarball name'
[[ "$tarball_field" == "$oci_name" ]] \
  || fail "image-labels.json tarball must be exactly $oci_name, not $tarball_field"
tarball_sha256="$(jq -er '.tarballSha256' "$labels")" || fail 'image-labels.json has no tarballSha256'
oci_sha256="$(sha256sum "$oci" | awk '{print $1}')"
[[ "$tarball_sha256" == "$oci_sha256" ]] \
  || fail 'image-labels.json tarballSha256 does not match the OCI tarball'
label_version="$(jq -er '.labels["org.opencontainers.image.version"]' "$labels")" \
  || fail 'image-labels.json has no image version label'
[[ "$label_version" == "$version" ]] \
  || fail "image version label $label_version does not match the release tag version $version"

inputs_version="$(jq -er '.version' "$inputs")" || fail 'build-inputs.json has no version'
[[ "$inputs_version" == "$version" ]] \
  || fail "build-inputs.json version $inputs_version does not match the release tag version $version"
jq -e '.schemaVersion == 1' "$inputs" >/dev/null || fail 'build-inputs.json schemaVersion must be 1'
jq -e '.sourceDateEpoch | type == "number"' "$inputs" >/dev/null \
  || fail 'build-inputs.json sourceDateEpoch must be a number'
epoch="$(jq -r '.sourceDateEpoch' "$inputs")"
if ! [[ "$epoch" =~ ^[0-9]{1,10}$ ]] || (( epoch < 1 || epoch > 4102444800 )); then
  fail "build-inputs.json sourceDateEpoch is outside the producer bounds: $epoch"
fi

manifest_digest="$(jq -er '.manifestDigest' "$labels")" || fail 'image-labels.json has no manifestDigest'
[[ "$manifest_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "invalid manifest digest: $manifest_digest"
inspect_digest="$(skopeo inspect --format '{{.Digest}}' "oci-archive:$oci")" \
  || fail 'skopeo cannot inspect the OCI tarball'
[[ "$inspect_digest" == "$manifest_digest" ]] \
  || fail "OCI manifest digest $inspect_digest does not match image-labels.json $manifest_digest"

root_digest="$(cat "$assets/root-digest.txt")"
[[ "$root_digest" =~ ^[0-9a-f]{64}$ ]] || fail 'root-digest.txt must contain exactly one sha256 digest'

jq -n \
  --arg version "$version" \
  --arg versionTag "$version_tag" \
  --arg archive "$archive" \
  --arg oci "$oci" \
  --arg manifestDigest "$manifest_digest" \
  --arg ociSha256 "$oci_sha256" \
  '{version: $version, versionTag: $versionTag, archive: $archive, oci: $oci,
    manifestDigest: $manifestDigest, ociSha256: $ociSha256}'
