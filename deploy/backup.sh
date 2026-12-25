#!/usr/bin/env bash
# Daily Postgres backup (cron, set up by server-setup.sh). Keeps the last 7 days in /opt/tomato-backups.
# Restore:  gunzip -c FILE.sql.gz | docker compose -f docker-compose.prod.yml exec -T postgres psql -U tomato -d tomato
set -euo pipefail
cd /opt/tomato
OUT=/opt/tomato-backups/tomato-$(date +%F).sql.gz
docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U tomato -d tomato --no-owner | gzip > "$OUT"
find /opt/tomato-backups -name 'tomato-*.sql.gz' -mtime +7 -delete
echo "$(date -Is) backup ok: $OUT ($(du -h "$OUT" | cut -f1))"
