#!/usr/bin/env bash
# Daily compressed backup of the AI Employees database; keeps KEEP_DAYS days of backups.
# Cron (/etc/cron.d/ai-employees):
#   45 20 * * * root PGPORT=5433 /opt/ai-employees/deploy/backup-postgres.sh >> /var/log/ai-employees-backup.log 2>&1
# Restore:
#   sudo -u postgres pg_restore -p <port> --clean --if-exists -d ai_employees <file>
set -euo pipefail

DB_NAME="${DB_NAME:-ai_employees}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/ai-employees}"
KEEP_DAYS="${KEEP_DAYS:-14}"
DB_PORT="${PGPORT:-$(pg_lsclusters -h 2>/dev/null | awk '$4=="online"{print $3; exit}')}"

mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
FILE="$BACKUP_DIR/$DB_NAME-$(date +%Y%m%d-%H%M%S).dump"
TMP="$FILE.partial"
trap 'rm -f "$TMP"' EXIT
sudo -u postgres pg_dump -p "${DB_PORT:-5432}" --format=custom "$DB_NAME" > "$TMP"
# A dump that pg_restore cannot list is broken: keep the older backups instead.
pg_restore --list "$TMP" > /dev/null
mv "$TMP" "$FILE"
chmod 600 "$FILE"
find "$BACKUP_DIR" -name "$DB_NAME-*.dump" -mtime +"$KEEP_DAYS" -delete
echo "$(date -u +%FT%TZ) backup written: $FILE ($(du -h "$FILE" | cut -f1))"
