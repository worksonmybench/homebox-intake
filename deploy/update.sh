#!/bin/sh
# Update homebox-intake on the Docker host: pull, run the tests in the image, then replace the
# running container. A failing test leaves the running container alone.
# Run as a user in the docker group: cd ~/homebox-intake && ./deploy/update.sh
set -eu
cd "$(dirname "$0")/.."
export PATH="/snap/bin:$PATH"

[ -f .env ] || { echo "no .env here; copy .env.example and fill it in" >&2; exit 1; }
[ "${1:-}" = "--no-pull" ] || git pull --ff-only

echo "== tests"
docker build --target test -t homebox-intake:test .

echo "== deploy"
docker compose up -d --build

printf "== waiting for health "
for _ in $(seq 1 30); do
  state=$(docker inspect -f '{{.State.Health.Status}}' homebox-intake 2>/dev/null || echo missing)
  [ "$state" = healthy ] && { echo "ok"; break; }
  printf "."; sleep 2
done
[ "$state" = healthy ] || { echo " $state"; docker logs --tail 40 homebox-intake; exit 1; }

# On a 192.168.x LAN, a compose network that lands in 192.168.x can shadow real hosts.
# Give Docker a default-address-pools setting that keeps it elsewhere.
if ip route | grep -E '^192\.168\.[0-9]+\.0/(1[0-9]|2[0-3]) dev br-'; then
  echo "WARNING: a Docker network landed in 192.168.0.0/16; fix before leaving it running" >&2
fi
