#!/usr/bin/env bash
# Decrypt only to a new file, never to a disk device.
set -euo pipefail
umask 077
[[ $# == 4 ]] || { echo "Usage: bash unpack.sh IMAGE.enc KEY TRUSTED_SHA256_FILE NEW.img" >&2; exit 2; }
archive=$1 key=$2 digest=$3 out=$4
[[ -f $archive && -s $key && -s $digest && ! -e $out && ! -L $out ]] || exit 2
read -r expected _ < "$digest"
[[ $expected =~ ^[0-9a-fA-F]{64}$ ]] || exit 2
hash=$(sha256sum < "$archive")
[[ ${hash%% *} == "${expected,,}" ]] || { echo 'SHA-256 mismatch' >&2; exit 1; }
tmp=$(mktemp -- "$out.partial.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
openssl enc -d -aes-256-cbc -md sha256 -pbkdf2 -iter 300000 -in "$archive" -pass "file:$key" |
  gzip -dc > "$tmp"
python3 - "$tmp" <<'PY'
import os, struct, sys
with open(sys.argv[1], 'rb') as f:
    mbr = f.read(512)
    if mbr[510:] != b'\x55\xaa':
        sys.exit('Not a Pi MBR image')
    start, size = struct.unpack_from('<II', mbr, 470)
    if not start or not size or (start + size)*512 > os.fstat(f.fileno()).st_size:
        sys.exit('Truncated partition')
    f.seek(start*512 + 1080)
    if f.read(2) != b'\x53\xef':
        sys.exit('No ext4 root signature')
PY
ln -T -- "$tmp" "$out"
echo "Verified image: $out"
