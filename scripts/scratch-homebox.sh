#!/bin/sh
# Start a throwaway Homebox on 127.0.0.1:17745 with a test account and API key, for the
# live client tests and for scripts/dev.py. Writes the settings to .scratch.env.
set -eu
cd "$(dirname "$0")/.."
IMAGE="${IMAGE:-ghcr.io/sysadminsmedia/homebox:0.27.1}"
API=http://127.0.0.1:17745/api/v1
PASS=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')

docker rm -f homebox-scratch >/dev/null 2>&1 || true
docker run -d --name homebox-scratch -p 127.0.0.1:17745:7745 \
  -e HBOX_AUTH_API_KEY_PEPPER=scratch-pepper-0123456789abcdef0123456789 "$IMAGE" >/dev/null
for _ in $(seq 1 30); do curl -fsS "$API/status" >/dev/null 2>&1 && break; sleep 1; done

json='content-type: application/json'
curl -fsS -X POST "$API/users/register" -H "$json" \
  -d "{\"name\":\"scratch\",\"email\":\"scratch@example.com\",\"password\":\"$PASS\",\"token\":\"\"}"
token=$(curl -fsS -X POST "$API/users/login" -H "$json" \
  -d "{\"username\":\"scratch@example.com\",\"password\":\"$PASS\"}" |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
key=$(curl -fsS -X POST "$API/users/self/api-keys" -H "Authorization: $token" -H "$json" \
  -d '{"name":"intake-tests"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')

umask 077
cat > .scratch.env <<ENV
HOMEBOX_TEST_URL=http://127.0.0.1:17745
HOMEBOX_TEST_API_KEY=$key
SCRATCH_LOGIN=scratch@example.com
SCRATCH_PASSWORD=$PASS
ENV
echo "scratch Homebox is up; settings in .scratch.env"
echo "live tests: env \$(grep TEST .scratch.env) uv run pytest"
echo "dev server: uv run python scripts/dev.py"
echo "stop:       docker rm -f homebox-scratch"
