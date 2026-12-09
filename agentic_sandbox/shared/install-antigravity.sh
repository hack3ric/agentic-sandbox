#!/bin/sh
set -eu

installer=$(mktemp)
trap 'rm -f "$installer"' EXIT
curl --proto '=https' --tlsv1.2 -fsSL \
    -o "$installer" https://antigravity.google/cli/install.sh
bash "$installer" --dir /usr/local/bin
