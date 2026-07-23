#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
APP_IMAGE=local/jcec-protrans:1.2.3-amd64
POSTGRES_IMAGE=local/postgres:16-alpine-amd64
REDIS_IMAGE=local/redis:7-alpine-amd64
OUT="$ROOT/dist/dockpilot"
STAGE="$ROOT/dist/dockpilot-stage"
DOCKPILOT_BIN=${DOCKPILOT_BIN:-dockpilot}

command -v docker >/dev/null || { echo "缺少 Docker" >&2; exit 1; }
test -f .env.dockpilot || {
  echo "缺少 .env.dockpilot；请根据已验证的部署配置手工创建该本地文件" >&2
  exit 1
}
PYTHON=.venv/bin/python
test -x "$PYTHON" || PYTHON=python3
"$PYTHON" - <<'PY'
from dotenv import dotenv_values
from production import validate_production_environment
validate_production_environment(dict(dotenv_values('.env.dockpilot')))
print('生产配置静态检查通过')
PY

docker buildx build --provenance=false --platform linux/amd64 -t "$APP_IMAGE" --load .
if ! docker image inspect postgres:16-alpine >/dev/null 2>&1; then
  docker pull --platform linux/amd64 postgres:16-alpine
fi
printf 'FROM postgres:16-alpine\n' | docker buildx build --provenance=false --platform linux/amd64 -t "$POSTGRES_IMAGE" --load -f- .
if ! docker image inspect redis:7-alpine >/dev/null 2>&1; then
  docker pull --platform linux/amd64 redis:7-alpine
fi
printf 'FROM redis:7-alpine\n' | docker buildx build --provenance=false --platform linux/amd64 -t "$REDIS_IMAGE" --load -f- .

for image in "$APP_IMAGE" "$POSTGRES_IMAGE" "$REDIS_IMAGE"; do
  arch=$(docker run --rm --platform linux/amd64 --entrypoint uname "$image" -m)
  test "$arch" = "x86_64" || { echo "$image 架构错误：$arch" >&2; exit 1; }
  docker image save "$image" >/dev/null
done

rm -rf "$STAGE"
mkdir -p "$STAGE" "$OUT"
cp dockpilot.yml "$STAGE/dockpilot.yml"
docker compose --env-file .env.dockpilot config --no-path-resolution > "$STAGE/compose.resolved.yml"
STAGE="$STAGE" "$PYTHON" - <<'PY'
import os
from pathlib import Path
import yaml
stage = Path(os.environ["STAGE"])
data = yaml.safe_load((stage / "compose.resolved.yml").read_text())
data.pop("name", None)
for service in data.get("services", {}).values():
    service.pop("build", None)
(stage / "docker-compose.yml").write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
(stage / "compose.resolved.yml").unlink()
PY

if ! command -v "$DOCKPILOT_BIN" >/dev/null 2>&1 && ! test -x "$DOCKPILOT_BIN"; then
  echo "amd64镜像和部署Compose已准备好，但本机缺少与服务器匹配的 DockPilot CLI。" >&2
  echo "取得CLI后执行：cd '$STAGE' && dockpilot compose-bundle --output '$OUT'" >&2
  exit 2
fi
(cd "$STAGE" && "$DOCKPILOT_BIN" compose-bundle --output "$OUT")
echo "DockPilot离线包已生成："
find "$OUT" -name '*.dpcompose.tar.gz' -maxdepth 2 -print
