#!/bin/sh
# Bring the hosted copy up to the data of this computer: send what was
# collected here (only the last days are kept, so what goes over the wire is
# small) and start a run that publishes it. To be run from time to time — or on
# a schedule, while GitHub's own schedule is not firing:
#
#   tools/sync_state.sh            nustart0720/dusttrack
#   tools/sync_state.sh OWNER/REPO
#
# This is the fallback the README names: collection stays on this computer, and
# GitHub only publishes. `gh` has to be logged in as the repository's owner.
#
# Nothing here touches GitHub's own hourly run: when its schedule works again,
# both ways of collecting file into the same database and agree.
set -eu
cd "$(dirname "$0")/.."

REPO="${1:-nustart0720/dusttrack}"
OWNER="${REPO%%/*}"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"

login="$(gh api user --jq .login)"
if [ "$login" != "$OWNER" ]; then
  echo "gh 现在登录的是 ${login}，不是 ${OWNER}。"
  exit 1
fi

# Settings for git that last as long as this script, added after any the one who
# runs it has set in the environment.
export GIT_CONFIG_COUNT="${GIT_CONFIG_COUNT:-0}"
git_setting() {
  export "GIT_CONFIG_KEY_${GIT_CONFIG_COUNT}=$1"
  export "GIT_CONFIG_VALUE_${GIT_CONFIG_COUNT}=$2"
  export GIT_CONFIG_COUNT=$((GIT_CONFIG_COUNT + 1))
}
git_setting credential.helper ""
git_setting credential.helper '!gh auth git-credential'

state="$(mktemp -d)"
trap 'rm -rf "$state"' EXIT

# A copy of the database here, cut to the last days before it goes over the wire.
if uv run python - "$state/dusttrack.db" <<'PY'
import sqlite3, sys
from app import db
if not db.DB_PATH.exists():
    sys.exit(1)
with sqlite3.connect(db.DB_PATH) as source, sqlite3.connect(sys.argv[1]) as target:
    source.backup(target)
PY
then
  uv run python -m app.hosted --state "$state" --out "$state/site" --no-collect > "$state/run.json"
else
  echo "这台电脑上还没有数据（data/dusttrack.db 不存在）。先用 ./run.sh 采集一阵子。"
  exit 1
fi
latest="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["latest_hour"] or "无")' "$state/run.json")"
echo "带上这台电脑已采集的数据（最新一小时：${latest}）"

blob="$(git hash-object -w "$state/dusttrack.db")"
GIT_INDEX_FILE="$state/index" git update-index --add --cacheinfo 100644,"$blob",dusttrack.db
tree="$(GIT_INDEX_FILE="$state/index" git write-tree)"
commit="$(git commit-tree "$tree" -m "State of $(date -u +%Y-%m-%dT%H:%M:%SZ), from this computer")"
attempt=1
until git push origin "${commit}:refs/heads/state" --force; do
  attempt=$((attempt + 1))
  if [ "$attempt" -gt 4 ]; then
    echo "数据没能推上去（试了 4 次）。网络好了以后重新运行这个脚本。"
    exit 1
  fi
  sleep 5
done

for attempt in 1 2 3 4 5 6 7 8; do
  gh workflow run hosted.yml --ref "$BRANCH" -f collect=false && break
  sleep 5
done
echo "已开始一轮发布：https://github.com/$REPO/actions"
