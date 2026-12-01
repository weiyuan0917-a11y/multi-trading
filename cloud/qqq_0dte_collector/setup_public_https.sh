#!/usr/bin/env bash
set -euo pipefail

public_host="${1:-}"
if [[ -z "$public_host" ]]; then
  echo "usage: $0 <public-domain>"
  exit 2
fi

if [[ ! -f /home/ubuntu/multitrading-collector/.env ]]; then
  echo "missing /home/ubuntu/multitrading-collector/.env"
  exit 1
fi
if ! grep -q '^COLLECTOR_READ_TOKEN=.' /home/ubuntu/multitrading-collector/.env; then
  echo "set COLLECTOR_READ_TOKEN in the collector .env before enabling HTTPS"
  exit 1
fi

sudo apt-get update
sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/gpg.key |
  sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt |
  sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
sudo apt-get update
sudo apt-get install -y caddy

sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
${public_host} {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8011
}
EOF
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy

echo "HTTPS proxy is ready: https://${public_host}/health"
