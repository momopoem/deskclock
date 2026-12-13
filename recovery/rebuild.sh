#!/usr/bin/env bash
# Run as the original desktop user on a fresh Raspberry Pi OS installation.
set -euo pipefail
umask 077
die() { echo "$*" >&2; exit 1; }
[[ $# == 2 && ( $1 == --check || $1 == --install ) ]] || die 'Usage: bash rebuild.sh --check|--install OLD_HOME'
[[ $EUID != 0 && $HOME == /home/"$(id -un)" ]] || die 'Use the desktop account, not root'
old=$(realpath -e -- "$2")
[[ $old != "$HOME" && ${old##*/} == "$(id -un)" ]] || die 'Use a separate backup for the same user'
here=$(cd -- "$(dirname -- "$0")" && pwd)
dst=$HOME/deskclock
unit=.config/systemd/user/deskclock.service
files=(deskclock/switchbot.env "$unit" .config/deskclock/state.json)
dirs=(.local/share/deskclock/face/models .local/share/deskclock/face/dataset)
for f in "${files[@]}" deskclock/run-clock.sh deskclock/app/clock.py; do
  [[ -s "$old/$f" && -r "$old/$f" && ! -L "$old/$f" ]] || die "Missing or unsafe: $f"
done
for d in "${dirs[@]}"; do [[ -d "$old/$d" ]] || die "Missing $d"; done
for d in deskclock .config/deskclock "$unit" .local/share/deskclock; do
  [[ ! -e "$HOME/$d" && ! -L "$HOME/$d" ]] || die "Destination exists: $d"
done
[[ $(uname -m) == aarch64 && -e /dev/i2c-1 ]] || die 'Requires 64-bit Pi OS and I2C'
python3 -c 'import sys;sys.exit(sys.version_info[:2] != (3,13))' || die 'Requires Python 3.13'
for c in git systemctl flock; do command -v "$c" >/dev/null || die "Missing $c"; done
git -C "$old/deskclock" rev-parse --verify HEAD
echo 'Preflight passed. Review restored service, TV paths and credentials before enabling.'
[[ $1 == --install ]] || exit 0
# Use the exact Git revision stored in the image. Do not copy the old venv or logs.
git clone --no-local --no-checkout -- "$old/deskclock" "$dst"
git -C "$dst" checkout --detach "$(git -C "$old/deskclock" rev-parse HEAD)"
git -C "$dst" remote remove origin
python3 -m venv "$dst/venv"
py=$dst/venv/bin/python
"$py" -m pip install -r "$here/requirements-pi5.txt"
"$py" -m pip check
"$py" -c 'import cv2, pygame, requests, numpy, smbus2, holidays, jpholiday, gpiod, androidtvremote2; cv2.face.LBPHFaceRecognizer_create()'
for f in "${files[@]}"; do install -Dm600 -- "$old/$f" "$HOME/$f"; done
if [[ -d "$old/.config/deskclock/tv" ]]; then dirs+=(.config/deskclock/tv); fi
for d in "${dirs[@]}"; do
  mkdir -p -- "$HOME/$d"
  cp -R --no-dereference -- "$old/$d/." "$HOME/$d/"
done
chmod +x "$dst/run-clock.sh"
systemctl --user daemon-reload
echo 'Installed, not started. Review unit and TV paths. Then run:'
echo 'systemctl --user enable --now deskclock.service'
