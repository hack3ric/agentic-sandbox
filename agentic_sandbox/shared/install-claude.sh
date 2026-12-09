#!/bin/sh
set -eu

installer=$(mktemp)
trap 'rm -f "$installer"' EXIT
curl --proto '=https' --tlsv1.2 -fsSL \
    -o "$installer" https://claude.ai/install.sh
bash "$installer" latest
ln -sfnT /root/.local/bin/claude /usr/local/bin/claude
