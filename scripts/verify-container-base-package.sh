#!/usr/bin/env bash
# Gate the packaged container base set before an image build resolves against it.
#
# The upstream recipe test stages package() in a scratch directory, so the
# archive that reaches devario-core is never inspected there. This gate checks
# the published shape instead: the payload and configuration overrides
# docs/CONTAINERS.md promises, the dependency order the resolver depends on,
# and byte equality with the recipe copy the image build is written against.
set -euo pipefail
if (( $# < 1 || $# > 2 )); then
  echo 'Usage: verify-container-base-package.sh CONTAINER_BASE_ARCHIVE [RECIPE_DIRECTORY]' >&2
  exit 2
fi
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
archive="$1"
recipe_dir="${2:-$script_dir/../packages/devario-container-base}"
sockets_wants=usr/lib/systemd/system/sockets.target.wants
socket_units=(dirmngr gpg-agent gpg-agent-browser gpg-agent-extra gpg-agent-ssh keyboxd)

fail() {
  printf '%s\n' "$(basename -- "$archive"): $*" >&2
  exit 1
}

[[ -f "$recipe_dir/PKGBUILD" ]] || fail "missing recipe: $recipe_dir/PKGBUILD"
pkginfo="$(bsdtar -xOf "$archive" .PKGINFO)" || fail 'cannot read .PKGINFO'

[[ "$(awk -F ' = ' '$1 == "pkgname" { print $2; exit }' <<< "$pkginfo")" == devario-container-base ]] \
  || fail 'pkgname is not devario-container-base'
[[ "$(awk -F ' = ' '$1 == "arch" { print $2; exit }' <<< "$pkginfo")" == any ]] \
  || fail 'the set must stay arch=any so an image build resolves it for every target'
grep -Fxq 'backup = etc/shelly.conf' <<< "$pkginfo" \
  || fail 'must preserve administrator Shelly configuration through backup=etc/shelly.conf'
if grep -Eq '^(provides|conflicts|replaces) = ' <<< "$pkginfo"; then
  fail 'must not claim provides/conflicts/replaces; devario-base already owns base'
fi
if grep -Eq '^depend = (base|devario-base|filesystem)([<>=]|$)' <<< "$pkginfo"; then
  fail 'must not pull base, devario-base or filesystem into the container set'
fi

mapfile -t recipe_depends < <(
  cd "$recipe_dir" && bash -c 'source ./PKGBUILD; printf "%s\n" "${depends[@]}"'
)
mapfile -t packaged_depends < <(awk -F ' = ' '$1 == "depend" { print $2 }' <<< "$pkginfo")
(( ${#recipe_depends[@]} )) || fail "the recipe declares no depends: $recipe_dir/PKGBUILD"
(( ${#recipe_depends[@]} == ${#packaged_depends[@]} )) \
  || fail "declares ${#packaged_depends[@]} dependencies, but the recipe declares ${#recipe_depends[@]}"
for index in "${!recipe_depends[@]}"; do
  [[ "${recipe_depends[$index]}" == "${packaged_depends[$index]}" ]] \
    || fail "dependency $((index + 1)) is ${packaged_depends[$index]}, but the recipe declares ${recipe_depends[$index]}; devario-filesystem has to resolve first"
done

stage="$(mktemp -d /tmp/devario-container-base.XXXXXX)"
trap 'rm -rf -- "$stage"' EXIT
bsdtar --no-same-owner --no-same-permissions -xf "$archive" -C "$stage"

# The set also carries devario-base's /usr/lib/sysusers.d/alpm.conf, which came
# with the ALPM backend's packaging (a download user beside the same
# DownloadUser setting), and it is not in this list: RLPM takes its download
# sandbox user from DownloadUser (sandbox_user) and this config sets none, so no
# lookup ever reaches the alpm user.
for path in \
  etc/shelly.conf \
  etc/shelly.d/gnupg \
  etc/shelly.d/hooks \
  usr/bin/devario-container-entrypoint \
  usr/share/rlpm/hooks \
  var/cache/shelly/pkg \
  var/lib/shelly; do
  [[ -e "$stage/$path" ]] || fail "lacks $path"
done

[[ -x "$stage/usr/bin/devario-container-entrypoint" ]] \
  || fail 'usr/bin/devario-container-entrypoint is not executable'

for unit in "${socket_units[@]}"; do
  link="$stage/$sockets_wants/${unit}@etc-shelly.d-gnupg.socket"
  [[ -L "$link" ]] || fail "lacks $sockets_wants/${unit}@etc-shelly.d-gnupg.socket"
  [[ "$(readlink -- "$link")" == "../${unit}@.socket" ]] \
    || fail "${unit}@etc-shelly.d-gnupg.socket points at $(readlink -- "$link"), not ../${unit}@.socket"
done

grep -Eq '^[[:space:]]*DisableSandboxNetwork[[:space:]]*$' "$stage/etc/shelly.conf" \
  || fail 'etc/shelly.conf must set DisableSandboxNetwork; the RLPM hook worker would abort without it'
if grep -Eq '^[[:space:]]*DownloadUser[[:space:]]*=' "$stage/etc/shelly.conf"; then
  fail 'etc/shelly.conf must not set DownloadUser; nothing in this set creates that user'
fi

cmp -s "$stage/etc/shelly.conf" "$recipe_dir/shelly.conf" \
  || fail 'etc/shelly.conf differs from the recipe copy the image build is written against'
cmp -s "$stage/usr/bin/devario-container-entrypoint" "$recipe_dir/devario-container-entrypoint" \
  || fail 'usr/bin/devario-container-entrypoint differs from the recipe copy the image build is written against'