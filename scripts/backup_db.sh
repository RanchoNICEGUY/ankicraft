#!/usr/bin/env bash
# ==============================================================================
# Anki 小工坊 · 每日数据库热备份
#
# 为什么需要它：
#   线上所有资产（用户、积分余额、订单交易记录、卡密）都在**单个**
#   SQLite 文件 /opt/ankicraft/data/app.db 里。服务器磁盘异常、
#   docker 卷误删、或一次手滑的 rm，都会造成**不可逆**的资损。
#   这不是性能优化，是防灾生命线。
#
# 为什么用 sqlite3 .backup 而不是 cp：
#   app.db 在运行时随时可能被写入。`cp` 是文件级拷贝，若恰好在
#   写入过程中执行，会拷到**撕裂的快照**——文件能打开，但内容损坏，
#   而且往往在需要恢复的那一天才发现。
#   `.backup` 走 SQLite 官方在线备份 API，会正确处理并发写入
#   （必要时自动重试），产出的是一个**事务一致**的完整副本。
#
# 用法：
#   手动跑一次：  bash scripts/backup_db.sh
#   看备份列表：  bash scripts/backup_db.sh --list
#   Cron（每日 04:17）：见 scripts/backup_cron.txt
#
# 退出码：0 成功 / 1 失败（便于 cron 与监控判断）
# ==============================================================================
set -uo pipefail

DB_PATH="${DB_PATH:-/opt/ankicraft/data/app.db}"
BACKUP_DIR="${BACKUP_DIR:-/opt/backup}"
KEEP_DAYS="${KEEP_DAYS:-14}"

DATE_TAG="$(date +%F)"
STAMP="$(date '+%F %T')"
OUT="${BACKUP_DIR}/app_${DATE_TAG}.db"

# ---- 钉钉告警（复用平台已有的「购买通知」webhook）---------------------------
# 从 .env 读，避免把 webhook 硬编码进脚本
ENV_FILE="${ENV_FILE:-/opt/ankicraft/.env}"
DINGTALK_WEBHOOK=""
if [ -f "$ENV_FILE" ]; then
  DINGTALK_WEBHOOK="$(grep -E '^DINGTALK_WEBHOOK=' "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
fi

# 关键词必须含「购买通知」，否则钉钉自定义机器人会拒收（平台约定）
notify() {
  local title="$1"; shift
  local text="$1"
  [ -z "$DINGTALK_WEBHOOK" ] && return 0
  local body
  body=$(printf '{"msgtype":"markdown","markdown":{"title":"%s","text":"%s"}}' \
          "$title" "$(printf '%s' "$text" | sed 's/"/\\"/g')")
  curl -s -m 10 -H 'Content-Type: application/json' \
       -d "$body" "$DINGTALK_WEBHOOK" >/dev/null 2>&1 || true
}

# ---- --list：列出已有备份 ----------------------------------------------------
if [ "${1:-}" = "--list" ]; then
  echo "备份目录：$BACKUP_DIR"
  if [ -d "$BACKUP_DIR" ]; then
    ls -lh "$BACKUP_DIR"/app_*.db 2>/dev/null || echo "  （暂无备份）"
    echo "总计：$(ls -1 "$BACKUP_DIR"/app_*.db 2>/dev/null | wc -l | tr -d ' ') 个"
  else
    echo "  ❌ 目录不存在"
  fi
  exit 0
fi

# ---- 前置检查 ----------------------------------------------------------------
mkdir -p "$BACKUP_DIR"

if [ ! -f "$DB_PATH" ]; then
  echo "[$STAMP] ❌ 源库不存在：$DB_PATH"
  notify "Anki 备份失败" "**备份失败** ⚠️\n\n源库不存在：\`$DB_PATH\`\n请检查 docker 卷是否正常挂载。"
  exit 1
fi

# 源库大小（用于对比，判断是否异常缩水）
SRC_SIZE=$(stat -c '%s' "$DB_PATH" 2>/dev/null || echo 0)

# ---- 执行热备份 --------------------------------------------------------------
# 清理当天已存在的同名文件，避免 .backup 因目标存在而报错
rm -f "$OUT"

# 用宿主机 python3 的 sqlite3 模块做 .backup（而非 sqlite3 命令行）。
# 原因：服务器最小化安装没有 sqlite3 可执行文件（sqlite3: command not found），
# 但 python3 + 标准库 sqlite3 模块一定存在。二者底层走的是同一个
# SQLite 在线备份 API，事务一致性保证完全相同。
if ! python3 - "$DB_PATH" "$OUT" <<'PYEOF'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
conn = sqlite3.connect(src)
try:
    bck = sqlite3.connect(dst)
    try:
        conn.backup(bck)
    finally:
        bck.close()
finally:
    conn.close()
PYEOF
then
  echo "[$STAMP] ❌ 备份失败：python3 .backup 执行出错"
  notify "Anki 备份失败" "**备份失败** ⚠️\n\n源库：\`$DB_PATH\`\n错误：python3 .backup 执行失败，请检查日志。"
  exit 1
fi

# ---- 校验备份可用性（关键：备份文件本身必须能通过完整性检查）------------------
# 一个"生成了但已损坏"的备份比没有备份更危险——它会给你虚假的安全感。
INTEGRITY="$(python3 -c "
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
print(c.execute('PRAGMA integrity_check;').fetchone()[0])
c.close()
" "$OUT" 2>/dev/null)"

if [ "$INTEGRITY" != "ok" ]; then
  echo "[$STAMP] ❌ 备份完整性校验未通过：$OUT（返回：${INTEGRITY:-空}）"
  notify "Anki 备份异常" "**备份损坏** ⚠️\n\n文件已生成但未通过 \`PRAGMA integrity_check\`：\n\`$OUT\`\n\n请立即人工介入。"
  rm -f "$OUT"
  exit 1
fi

OUT_SIZE=$(stat -c '%s' "$OUT" 2>/dev/null || echo 0)

# ---- 关键表行数快照（证明备份里确实有数据，不只是个空壳）-----------------------
ROWS=""
for t in users orders; do
  n=$(python3 -c "
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
try:
    print(c.execute('SELECT COUNT(*) FROM ' + sys.argv[2]).fetchone()[0])
except Exception:
    print('?')
c.close()
" "$OUT" "$t" 2>/dev/null)
  ROWS="${ROWS}${t}=${n} "
done

# ---- 清理超期备份 ------------------------------------------------------------
DELETED=$(find "$BACKUP_DIR" -maxdepth 1 -name 'app_*.db' -type f -mtime "+${KEEP_DAYS}" -print -delete 2>/dev/null | wc -l | tr -d ' ')
TOTAL=$(ls -1 "$BACKUP_DIR"/app_*.db 2>/dev/null | wc -l | tr -d ' ')

# ---- 汇总输出 ----------------------------------------------------------------
echo "[$STAMP] ✅ 备份成功"
echo "   源库：$DB_PATH  (${SRC_SIZE} 字节)"
echo "   备份：$OUT  (${OUT_SIZE} 字节)"
echo "   行数：$ROWS"
echo "   保留：${TOTAL} 个（已清理 ${DELETED} 个超 ${KEEP_DAYS} 天的）"

# 备份明显小于源库 30% → 可疑（可能是 .backup 中途出问题）
WARN=""
if [ "$SRC_SIZE" -gt 0 ] && [ "$OUT_SIZE" -lt $((SRC_SIZE * 70 / 100)) ]; then
  WARN="\n\n⚠️ **体积异常**：备份比源库小 30% 以上，请人工核对。"
fi

notify "Anki 备份完成" "**每日备份已完成** ✅\n\n源库：\`$(basename "$DB_PATH")\`（${SRC_SIZE} 字节）\n备份：\`app_${DATE_TAG}.db\`（${OUT_SIZE} 字节）\n数据：${ROWS}\n保留：${TOTAL} 份 / 上限 ${KEEP_DAYS} 天${WARN}"

exit 0
