#!/bin/sh
# Nightly pg_dump of the Mímir database, run by the `backup` service in
# docker-compose.yml. Writes /backups/mimir-YYYYMMDD-HHMMSS.dump
# (custom format, for pg_restore) and keeps BACKUP_KEEP_DAYS days of them.
#
# One dump per calendar day, at or after BACKUP_HOUR (container time, TZ).
# A home PC is often off at night, so "nightly" means: the first check on a
# day that has no dump yet, once the hour has come. A missed night is caught
# up when the PC is next on, not skipped.
#
# A dump is written to a .part file, checked with `pg_restore --list` (the
# archive's table of contents must read back), and only then renamed; a
# failed or truncated dump never takes a dated name, so it is never mistaken
# for a good one and never pushes a good one out of the retention window.

set -u
DIR=/backups
KEEP=${BACKUP_KEEP_DAYS:-14}
HOUR=${BACKUP_HOUR:-3}
CHECK_EVERY=${BACKUP_CHECK_SECONDS:-600}
export PGPASSWORD="$POSTGRES_PASSWORD"

dump() {
  stamp=$(date +%Y%m%d-%H%M%S)
  part="$DIR/.mimir-$stamp.dump.part"
  if pg_dump -h db -U hivemind -d hivemind -Fc -f "$part" && pg_restore --list "$part" >/dev/null; then
    mv "$part" "$DIR/mimir-$stamp.dump"
    echo "backup: wrote mimir-$stamp.dump ($(du -h "$DIR/mimir-$stamp.dump" | cut -f1))"
    # hivemind-*.dump: dumps from before the rename age out the same way.
    find "$DIR" -maxdepth 1 \( -name 'mimir-*.dump' -o -name 'hivemind-*.dump' \) -mtime +"$KEEP" -print -delete \
      | sed 's/^/backup: removed /'
  else
    rm -f "$part"
    echo "backup: FAILED, keeping the previous dumps; retrying in $CHECK_EVERY s" >&2
    return 1
  fi
}

mkdir -p "$DIR"
rm -f "$DIR"/.mimir-*.dump.part        # left by a stop mid-dump

if [ "${1:-}" = "now" ]; then             # docker compose run --rm backup now
  dump
  exit $?
fi

echo "backup: one dump a day from $HOUR:00 ($(date +%Z)), keeping $KEEP days, into $DIR"
while :; do
  today=$(date +%Y%m%d)
  hour=$(date +%H | sed 's/^0//')
  if [ "${hour:-0}" -ge "$HOUR" ] && ! ls "$DIR"/mimir-"$today"-*.dump >/dev/null 2>&1; then
    dump || true
  fi
  sleep "$CHECK_EVERY"
done
