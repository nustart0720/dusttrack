#!/bin/sh
# Put the project on GitHub as a public repository, with the data this computer
# has collected as its starting state, and let the first run put the page online.
#
#   tools/publish.sh                      nustart0720/dusttrack
#   tools/publish.sh OWNER/REPO
#
# `gh` has to be logged in as OWNER, and with the `workflow` permission, which
# pushing the workflow file needs and a new login does not get on its own:
#   gh auth login --hostname github.com --git-protocol https --web    # choose OWNER in the browser
#   gh auth refresh --hostname github.com --scopes workflow
#   gh auth switch --user OWNER
#
# Running it again only brings the code and the state up to date and starts one
# more run.
set -eu
cd "$(dirname "$0")/.."

REPO="${1:-nustart0720/dusttrack}"
OWNER="${REPO%%/*}"
NAME="${REPO#*/}"
URL="https://github.com/$REPO.git"

login="$(gh api user --jq .login)"
if [ "$login" != "$OWNER" ]; then
  echo "gh 现在登录的是 ${login}，不是 ${OWNER}。先登录并切换到 ${OWNER}："
  echo ""
  echo "  gh auth login --hostname github.com --git-protocol https --web"
  echo "  gh auth switch --user $OWNER"
  exit 1
fi
if ! gh auth status --hostname github.com --active 2>&1 | grep -q "workflow"; then
  echo "gh 的 ${OWNER} 登录没有 workflow 权限，推不了定时任务的文件。补上它："
  echo ""
  echo "  gh auth refresh --hostname github.com --scopes workflow"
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
# Git asks gh for the credentials, of the account that is logged in now, and
# not whatever a keychain may hold from another account. The empty entry makes
# git forget the helpers it found in its configuration files.
git_setting credential.helper ""
git_setting credential.helper '!gh auth git-credential'

# -- the code ---------------------------------------------------------------

if gh repo view "$REPO" >/dev/null 2>&1; then
  if git remote get-url origin >/dev/null 2>&1; then git remote set-url origin "$URL"; else git remote add origin "$URL"; fi
else
  echo "创建公开仓库 $REPO"
  git config user.name "$OWNER"  # the owner's own name, and an address that is theirs and reveals nothing
  git config user.email "$(gh api "users/$OWNER" --jq .id)+$OWNER@users.noreply.github.com"
  git remote remove origin 2>/dev/null || true  # the command below adds it, and an earlier one would be in its way
  gh repo create "$REPO" --public --source=. --remote=origin \
    --description "全国实测空气质量逐小时动图 · hourly measured air quality of China, animated · GitHub Pages + Actions"
fi
branch="$(git rev-parse --abbrev-ref HEAD)"
echo "推送代码：$branch"
git push --set-upstream origin "$branch"

# -- Pages ------------------------------------------------------------------
# The workflow puts the page on Pages, but the job's own token cannot switch
# Pages on for the repository: that takes the owner's login, as here.
pages=""
for attempt in 1 2 3 4 5 6; do
  if pages="$(gh api "repos/$REPO/pages" --jq .html_url 2>/dev/null)"; then break; fi
  if pages="$(gh api -X POST "repos/$REPO/pages" -f build_type=workflow --jq .html_url 2>/dev/null)"; then
    echo "打开 GitHub Pages"
    break
  fi
  sleep 5  # GitHub does not always answer at once
done
if [ -z "$pages" ]; then
  echo "没能打开 GitHub Pages：到仓库的 Settings → Pages，把 Source 选成 GitHub Actions，再运行一次。"
  exit 1
fi

# -- the state --------------------------------------------------------------
# The database as this computer has it, copied while the local service may be
# writing to it. It becomes the one file of the branch `state`.

state="$(mktemp -d)"
trap 'rm -rf "$state"' EXIT
if uv run python - "$state/dusttrack.db" <<'PY'
import sqlite3, sys
from app import db
if not db.DB_PATH.exists():
    sys.exit(1)
with sqlite3.connect(db.DB_PATH) as source, sqlite3.connect(sys.argv[1]) as target:
    source.backup(target)
PY
then
  # What the hosted copy keeps is cut out here already: less to send on a line that may give up.
  uv run python -m app.hosted --state "$state" --out "$state/site" --no-collect > "$state/run.json"
  echo "带上这台电脑已采集的数据，只留最近 $(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["days"])' "$state/run.json") 天"
  blob="$(git hash-object -w "$state/dusttrack.db")"
  GIT_INDEX_FILE="$state/index" git update-index --add --cacheinfo 100644,"$blob",dusttrack.db
  tree="$(GIT_INDEX_FILE="$state/index" git write-tree)"
  commit="$(git commit-tree "$tree" -m "State of $(date -u +%Y-%m-%dT%H:%M:%SZ), from this computer")"
  # A connection may be cut while the state is on its way. What arrived stays
  # there, so the next try has that much less to send.
  attempt=1
  until git push origin "${commit}:refs/heads/state" --force; do
    attempt=$((attempt + 1))
    if [ "$attempt" -gt 4 ]; then
      echo "数据没能推上去（试了 4 次）。网络好了以后重新运行这个脚本。"
      exit 1
    fi
    sleep 5
  done
else
  echo "这台电脑上还没有数据：第一轮从零开始"
fi

# -- the first run ----------------------------------------------------------
# It only writes the page from the state, so the site is online at once. The
# readings are collected from :59 on, or by a run started by hand without
# `collect=false`.

started=false
for attempt in 1 2 3 4 5 6 7 8; do
  if gh workflow run hosted.yml --ref "$branch" -f collect=false; then started=true; break; fi
  sleep 5  # GitHub needs a moment to see a workflow that was just pushed, and does not always answer at once
done
if ! $started; then
  echo "代码和状态都已推送，但没能触发这一轮运行：到 Actions 页面手动点 Run workflow。"
  exit 1
fi
echo ""
echo "  动作记录：  https://github.com/$REPO/actions"
echo "  网页：      https://$OWNER.github.io/$NAME/"
echo ""
gh run list --workflow hosted.yml --limit 1 || true
