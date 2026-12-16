#!/bin/sh
# Nightly backup of one Docker volume holding a SQLite database plus files, to a backup host.
# Used for both Homebox (homebox.db + attachments) and intake (intake.db + photos).
#
#   1. Snapshot the database with SQLite's backup API (consistent while the app runs)
#      and require PRAGMA integrity_check = ok.
#   2. rsync everything else in the volume to DEST/data/.
#   3. Keep dated database copies in DEST/db/ for KEEP_DAYS.
#   4. Report to the Pushgateway (job=backup, target=TARGET).
#
# Runs as root from a systemd timer. Configure through the environment (see deploy/systemd/).
set -eu
: "${TARGET:?}" "${VOLUME:?}" "${DB_FILE:?}" "${DEST:?}"
VOLUMES_ROOT="${VOLUMES_ROOT:-/var/snap/docker/common/var-lib-docker/volumes}"
SSH_KEY="${SSH_KEY:-/root/.ssh/backup-key}"
PUSHGATEWAY="${PUSHGATEWAY-http://192.0.2.10:9091}"
KEEP_DAYS="${KEEP_DAYS:-30}"
COMPOSE_FILE="${COMPOSE_FILE:-}"

src="$VOLUMES_ROOT/$VOLUME/_data"
[ -f "$src/$DB_FILE" ] || { echo "no $src/$DB_FILE" >&2; exit 1; }

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
stamp=$(date -u +%Y%m%d-%H%M%S)
base="${DB_FILE%.db}"
snap="$stage/$base-$stamp.db"

python3 - "$src/$DB_FILE" "$snap" <<'PY'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1], timeout=60), sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
result = dst.execute("PRAGMA integrity_check").fetchone()[0]
src.close(); dst.close()
if result != "ok":
    sys.exit(f"integrity_check: {result}")
PY

case "$DEST" in
  *:*) host="${DEST%%:*}"; path="${DEST#*:}"
       rsh="ssh -i $SSH_KEY -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
       remote() { $rsh "$host" "$@"; } ;;
  *)   path="$DEST"; rsh=""; remote() { sh -c "$*"; } ;;   # local directory, for testing
esac

remote "mkdir -p '$path/db' '$path/data'"
# Files first, then the database: a file the database references is then always present.
rsync -a --delete ${rsh:+-e "$rsh"} \
  --exclude "/$DB_FILE" --exclude "/$DB_FILE-wal" --exclude "/$DB_FILE-shm" \
  "$src/" "$DEST/data/"
rsync -a ${rsh:+-e "$rsh"} "$snap" "$DEST/db/"
[ -z "$COMPOSE_FILE" ] || rsync -a ${rsh:+-e "$rsh"} "$COMPOSE_FILE" "$DEST/"
# Best effort: old dated copies.
remote "find '$path/db' -name '$base-*.db' -mtime +$KEEP_DAYS -delete" || true

size=$(( $(stat -c %s "$snap") + $(du -sb --exclude="$DB_FILE*" "$src" | cut -f1) ))
echo "backup of $TARGET ok: $(basename "$snap"), $size bytes total"

# No `# TYPE` lines: the other backup jobs push these untyped, and the Pushgateway rejects
# a push whose type differs.
if [ -n "$PUSHGATEWAY" ]; then
  printf 'backup_last_success_timestamp_seconds %s\nbackup_size_bytes %s\n' "$(date +%s)" "$size" |
    curl -fsS --max-time 20 --data-binary @- "$PUSHGATEWAY/metrics/job/backup/target/$TARGET"
fi
