#!/bin/sh
# FreeSWITCH 日志按体积轮转。
# 由 crond 每小时调一次（/etc/crontabs/root），bootstrap 启动后也兜底跑一次。
#
# 为什么单独一个脚本：
#   cleanup.sh 一天只跑一次，跨不过突发流量 —— 2026-12 实测被境外 SIP 扫描器
#   （188.165.250.124 每 2 秒一个假号码）刷到 928MB 单文件，直接把容器可写层吃满。
#   这里按小时看体积，单个文件永远不超过 FPBX_LOG_MAX_MB。
#
# 轮转方式：老文件改名 -> 建新空文件 -> fsctl send_sighup 让 FS 重新打开句柄。
#   不能只 truncate：FS 内部的文件偏移不重置，继续写会在开头留一个大空洞，
#   文件看起来是 0 字节，实际仍占着几百兆，du 不降。
#   send_sighup 失败时 FS 还在写改名后的旧 inode，脚本会明确告警，不要忽略。
set -u

LOGDIR=${FPBX_LOG_DIR:-/var/log/freeswitch}
MAXMB=${FPBX_LOG_MAX_MB:-64}
KEEP=${FPBX_LOG_KEEP:-4}
MAXB=$((MAXMB * 1024 * 1024))

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

[ "$KEEP" -lt 1 ] && KEEP=1

[ -d "$LOGDIR" ] || exit 0

rotated=0
for f in "$LOGDIR"/*.log; do
  [ -f "$f" ] || continue
  sz=$(wc -c < "$f" 2>/dev/null || echo 0)
  [ "$sz" -lt "$MAXB" ] && continue

  # 由老到新依次后移：.N-1 -> .N ... .1 -> .2
  i=$KEEP
  while [ "$i" -gt 1 ]; do
    prev=$((i - 1))
    [ -f "$f.$prev" ] && mv -f "$f.$prev" "$f.$i"
    i=$prev
  done
  mv -f "$f" "$f.1"
  : > "$f"
  chown freeswitch:freeswitch "$f" 2>/dev/null || true
  chmod 640 "$f" 2>/dev/null || true
  log "轮转 $(basename "$f")：$((sz / 1024 / 1024))MB -> .1（保留 $KEEP 份，上限 ${MAXMB}MB/份）"
  rotated=1
done

if [ "$rotated" = "1" ]; then
  if fs_cli -x "fsctl send_sighup" >/dev/null 2>&1; then
    log "已通知 FreeSWITCH 重新打开日志句柄"
  else
    log "警告：fs_cli 调用失败，FreeSWITCH 仍在写旧 inode，请检查 event_socket"
  fi
fi

total=$(du -sh "$LOGDIR" 2>/dev/null | awk '{print $1}')
log "当前 ${LOGDIR} 合计 ${total:-?}"
