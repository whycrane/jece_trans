#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
ENV_FILE=${ENV_FILE:-.env.dockpilot}
DEST=${1:-"backups/$(date +%Y%m%d-%H%M%S)"}
test -f "$ENV_FILE" || { echo "缺少 $ENV_FILE" >&2; exit 1; }
mkdir -p "$DEST"
docker compose --env-file "$ENV_FILE" exec -T postgres \
  pg_dump -U protrans -d protrans --format=custom > "$DEST/postgres.dump"
docker compose --env-file "$ENV_FILE" run --rm -T --no-deps --entrypoint tar pid-translate \
  -C /app/data -czf - . > "$DEST/app-data.tar.gz"
sha256sum "$DEST/postgres.dump" "$DEST/app-data.tar.gz" > "$DEST/SHA256SUMS"
chmod -R go-rwx "$DEST"
echo "备份完成：$DEST"
