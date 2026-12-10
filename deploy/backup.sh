#!/usr/bin/env bash
# Mainametrics — backup (PostgreSQL + uploaded media).
#
#   deploy/backup.sh              # run now
#   crontab -e ->                 # run nightly at 02:15
#   15 2 * * * /var/www/mainametrics/deploy/backup.sh >> /var/log/mainametrics-backup.log 2>&1
#
# Kenya's Data Protection Act 2019 asks for appropriate technical and
# organisational measures — including the ability to RESTORE data after an
# incident. A backup you have never restored from is not a backup, so run
# deploy/restore-test.sh (or restore into a scratch DB) once a quarter.
#
# Retention: 7 daily, 4 weekly (adjusted below). Copy the whole directory off
# the box nightly (rsync/rclone to a second location) — a backup on the same
# disk only protects you from mistakes, not from the disk.
set -euo pipefail

APP_DIR="${APP_DIR:-/var/www/mainametrics}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/mainametrics}"
KEEP_DAILY=7
KEEP_WEEKLY=4
STAMP="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$BACKUP_DIR/daily" "$BACKUP_DIR/weekly"

# ── 1. Database ──────────────────────────────────────────────────────────────
# Credentials come from the app's own .env so there is exactly one place they
# live. PGCLIENTENCODING keeps UTF-8 (learner names are not ASCII).
set -a
# shellcheck disable=SC1091
. "$APP_DIR/.env"
set +a

DB_NAME="${DB_NAME:-school_exam_db}"
DB_USER="${DB_USER:-postgres}"
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-5432}"

PGPASSWORD="$DB_PASSWORD" pg_dump \
    --host="$DB_HOST" --port="$DB_PORT" --username="$DB_USER" \
    --dbname="$DB_NAME" --no-owner --no-privileges \
    --format=custom --compress=6 \
    --file="$BACKUP_DIR/daily/mainametrics-db-$STAMP.dump"

# ── 2. Uploaded media (signatures, logos, profile photos) ────────────────────
# Excludes __pycache__ and the static build output, which are reproducible.
tar -czf "$BACKUP_DIR/daily/mainametrics-media-$STAMP.tar.gz" \
    -C "$APP_DIR" \
    --exclude='__pycache__' \
    --exclude='staticfiles' \
    media

# ── 3. Retention ─────────────────────────────────────────────────────────────
# Keep the most recent copy of each week's backup beyond the daily window.
for f in "$BACKUP_DIR"/daily/mainametrics-*; do
    find "$f" -type f -mtime "+$KEEP_DAILY" -delete 2>/dev/null || true
done

# Weekly promotion: one copy per Sunday stays for KEEP_WEEKLY weeks.
if [ "$(date +%u)" = "7" ]; then
    cp -a "$BACKUP_DIR/daily/mainametrics-db-$STAMP.dump"  "$BACKUP_DIR/weekly/" 2>/dev/null || true
    cp -a "$BACKUP_DIR/daily/mainametrics-media-$STAMP.tar.gz" "$BACKUP_DIR/weekly/" 2>/dev/null || true
    find "$BACKUP_DIR/weekly" -type f -mtime "+$((KEEP_WEEKLY * 7))" -delete 2>/dev/null || true
fi

# ── 4. Verify the dump is not empty/corrupt ──────────────────────────────────
# pg_restore -l lists the archive table-of-contents; it fails loudly on a
# truncated file, which is the difference between a real backup and a
# 0-byte file that looks like one.
pg_restore --list "$BACKUP_DIR/daily/mainametrics-db-$STAMP.dump" > /dev/null

echo "[$(date '+%F %T')] OK db=$(du -h "$BACKUP_DIR/daily/mainametrics-db-$STAMP.dump" | cut -f1) media=$(du -h "$BACKUP_DIR/daily/mainametrics-media-$STAMP.tar.gz" | cut -f1) total=$(du -sh "$BACKUP_DIR" | cut -f1)"
