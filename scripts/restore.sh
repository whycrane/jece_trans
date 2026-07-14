#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
ENV_FILE=${ENV_FILE:-.env.dockpilot}
SOURCE=${1:-}
test -n "$SOURCE" || { echo "用法：scripts/restore.sh <备份目录>" >&2; exit 1; }
test -f "$SOURCE/postgres.dump" && test -f "$SOURCE/app-data.tar.gz" || {
  echo "备份目录缺少 postgres.dump 或 app-data.tar.gz" >&2; exit 1;
}
(cd "$SOURCE" && sha256sum -c SHA256SUMS)
printf '此操作将覆盖当前数据库和全部业务文件。输入 RESTORE 确认：'
read -r CONFIRM
test "$CONFIRM" = "RESTORE" || { echo "已取消"; exit 1; }
docker compose --env-file "$ENV_FILE" stop pid-translate worker
docker compose --env-file "$ENV_FILE" exec -T postgres \
  pg_restore -U protrans -d protrans --clean --if-exists --no-owner < "$SOURCE/postgres.dump"
docker compose --env-file "$ENV_FILE" run --rm -T --no-deps --entrypoint sh pid-translate -c \
  'find /app/data -mindepth 1 -maxdepth 1 -exec rm -rf {} +; tar -xzf - -C /app/data' \
  < "$SOURCE/app-data.tar.gz"
docker compose --env-file "$ENV_FILE" start pid-translate worker
echo "恢复完成，请检查 /ready 并执行LDAP登录测试。"
