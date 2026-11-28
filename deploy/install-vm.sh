#!/usr/bin/env bash
set -euo pipefail

release_dir=${1:?Release directory is required}
hostname=${2:?Public hostname is required}
email=${3:?Certificate email is required}
[[ "$release_dir" == /opt/gita/releases/* ]]
[[ "$hostname" =~ ^[a-z0-9-]+\.westus2\.cloudapp\.azure\.com$ ]]
test -f "$release_dir/pyproject.toml"
loops_pid=$(systemctl show loops-backend --property=MainPID --value)

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3-venv git certbot python3-certbot-nginx
if ! id gita >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/gita --create-home --shell /usr/sbin/nologin gita
fi
install -d -o gita -g gita -m 700 /var/lib/gita
cd /var/lib/gita
python3 -m venv /opt/gita/venv
/opt/gita/venv/bin/pip install --disable-pip-version-check -c "$release_dir/constraints.txt" "$release_dir"
# download() reports a count without materialising the cache; get_parser() writes the grammar.
runuser -u gita -- env HOME=/var/lib/gita /opt/gita/venv/bin/python -c "
from tree_sitter_language_pack import downloaded_languages, get_parser
wanted = ['python', 'javascript', 'typescript', 'tsx', 'csharp', 'cpp', 'go', 'rust', 'json', 'yaml', 'toml', 'markdown']
for name in wanted:
    get_parser(name)
missing = [name for name in wanted if name not in downloaded_languages()]
raise SystemExit('grammars missing after provisioning: ' + ', '.join(missing) if missing else 0)
"
if [ ! -d /var/lib/gita/relay ]; then
    runuser -u gita -- env HOME=/var/lib/gita /opt/gita/venv/bin/python -m gita.web.demo /var/lib/gita/relay
fi
runuser -u gita -- env HOME=/var/lib/gita /opt/gita/venv/bin/python -m gita -C /var/lib/gita/relay index --scope relay --workers 1 --parse-timeout 30
install -m 644 "$release_dir/deploy/gita.service" /etc/systemd/system/gita.service
systemctl daemon-reload
systemctl enable gita
systemctl restart gita
curl --fail --silent http://127.0.0.1:7357/api/bootstrap -o /tmp/gita-bootstrap.json
/opt/gita/venv/bin/python -c "import json; data=json.load(open('/tmp/gita-bootstrap.json')); assert len(data['commits']) == 18; assert len(data['entities']) >= 60; print('Verified',len(data['entities']),'entities and',len(data['commits']),'commits')"

if [ ! -f /etc/nginx/sites-available/gita ]; then
    sed "s/GITA_HOSTNAME/$hostname/g" "$release_dir/deploy/gita.nginx" > /etc/nginx/sites-available/gita
    ln -s /etc/nginx/sites-available/gita /etc/nginx/sites-enabled/gita
fi
nginx -t
systemctl reload nginx
certbot --nginx --non-interactive --agree-tos --email "$email" --domain "$hostname" --redirect --keep-until-expiring
systemctl enable --now certbot.timer
nginx -t
systemctl is-active gita loops-backend nginx
test "$(systemctl show loops-backend --property=MainPID --value)" = "$loops_pid"
printf 'GITA_DEPLOYED https://%s\n' "$hostname"