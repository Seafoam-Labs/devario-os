#!/usr/bin/env bash
# Offline fixture tests for scripts/verify-container-release-assets.sh.
#
# The keyring bundle and gpg are real so keyring validation runs; gpgv and
# skopeo are PATH mocks so no signature material or OCI layout is needed.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_dir="$(cd -- "$script_dir/.." && pwd)"
test_root="$(mktemp -d /tmp/devario-release-assets.XXXXXX)"
cleanup() { rm -rf -- "$test_root"; }
trap cleanup EXIT
fail() { echo "Release asset verifier test failed: $*" >&2; exit 1; }

verifier="$project_dir/scripts/verify-container-release-assets.sh"
keyring="$project_dir/packages/devario-keyring"
active="$(cat "$keyring/active-signer")"
tag=bootstrap-20261127.1
version=base-20261127
archive_name=devario-bootstrap-x86_64.tar.zst
oci_name="devario-${version}.oci.tar"
manifest_digest="sha256:$(printf '%064d' 0 | tr '0' 'a')"
other_digest="sha256:$(printf '%064d' 0 | tr '0' 'b')"
retired="$(printf '%040d' 0 | tr '0' 'B')"
assets="$test_root/assets"

mkdir -p "$test_root/bin"
cat > "$test_root/bin/gpgv" <<EOF
#!/usr/bin/env bash
if [[ "\${MOCK_GPGV_FAIL:-0}" == 1 ]]; then
  echo 'gpgv: mock failure' >&2
  exit 1
fi
printf '[GNUPG:] VALIDSIG %s 2026-11-27 1795737600 0 4 0 22 8 00 %s\n' \\
  '$active' "\${MOCK_PRIMARY_FINGERPRINT:-$active}"
EOF
cat > "$test_root/bin/skopeo" <<EOF
#!/usr/bin/env bash
[[ "\$1" == inspect ]] || { echo "unexpected skopeo invocation: \$*" >&2; exit 1; }
printf '%s\n' "\${MOCK_SKOPEO_DIGEST:-$manifest_digest}"
EOF
chmod 0755 "$test_root/bin/gpgv" "$test_root/bin/skopeo"

build_fixture() {
  rm -rf -- "$assets"
  mkdir -p "$assets"
  printf 'archive fixture\n' > "$assets/$archive_name"
  printf 'oci fixture\n' > "$assets/$oci_name"
  printf 'signature fixture\n' > "$assets/$archive_name.sig"
  printf 'signature fixture\n' > "$assets/$oci_name.sig"
  (cd -- "$assets" \
    && sha256sum "$archive_name" > "$archive_name.sha256" \
    && sha256sum "$oci_name" > "$oci_name.sha256")
  local oci_sha256
  oci_sha256="$(sha256sum "$assets/$oci_name" | awk '{print $1}')"
  jq -n --arg tarball "$oci_name" --arg sha "$oci_sha256" \
    --arg digest "$manifest_digest" --arg version "$version" \
    '{tarball: $tarball, tarballSha256: $sha, imageId: "sha256:fixture",
      manifestDigest: $digest,
      labels: {"org.opencontainers.image.version": $version}}' \
    > "$assets/image-labels.json"
  jq -n --arg version "$version" \
    '{schemaVersion: 1, version: $version, sourceDateEpoch: 1795737600}' \
    > "$assets/build-inputs.json"
  printf '{}\n' > "$assets/repository-snapshot.json"
  printf '{}\n' > "$assets/dependency-audit.json"
  printf '{}\n' > "$assets/CONTAINER-INVENTORY.json"
  printf '{}\n' > "$assets/isa.json"
  printf '%s\n' "$(printf '%064d' 0 | tr '0' 'c')" > "$assets/root-digest.txt"
}

run_verifier() {
  PATH="$test_root/bin:$PATH" "$verifier" \
    --assets "$assets" --tag "${1:-$tag}" --keyring "$keyring"
}

expect_rejection() {
  local label="$1"
  if run_verifier "${2:-$tag}" > "$test_root/out.json" 2> "$test_root/err.log"; then
    fail "$label was accepted"
  fi
  [[ -s "$test_root/err.log" ]] || fail "$label rejection produced no diagnostic"
}

build_fixture
if ! run_verifier > "$test_root/out.json" 2> "$test_root/err.log"; then
  cat "$test_root/err.log" >&2
  fail 'the fixture release did not verify'
fi
(( $(jq -s 'length' "$test_root/out.json") == 1 )) \
  || fail 'the verifier must print exactly one JSON document to stdout'
jq -e --arg version "$version" --arg versionTag base-20261127.1 \
  --arg archive "$assets/$archive_name" --arg oci "$assets/$oci_name" \
  --arg digest "$manifest_digest" \
  '.version == $version and .versionTag == $versionTag and .archive == $archive
   and .oci == $oci and .manifestDigest == $digest
   and (.ociSha256 | test("^[0-9a-f]{64}$"))' \
  "$test_root/out.json" >/dev/null || fail 'the verifier JSON summary is wrong'

build_fixture
rm -- "$assets/$oci_name.sig"
expect_rejection 'a missing OCI signature'

build_fixture
rm -- "$assets/image-labels.json"
expect_rejection 'a missing image-labels.json'

build_fixture
printf 'tampered\n' >> "$assets/$archive_name"
expect_rejection 'an archive changed after its checksum'

build_fixture
printf 'tampered\n' >> "$assets/$oci_name"
expect_rejection 'an OCI tarball changed after its checksum'

build_fixture
jq '.tarball = "sub/" + .tarball' "$assets/image-labels.json" > "$test_root/labels.json"
mv -- "$test_root/labels.json" "$assets/image-labels.json"
expect_rejection 'a tarball name with a path component'

build_fixture
jq --arg sha "$(printf '%064d' 0)" '.tarballSha256 = $sha' "$assets/image-labels.json" \
  > "$test_root/labels.json"
mv -- "$test_root/labels.json" "$assets/image-labels.json"
expect_rejection 'a tarballSha256 mismatch'

build_fixture
jq '.version = "base-20261128"' "$assets/build-inputs.json" > "$test_root/inputs.json"
mv -- "$test_root/inputs.json" "$assets/build-inputs.json"
expect_rejection 'a build-inputs.json version mismatch'

build_fixture
jq '.manifestDigest = "sha256:short"' "$assets/image-labels.json" > "$test_root/labels.json"
mv -- "$test_root/labels.json" "$assets/image-labels.json"
expect_rejection 'a malformed manifestDigest'

build_fixture
printf 'not-a-digest\n' > "$assets/root-digest.txt"
expect_rejection 'a malformed root-digest.txt'

build_fixture
expect_rejection 'an invalid release tag' 'bootstrap-2026-11-27.1'

build_fixture
export MOCK_GPGV_FAIL=1
expect_rejection 'a failing gpgv'
unset MOCK_GPGV_FAIL

build_fixture
export MOCK_PRIMARY_FINGERPRINT="$retired"
expect_rejection 'a non-active primary fingerprint'
grep -Fq 'not signed by active-signer' "$test_root/err.log" \
  || fail 'the retired-signer rejection did not identify the active-signer mismatch'
unset MOCK_PRIMARY_FINGERPRINT

build_fixture
export MOCK_SKOPEO_DIGEST="$other_digest"
expect_rejection 'a skopeo digest that differs from image-labels.json'
unset MOCK_SKOPEO_DIGEST

echo 'Container release asset verifier tests passed.'
