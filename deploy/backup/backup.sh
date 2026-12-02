#!/bin/bash
set -euo pipefail
DATA=${DATA:-/data}; OUT=${OUT:-/backups}; KEEP_DAYS=${KEEP_DAYS:-14}
mkdir -p "$OUT"
trap 'echo "$(date "+%F %T") ошибка бэкапа (строка $LINENO)" > "$OUT/last_error"' ERR
ts=$(date +%F_%H%M)
mkdir -p "$OUT/db"
snap="$OUT/db/data-$ts.db"
sqlite3 "$DATA/data.db" ".backup '$snap'"
check=$(sqlite3 "$snap" "pragma integrity_check")
[ "$check" = "ok" ] || { echo "Бэкап битый: $check" >&2; rm -f "$snap"; exit 1; }
gzip -f "$snap"
echo "$(date '+%F %T') база: $snap.gz ($(du -h "$snap.gz" | cut -f1))"
find "$OUT/db" -name 'data-*.db.gz' -mtime +"$KEEP_DAYS" -delete

if [ -d "$DATA/recordings" ]; then
  mkdir -p "$OUT/recordings"
  tar -czf "$OUT/recordings/recordings-$ts.tar.gz" -C "$DATA" recordings
  find "$OUT/recordings" -name 'recordings-*.tar.gz' -mtime +"$KEEP_DAYS" -delete
fi

if [ -n "${BACKUP_BUCKET:-}" ] && [ -n "${RCLONE_CONFIG_S3_TYPE:-}" ]; then
  rclone copy "$snap.gz" "s3:$BACKUP_BUCKET/db/" --s3-no-check-bucket
  rclone delete "s3:$BACKUP_BUCKET/db/" --min-age "${KEEP_DAYS}d" --s3-no-check-bucket
  [ -d "$DATA/recordings" ] && rclone copy "$DATA/recordings" "s3:$BACKUP_BUCKET/recordings/" --max-age "${KEEP_DAYS}d" --s3-no-check-bucket
  rclone delete "s3:$BACKUP_BUCKET/recordings/" --min-age "${KEEP_DAYS}d" --s3-no-check-bucket || true
  echo "$(date '+%F %T') выгружено в s3:$BACKUP_BUCKET"
fi
date +%s > "$OUT/last_ok"
rm -f "$OUT/last_error"
