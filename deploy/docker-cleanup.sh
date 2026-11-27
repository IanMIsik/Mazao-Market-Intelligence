#!/usr/bin/env bash
# Keeps Docker's build cache from filling the (15 GB) server disk.
#
# Every `docker compose build` adds cached layers and nothing ever removes them: on 2026-11-27 the cache held 3.9 GB
# (3.2 GB reclaimable) and the disk was 85% full, with the 3 GB database on the same volume.
#
#   deploy/docker-cleanup.sh            run once now
#   deploy/docker-cleanup.sh --install  also install a daily 04:30 cron job for the current user
#
# What it removes: build-cache layers beyond the newest $KEEP_BUILD_CACHE (default 1GB, so the next deploy still
# rebuilds quickly and does not have to reinstall every Python package on a 1 GB-RAM box), and dangling images.
# What it never touches: running containers, the images they use, volumes, or the database under ./data.
set -euo pipefail

KEEP_BUILD_CACHE="${KEEP_BUILD_CACHE:-1GB}"
WARN_AT_PERCENT="${WARN_AT_PERCENT:-85}"

echo "== $(date -u +%FT%TZ) docker cleanup (keeping ${KEEP_BUILD_CACHE} of build cache)"
df -h / | tail -1
docker builder prune -f --keep-storage "$KEEP_BUILD_CACHE" | tail -1
docker image prune -f | tail -1
df -h / | tail -1

used=$(df --output=pcent / | tail -1 | tr -dc '0-9')
if [ "$used" -ge "$WARN_AT_PERCENT" ]; then
  echo "WARNING: disk is still ${used}% full after cleanup -- look at the database, logs and old images"
fi

if [ "${1:-}" = "--install" ]; then
  script="$(cd "$(dirname "$0")" && pwd)/docker-cleanup.sh"
  line="30 4 * * * $script >> \$HOME/docker-cleanup.log 2>&1"
  ( crontab -l 2>/dev/null | grep -vF "docker-cleanup.sh" || true; echo "$line" ) | crontab -
  echo "installed cron: $line"
fi
