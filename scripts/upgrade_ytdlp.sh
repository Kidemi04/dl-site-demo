#!/bin/bash
# upgrade_ytdlp.sh — 每周自动升级 yt-dlp，跑冒烟测试，失败立即回滚并告警。
#
# 用法（cron 示例，每周日 04:30）：
#   30 4 * * 0 /home/ubuntu/projects/dl-site/scripts/upgrade_ytdlp.sh >> /home/ubuntu/projects/dl-site/logs/ytdlp_upgrade.log 2>&1
set -uo pipefail

DIR=${DEPLOY_DIR:-/home/ubuntu/projects/dl-site}
PYTHON=${DEPLOY_PYTHON:-$DIR/venv/bin/python}
export PATH=/home/ubuntu/.deno/bin:$PATH

log() { echo "$(date '+%F %T') [ytdlp-upgrade] $*"; }
notify() { [ -x "$DIR/scripts/notify.sh" ] && "$DIR/scripts/notify.sh" "$*" >/dev/null 2>&1 || true; }

cd "$DIR" || exit 1
prev=$("$PYTHON" -c 'import yt_dlp; print(yt_dlp.version.__version__)' 2>/dev/null || echo "")
if [ -z "$prev" ]; then
  log "ERROR: failed to detect current yt-dlp version"
  exit 1
fi
log "current yt-dlp=$prev"

if ! "$PYTHON" -m pip install -q -U yt-dlp; then
  log "ERROR: pip install -U yt-dlp failed"
  notify "⚠️ yt-dlp 自动升级失败（pip 报错，保留 $prev）"
  exit 1
fi

curr=$("$PYTHON" -c 'import yt_dlp; print(yt_dlp.version.__version__)' 2>/dev/null || echo "")
if [ "$curr" = "$prev" ]; then
  log "already up to date ($curr)"
  exit 0
fi
log "upgraded $prev -> $curr; running smoke test"

result=$(timeout 300 "$PYTHON" "$DIR/scripts/smoke.py" 2>/dev/null | tail -n 1 || true)
log "smoke: ${result:-no output}"
case $result in
  *❌*|"")
    log "smoke failed; rolling back to $prev"
    "$PYTHON" -m pip install -q "yt-dlp==$prev" || true
    notify "⚠️ yt-dlp $prev → $curr 冒烟未通过（${result:-无输出}），已自动回滚到 $prev"
    exit 1
    ;;
esac

log "yt-dlp $prev -> $curr verified ok"
