#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Gate the assembled ISO root at the advertised x86-64 baseline. The builder
# has already written the image when this runs, so a failing root must not
# leave a publishable ISO behind.
set -euo pipefail

(( $# == 2 )) || { echo 'Usage: verify-image-isa.sh WORK_DIR OUTPUT_DIR' >&2; exit 64; }
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
work_dir="$1"
output_dir="$2"
root="$work_dir/image/root"

[[ -d "$root" ]] || { echo "Assembled image root is missing: $root" >&2; exit 1; }

if ! python3 "$script_dir/verify-root-isa.py" "$root" \
    --max-level 3 --json "$output_dir/IMAGE-ISA.json"; then
  find "$output_dir" -maxdepth 1 -type f -name '*.iso' -delete
  echo 'Assembled root exceeds the advertised x86-64-v3 baseline; removed the unverified ISO.' >&2
  exit 1
fi
