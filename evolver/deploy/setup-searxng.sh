#!/usr/bin/env bash
# One-time (and idempotent): run SearXNG in Docker on the VPS, bound to 127.0.0.1:8888.
set -euo pipefail
HOST=${HOST:-ubuntu@54.37.204.161}
KEY=${KEY:-$HOME/.ssh/qoc_vps_ed25519}
SSH="ssh -i $KEY -o BatchMode=yes"
cd "$(dirname "$0")"

$SSH "$HOST" 'sudo mkdir -p /etc/searxng'
# Keep the existing secret key when re-running; otherwise make one.
secret=$($SSH "$HOST" "sudo sed -n 's/^ *secret_key: \"\\([0-9a-f]*\\)\".*/\\1/p' /etc/searxng/settings.yml 2>/dev/null" || true)
[ -n "$secret" ] || secret=$(openssl rand -hex 32)
sed "s/__SECRET_KEY__/$secret/" searxng-settings.yml | $SSH "$HOST" 'sudo tee /etc/searxng/settings.yml >/dev/null' 
$SSH "$HOST" 'set -e
sudo docker pull -q searxng/searxng:latest >/dev/null
sudo docker rm -f searxng >/dev/null 2>&1 || true
sudo docker run -d --name searxng --restart unless-stopped -p 127.0.0.1:8888:8080 \
  -v /etc/searxng:/etc/searxng searxng/searxng:latest >/dev/null
for _ in $(seq 30); do curl -fsS "http://127.0.0.1:8888/search?q=test&format=json" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://127.0.0.1:8888/search?q=is+there+a+service+that&format=json" | python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d[\"results\"]), \"results; engines failing:\", d.get(\"unresponsive_engines\"))"'
