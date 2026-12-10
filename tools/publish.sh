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

# Git asks gh for the credentials, of the account that is logged in now, and
# not whatever a keychain may hold from another account. The empty entry makes
# git forget the helpers it found in its configuration files. The two entries
# come after any that the one who runs this has already set.
count="${GIT_CONFIG_COUNT:-0}"
export GIT_CONFIG_COUNT=$((count + 2))
export "GIT_CONFIG_KEY_${count}=credential.helper"
export "GIT_CONFIG_VALUE_${count}="
export "GIT_CONFIG_KEY_$((count + 1))=credential.helper"
export "GIT_CONFIG_VALUE_$((count + 1))=!gh auth git-credential"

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

# -- the state --------------------------------------------------------------
# The database as this computer has it, copied while the local service may be
# writing to it. It becomes the one file of the branch `state`; the first run
# keeps the last five days of it.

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
  echo "带上这台电脑已采集的数据"
  blob="$(git hash-object -w "$state/dusttrack.db")"
  GIT_INDEX_FILE="$state/index" git update-index --add --cacheinfo 100644,"$blob",dusttrack.db
  tree="$(GIT_INDEX_FILE="$state/index" git write-tree)"
  commit="$(git commit-tree "$tree" -m "State of $(date -u +%Y-%m-%dT%H:%M:%SZ), from this computer")"
  git push origin "${commit}:refs/heads/state" --force
else
  echo "这台电脑上还没有数据：第一轮从零开始"
fi

# -- the first run ----------------------------------------------------------
# It only writes the page from the state, so the site is online at once. The
# readings are collected from :59 on, or by a run started by hand without
# `collect=false`.

started=false
for attempt in 1 2 3 4 5; do
  if gh workflow run hosted.yml --ref "$branch" -f collect=false; then started=true; break; fi
  sleep 3  # GitHub needs a moment to see a workflow that was just pushed
done
if ! $started; then
  echo "代码和状态都已推送，但没能触发第一轮运行：到 Actions 页面手动点 Run workflow。"
  exit 1
fi
echo ""
echo "  动作记录：  https://github.com/$REPO/actions"
echo "  网页：      https://$OWNER.github.io/$NAME/     （第一轮跑完一分钟左右后可访问）"
echo ""
gh run list --workflow hosted.yml --limit 1
