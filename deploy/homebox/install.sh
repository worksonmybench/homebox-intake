#!/usr/bin/env bash
# First start of Homebox on the Docker host. Run as the user that owns ~/homebox-intake.
#
#   ./install.sh          create ~/homebox, generate the pepper, start with registration ON
#   ./install.sh --lock   after registering your account: registration OFF, recreate
#
# Safe to re-run: an existing .env (and its pepper) is never overwritten.
set -euo pipefail
export PATH="/snap/bin:$PATH"

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/homebox"          # the directory name sets the volume name homebox_homebox-data
PORT=7745

mkdir -p "$DEST"
cp "$SRC/docker-compose.yml" "$DEST/docker-compose.yml"
if [ ! -f "$DEST/.env" ]; then
    pepper="$(openssl rand -base64 48 | tr -d '\n')"
    printf 'HBOX_AUTH_API_KEY_PEPPER=%s\nALLOW_REGISTRATION=true\n' "$pepper" > "$DEST/.env"
    chmod 600 "$DEST/.env"
    echo "created $DEST/.env with a new pepper"
fi
if [ "${1:-}" = "--lock" ]; then
    sed -i 's/^ALLOW_REGISTRATION=.*/ALLOW_REGISTRATION=false/' "$DEST/.env"
fi

cd "$DEST"
docker compose up -d

printf 'waiting for Homebox'
for _ in $(seq 60); do
    if curl -fsS -m 3 "http://127.0.0.1:$PORT/api/v1/status" >/dev/null 2>&1; then ok=1; break; fi
    printf '.'; sleep 2
done
echo
[ "${ok:-}" = 1 ] || { echo "Homebox did not answer on :$PORT"; docker compose logs --tail 30; exit 1; }
curl -fsS "http://127.0.0.1:$PORT/api/v1/status"; echo

if ip route | grep -E '^192\.168\..* dev br-'; then
    echo "WARNING: a Docker network landed in 192.168.x (above). Fix before going further."
    exit 1
fi
echo "registration: $(grep ^ALLOW_REGISTRATION "$DEST/.env" | cut -d= -f2)"
echo "Homebox is up on port $PORT."
