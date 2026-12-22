#!/usr/bin/env bash
# Copy evolver to /srv/evolver on the VPS and (re)start the service.
# Prerequisites, once: setup-searxng.sh, install-claude.sh; then set-admin-password.sh for the admin pages.
set -euo pipefail
HOST=${HOST:-ubuntu@54.37.204.161}
KEY=${KEY:-$HOME/.ssh/qoc_vps_ed25519}
SSH="ssh -i $KEY -o BatchMode=yes"
cd "$(dirname "$0")/.."

rsync -az --delete --exclude data --exclude __pycache__ --exclude .DS_Store -e "$SSH" ./ "$HOST:/tmp/evolver-src/"
$SSH "$HOST" 'set -e
sudo rsync -a --delete --chown=root:root --chmod=D755,F644 /tmp/evolver-src/ /srv/evolver/
sudo chmod 755 /srv/evolver/deploy/*.sh /srv/evolver/evolver.py
sudo install -m 644 /srv/evolver/deploy/evolver.service /etc/systemd/system/evolver.service
sudo systemctl daemon-reload
sudo systemctl enable -q evolver
sudo systemctl restart evolver
for _ in $(seq 20); do curl -fsS http://127.0.0.1:8778/health >/dev/null 2>&1 && break; sleep 0.5; done
curl -fsS http://127.0.0.1:8778/health; echo
sudo journalctl -u evolver -n 4 --no-pager -o cat
sudo grep -q "^EVOLVER_ADMIN_PASSWORD_HASH=" /etc/evolver/evolver.env 2>/dev/null || echo "No admin password yet: run deploy/set-admin-password.sh"'
