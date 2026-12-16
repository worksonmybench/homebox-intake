#!/bin/sh
# Restore test: pull the newest Homebox backup from the backup host into a scratch container and
# check it. Touches nothing in the live Homebox. Run as root on the Docker host.
set -eu
export PATH="/snap/bin:$PATH"
SRC="${SRC:-root@192.0.2.20:/srv/backups/homebox}"
SSH_KEY="${SSH_KEY:-/root/.ssh/backup-key}"
# Under snap Docker this must be a plain folder in a home directory: it can't see /tmp or
# dot-directories.
WORK="${WORK:-$HOME/homebox-restore-test}"
PORT="${PORT:-17745}"
IMAGE="${IMAGE:-ghcr.io/sysadminsmedia/homebox:0.27.1}"

case "$SRC" in
  *:*) rsh="ssh -i $SSH_KEY -o BatchMode=yes"
       newest=$($rsh "${SRC%%:*}" "ls -1 '${SRC#*:}/db' | sort | tail -1") ;;
  *)   rsh=""; newest=$(ls -1 "$SRC/db" | sort | tail -1) ;;
esac
[ -n "$newest" ] || { echo "no database copies in $SRC/db" >&2; exit 1; }
echo "restoring $newest"

docker rm -f homebox-restore-test >/dev/null 2>&1 || true
rm -rf "$WORK"; mkdir -p "$WORK"
rsync -a ${rsh:+-e "$rsh"} "$SRC/data/" "$WORK/"
rsync -a ${rsh:+-e "$rsh"} "$SRC/db/$newest" "$WORK/homebox.db"

python3 - "$WORK/homebox.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
print("integrity_check:", db.execute("PRAGMA integrity_check").fetchone()[0])
for table in ("entities", "attachments", "users"):
    print(f"{table}:", db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
PY
echo "attachment files: $(find "$WORK" -type f ! -name 'homebox.db*' ! -name '*.attrs' | wc -l)"

docker run -d --name homebox-restore-test -p "127.0.0.1:$PORT:7745" -v "$WORK:/data" \
  -e HBOX_AUTH_API_KEY_PEPPER=restore-test-pepper-not-the-real-one-0123456789 \
  -e HBOX_OPTIONS_ALLOW_REGISTRATION=false "$IMAGE" >/dev/null
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$PORT/api/v1/status" >/dev/null 2>&1 && ok=1 && break; sleep 2
done
[ "${ok:-}" = 1 ] || { docker logs --tail 30 homebox-restore-test; exit 1; }
echo "restored Homebox is up on http://127.0.0.1:$PORT (log in and spot-check a few boxes)"
echo "clean up: docker rm -f homebox-restore-test && rm -rf $WORK"
