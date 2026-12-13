#!/bin/sh
# Start the local DustTrack service and print where to open it.
set -e
cd "$(dirname "$0")"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8765}"

if [ ! -f web/geo/provinces.json ]; then
  echo "边界数据还没生成，先运行:  python3 tools/build_geo.py"
  exit 1
fi

echo ""
echo "  DustTrack 已启动:  http://$HOST:$PORT"
if [ "${VIEW:-0}" = "1" ]; then
  export DUSTTRACK_VIEW_ONLY=1
  echo "  只浏览模式：不采集，查看/导出这份档案里已有的历史"
else
  echo "  后台每小时采集全国的实时读数；历史只读还没有的，按 Ctrl+C 停止"
fi
echo ""
exec uv run uvicorn app.main:app --host "$HOST" --port "$PORT"
