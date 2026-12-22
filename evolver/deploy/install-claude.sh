#!/usr/bin/env bash
# Install or update the Claude Code CLI binary at /opt/evolver/claude on the VPS.
# Uses Anthropic's official installer under a throwaway HOME, then copies the binary out.
set -euo pipefail
HOST=${HOST:-ubuntu@54.37.204.161}
KEY=${KEY:-$HOME/.ssh/qoc_vps_ed25519}
ssh -i "$KEY" -o BatchMode=yes "$HOST" 'set -e
tmp=$(mktemp -d)
curl -fsSL https://claude.ai/install.sh | HOME=$tmp bash >/dev/null
sudo install -d -m 755 /opt/evolver
sudo install -m 755 "$(readlink -f "$tmp/.local/bin/claude")" /opt/evolver/claude
rm -rf "$tmp"
/opt/evolver/claude --version'
