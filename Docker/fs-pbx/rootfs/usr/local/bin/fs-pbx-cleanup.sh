#!/bin/sh
# 每日清理：录音 / CDR / 留言 / 传真队列 / 交易记录 / 缓存 / 临时文件 / 日志。
# 由 crond 每天 03:30 调用，也可手动跑：docker exec fs-pbx fs-pbx-cleanup.sh
#
# 保留天数全部由环境变量控制，默认值在 Dockerfile 里：
#   FPBX_KEEP_RECORDINGS_DAYS=30  录音文件 + v_recordings
#   FPBX_KEEP_CDR_DAYS=30         通话记录 v_xml_cdr
#   FPBX_KEEP_VOICEMAIL_DAYS=30   语音留言文件 + v_voicemails
#   FPBX_KEEP_MISC_DAYS=30        传真队列 / 数据库事务记录
set -u

# s6 会把容器环境变量搬走，这里补回来（同 bootstrap）
if [ -d /var/run/s6/container_environment ]; then
  for f in /var/run/s6/container_environment/FPBX_*; do
    [ -f "$f" ] && export "$(basename "$f")=$(cat "$f")"
  done
fi

RD=${FPBX_KEEP_RECORDINGS_DAYS:-30}
CD=${FPBX_KEEP_CDR_DAYS:-30}
VD=${FPBX_KEEP_VOICEMAIL_DAYS:-30}
MD=${FPBX_KEEP_MISC_DAYS:-30}
SD=${FPBX_KEEP_SMS_DAYS:-30}

DB_HOST=${FPBX_DB_HOST:-127.0.0.1}
DB_NAME=${FPBX_DB_NAME:-fusionpbx}
DB_USER=${FPBX_DB_USER:-fusionpbx}
DB_PASS=${FPBX_DB_PASS:-fpbx_local_only}

REC_DIR=/var/lib/freeswitch/recordings
VM_DIR=/var/lib/freeswitch/storage/voicemail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

export PGPASSWORD="$DB_PASS"
q() { psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -qtAX -c "$1" 2>/dev/null; }

log "开始清理（录音 ${RD} 天 / CDR ${CD} 天 / 留言 ${VD} 天 / 短信 ${SD} 天）"

# ---- 1) 通话录音：先删文件，再删记录 ----
if [ -d "$REC_DIR" ]; then
  n=$(find "$REC_DIR" -type f \( -name '*.wav' -o -name '*.mp3' -o -name '*.ogg' \) -mtime +"$RD" -print 2>/dev/null | wc -l)
  find "$REC_DIR" -type f \( -name '*.wav' -o -name '*.mp3' -o -name '*.ogg' \) -mtime +"$RD" -delete 2>/dev/null
  find "$REC_DIR" -mindepth 1 -type d -empty -delete 2>/dev/null
  log "录音：删除 $n 个文件"
fi
r=$(q "DELETE FROM v_recordings WHERE insert_date < now() - interval '$RD days'; SELECT 'ok';")
log "录音记录：$([ -n "$r" ] && echo 已清理 || echo 跳过（表不存在或无权限）)"

# ---- 2) 通话详单 ----
r=$(q "DELETE FROM v_xml_cdr WHERE start_stamp < now() - interval '$CD days'; SELECT 'ok';")
log "CDR：$([ -n "$r" ] && echo 已清理 || echo 跳过)"

# ---- 3) 语音留言 ----
if [ -d "$VM_DIR" ]; then
  n=$(find "$VM_DIR" -type f -mtime +"$VD" -print 2>/dev/null | wc -l)
  find "$VM_DIR" -type f -mtime +"$VD" -delete 2>/dev/null
  find "$VM_DIR" -mindepth 2 -type d -empty -delete 2>/dev/null
  log "留言：删除 $n 个文件"
fi
r=$(q "DELETE FROM v_voicemails WHERE insert_date < now() - interval '$VD days'; SELECT 'ok';")
log "留言记录：$([ -n "$r" ] && echo 已清理 || echo 跳过)"

# ---- 4) 其他增长表 ----
q "DELETE FROM v_fax_queue WHERE insert_date < now() - interval '$MD days';" >/dev/null
q "DELETE FROM v_database_transactions WHERE insert_date < now() - interval '$MD days';" >/dev/null
q "DELETE FROM v_email_queue WHERE insert_date < now() - interval '$MD days';" >/dev/null
log "传真队列 / 事务 / 邮件队列：已按 ${MD} 天清理"

# ---- 5) 回收空间（只 VACUUM，不 VACUUM FULL：不锁表、不临时翻倍占盘）----
for t in v_xml_cdr v_recordings v_voicemails v_fax_queue v_database_transactions; do
  q "VACUUM ANALYZE $t;" >/dev/null
done
log "VACUUM 完成"

# ---- 6) 缓存与临时文件 ----
rm -rf /var/cache/fusionpbx/* 2>/dev/null
# 语音助手每轮都会留下 输入/16k/回复 三个 wav，不清会一直涨
find /tmp/ai -type f -atime +1 -delete 2>/dev/null
# 没投递出去的 CDR 副本（面板挂掉时才会产生）
find /var/log/freeswitch/xml_cdr -type f -mtime +7 -delete 2>/dev/null
find /tmp -maxdepth 2 -type f -atime +7 -delete 2>/dev/null
log "缓存与 /tmp 已清"

# ---- 7) 日志轮转 ----
# 主日志按体积切走，逻辑统一在 fs-pbx-logrotate.sh（crond 每小时也会跑一次）。
# 这里只是每天早起时补一刀，保证即便 crond 出错，日志也不会整宿无上限地涨。
/usr/local/bin/fs-pbx-logrotate.sh >/dev/null 2>&1 || true

# 几个自写脚本的小日志，超过 2MB 直接清空（内容只有最近一次结果，没有追溯价值）
for f in /var/log/fs-pbx-cleanup.log /var/log/fs-pbx-sync.log \
         /var/log/fs-pbx-net.log /var/log/fs-pbx-logrotate.log \
         /var/log/freeswitch/pbx-sms.log; do
  [ -f "$f" ] || continue
  sz=$(wc -c < "$f" 2>/dev/null || echo 0)
  if [ "$sz" -gt 2097152 ]; then
    : > "$f"
    log "已清空 $f"
  fi
done

# ---- 6.5) SIP 短信记录（只记文字，其他类型只有元数据）----
r=$(q "DELETE FROM v_pbx_sms WHERE created_at < now() - interval '$SD days'; SELECT 'ok';")
log "短信记录：$([ -n "$r" ] && echo 已清理 || echo 跳过（表不存在）)"

# ---- 8) 汇总 ----
log "磁盘：$(df -h /var/lib/freeswitch 2>/dev/null | tail -1 | awk '{print $3" used / "$4" avail"}')  数据库：$(q "SELECT pg_size_pretty(pg_database_size('$DB_NAME'));")"
log "清理结束"
