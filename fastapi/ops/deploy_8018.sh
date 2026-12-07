#!/usr/bin/env bash
# Deploy from an uploaded source bundle already extracted in a private stage directory.
set -Eeuo pipefail
umask 077
stage="$(cd -- "$1" && pwd -P)"
base="/opt/sap-mcp-fastapi"
service="sap-mcp-fastapi.service"
main="$base/app/main.py"
vhost="/etc/nginx/sites-available/aceteroid-nip-ssl"
python="$base/.venv/bin/python"
vhost_name="$2"
local_url="http://127.0.0.1:8018"
stage_port=18218

case "$stage" in /tmp/aceteroid-rosa-stage.*) ;; *) echo "Unexpected staging directory" >&2; exit 2;; esac
[[ "$vhost_name" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]+$ ]]
exec 9>"$base/.rosa-deploy.lock"
flock -n 9
systemctl is-active --quiet "$service"
if grep -q 'BEGIN ACETEROID ROSA' "$main" || sudo -n grep -q 'BEGIN ACETEROID ROSA' "$vhost"; then
    echo "ROSA integration already present; this is a first-install script." >&2
    exit 2
fi
test -z "$(ss -Hltn "sport = :$stage_port")"
before="$(curl -fsS --max-time 10 "$local_url/openapi.json" | sha256sum | cut -d ' ' -f1)"
curl -fsS --max-time 10 "$local_url/rag/health" >/dev/null

stage_pid=""
backup=""
touched_main=0
touched_nginx=0
finished=0
cleanup() {
    status=$?
    trap - EXIT
    if [[ -n "$stage_pid" ]]; then kill "$stage_pid" 2>/dev/null || true; fi
    if [[ "$finished" == 0 && -n "$backup" ]]; then
        set +e
        if [[ "$touched_nginx" == 1 ]]; then
            sudo -n cp -a "$backup/nginx.conf.orig" "$vhost"
            sudo -n nginx -t && sudo -n systemctl reload nginx
        fi
        if [[ "$touched_main" == 1 ]]; then
            sudo -n cp -a "$backup/main.py.orig" "$main"
            sudo -n systemctl kill --kill-whom=main --signal=HUP "$service"
        fi
        echo "Publication did not finish. Original configuration restored where changed. Backup: $backup" >&2
    fi
    exit "$status"
}
trap cleanup EXIT

(
    cd "$stage/fastapi"
    exec "$python" -m uvicorn rosa_api.main:app --host 127.0.0.1 --port "$stage_port"
) >"$stage/rosa-staging.log" 2>&1 &
stage_pid=$!
for _ in {1..20}; do
    if curl -fsS --max-time 2 "http://127.0.0.1:$stage_port/health" >/dev/null 2>&1; then break; fi
    kill -0 "$stage_pid"
    sleep 1
done
"$python" "$stage/fastapi/ops/smoke.py" "http://127.0.0.1:$stage_port"
kill "$stage_pid"
wait "$stage_pid" || true
stage_pid=""

backup="$(sudo -n mktemp -d /var/backups/aceteroid-rosa.XXXXXXXX)"
sudo -n cp -a "$main" "$backup/main.py.orig"
sudo -n cp -a "$vhost" "$backup/nginx.conf.orig"

# Stage dedicated source files. Do not install new dependencies into the existing service.
if [[ -e "$base/rosa_api" ]]; then
    test -d "$base/rosa_api" && test ! -L "$base/rosa_api"
    # Reuse only the exact payload left by a rolled-back first install.
    for file in __init__.py catalog.py main.py; do
        cmp "$stage/fastapi/rosa_api/$file" "$base/rosa_api/$file"
    done
    cmp "$stage/LICENSE" "$base/rosa_api/UPSTREAM-LICENSE"
else
    install -d -m 0755 "$base/rosa_api"
    for file in __init__.py catalog.py main.py; do
        install -m 0644 "$stage/fastapi/rosa_api/$file" "$base/rosa_api/$file"
    done
    install -m 0644 "$stage/LICENSE" "$base/rosa_api/UPSTREAM-LICENSE"
fi

parent_candidate="$(mktemp "$base/app/.rosa-main.XXXXXXXX")"
cp -p "$main" "$parent_candidate"
cat >> "$parent_candidate" <<'PY'


# BEGIN ACETEROID ROSA
from rosa_api.main import app as rosa_fastapi_app
app.mount("/rosa", rosa_fastapi_app)
# END ACETEROID ROSA
PY
"$python" -m py_compile "$parent_candidate"
touched_main=1
mv -T "$parent_candidate" "$main"
sudo -n systemctl kill --kill-whom=main --signal=HUP "$service"
ready=0
for _ in {1..30}; do
    if curl -fsS --max-time 2 "$local_url/rosa/health" >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
[[ "$ready" == 1 ]]
"$python" "$stage/fastapi/ops/smoke.py" "$local_url/rosa"
[[ "$before" == "$(curl -fsS --max-time 10 "$local_url/openapi.json" | sha256sum | cut -d ' ' -f1)" ]]
curl -fsS --max-time 10 "$local_url/rag/health" >/dev/null

# One exact namespace in the existing TLS virtual host. All other locations stay intact.
touched_nginx=1
sudo -n python3 - "$vhost" <<'PY'
import os
import stat
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
original = path.read_text()
anchor = "    # Aceteroid artifact discovery 20261008-1"
assert original.count(anchor) == 1 and "BEGIN ACETEROID ROSA" not in original
block = """    # BEGIN ACETEROID ROSA
    location = /rosa {
        return 308 /rosa/docs;
    }
    location ^~ /rosa/ {
        proxy_pass http://127.0.0.1:8018;
        proxy_connect_timeout 5;
        proxy_read_timeout 40;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    # END ACETEROID ROSA

"""
info = path.stat()
with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".rosa-nginx-", delete=False) as tmp:
    os.fchmod(tmp.fileno(), stat.S_IMODE(info.st_mode))
    os.fchown(tmp.fileno(), info.st_uid, info.st_gid)
    tmp.write(original.replace(anchor, block + anchor, 1))
os.replace(tmp.name, path)
PY
sudo -n nginx -t
sudo -n systemctl reload nginx

https_result=""
for _ in {1..15}; do
    if https_result="$(curl -fsS --max-time 4 --resolve "$vhost_name:443:127.0.0.1" \
        "https://$vhost_name/rosa/health" 2>/dev/null)"; then break; fi
    sleep 1
done
[[ "$https_result" == *'"server":"aceteroid-rosa"'* ]]
printf '%s' "$https_result"
printf '\n'
finished=1
printf 'ROSA mounted at :8018/rosa and HTTPS /rosa. Existing OpenAPI unchanged; RAG health passed.\n'
printf 'Rollback backup: %s\n' "$backup"
