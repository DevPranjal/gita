#!/usr/bin/env bash
set -euo pipefail
python3 --version
git --version
command -v certbot || true
ls -l /etc/nginx/sites-enabled
grep -R -E 'listen|server_name|proxy_pass' /etc/nginx/sites-enabled || true
systemctl is-active loops-backend
if command -v ufw >/dev/null; then ufw status; fi
ss -ltnp