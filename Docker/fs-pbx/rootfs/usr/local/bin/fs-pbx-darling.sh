#!/bin/sh
# 达令底座：把 FusionPBX 默认没开、但对"电话秘书"有用的能力一次配齐。
#
# 设计原则：
#   1. 只写数据库，不碰 /etc/freeswitch —— 拨号计划每分钟由 sync-conf 从库里重建，
#      往目录里放文件会被删掉，还可能出现重复路由。
#   2. 幂等：按 dialplan_name 先删后插，重复跑不会增生。
#   3. 只改"空着的"字段，已经在用的分机设置不覆盖。
#
# 由 s6 的 darling 服务在 bootstrap 之后、freeswitch 之前执行一次。
set -u

# s6 会把 -e 环境变量搬走，这里补回来
if [ -d /var/run/s6/container_environment ]; then
  for f in /var/run/s6/container_environment/FPBX_*; do
    [ -f "$f" ] && export "$(basename "$f")=$(cat "$f")"
  done
fi

DB_HOST=${FPBX_DB_HOST:-127.0.0.1}
DB_NAME=${FPBX_DB_NAME:-fusionpbx}
DB_USER=${FPBX_DB_USER:-fusionpbx}
DB_PASS=${FPBX_DB_PASS:-fpbx_local_only}
DOMAIN=${FPBX_DOMAIN:-}
export PGPASSWORD="$DB_PASS"

log() { echo "[darling] $*"; }

q() { psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -qtAX -c "$1" 2>&1; }

# 等数据库和 FusionPBX 初始化完成（bootstrap 已经跑过，这里再兜一层）
i=0
while [ $i -lt 60 ]; do
  r=$(q "select count(*) from v_domains" || true)
  case "$r" in ''|*ERROR*|*error*) i=$((i+1)); sleep 2 ;; *) break ;; esac
done

# 域：优先用 FPBX_DOMAIN，没给就取第一个启用的域
if [ -n "$DOMAIN" ]; then
  D=$(q "select domain_uuid from v_domains where domain_name = '$DOMAIN' and domain_enabled = true limit 1")
else
  D=$(q "select domain_uuid from v_domains where domain_enabled = true order by domain_name limit 1")
  DOMAIN=$(q "select domain_name from v_domains where domain_enabled = true order by domain_name limit 1")
fi
if [ -z "${D:-}" ]; then
  log "没有可用的域，跳过"
  exit 0
fi
log "域：$DOMAIN ($D)"

# ---- 1) 分机：开录音、给合理振铃时长 ----
q "update v_extensions set user_record = 'all'
     where domain_uuid = '$D' and (user_record is null or user_record = '');" >/dev/null
q "update v_extensions set call_timeout = 25
     where domain_uuid = '$D' and (call_timeout is null or call_timeout = '' or call_timeout::text = '0');" >/dev/null
log "分机：录音=all，振铃=25 秒"

# ---- 拨号计划：按名字幂等重建（先删同名再插，重复启动不增生）----
q "delete from v_dialplans where dialplan_name in ('darling_message','darling_conference','darling_ivr','darling_fax','darling_voicemail');" >/dev/null

ins() { # $1=name $2=order $3=xml（不含外层 include，sync 会自己包）
  xml=$(printf '%s\n' "$3" | sed '/^<include>[[:space:]]*$/d; /^<\/include>[[:space:]]*$/d' )
  q "delete from v_dialplans where dialplan_name = '$1';" >/dev/null
  q "insert into v_dialplans (dialplan_uuid, domain_uuid, app_uuid, dialplan_context,
        dialplan_name, dialplan_number, dialplan_continue, dialplan_order,
        dialplan_enabled, dialplan_xml, dialplan_description, insert_date)
      values (gen_random_uuid(), '$D', null, '\${domain_name}',
        '$1', '', false, $2, true, \$xml\$$xml\$xml\$, 'fs-pbx 基础拨号规则', now());" >/dev/null
}

# 2.0 拒绝未认证的外部呼叫 —— 排在所有规则最前（order=1）
#
# 为什么加：撞库没成功不代表没风险。未认证的 INVITE 一旦进了 dialplan，
# 就能试出哪个号码存在、能触发回铃、能消耗并发。这一条把它们挡在入口。
#
# 为什么这么写条件：
#   外层判"有真实来源 IP" —— 内部 bridge / originate 时 sip_network_ip 为空，
#     不会命中，所以内部转接、留言、IVR 都不受影响；
#   内层判"未认证" —— 注册用户拨号时 sip_authorized=true，不命中。
#   两层都命中才是"从外面进来、又没过认证"的呼叫，直接挂断。
# 将来接中继：中继来源会命中 ACL 白名单，sip_authorized 为 true，同样不受影响。
ins pbx_reject_unauth 1 '<include>
  <extension name="pbx_reject_unauth" continue="false">
    <condition field="${sip_network_ip}" expression="^([0-9]{1,3}\.){3}[0-9]{1,3}$">
      <condition field="${sip_authorized}" expression="^(false|)$">
        <action application="log" data="WARNING UNAUTH_REJECT src=${sip_network_ip} dst=${destination_number}"/>
        <action application="hangup" data="CALL_REJECTED"/>
      </condition>
    </condition>
  </extension>
</include>'

#


# 2.2 SIP 短信：任意两个分机之间互发，文字 / 图片 / 语音 / 文件都原样透传。
#     走 MESSAGE，bridge 到目标分机的注册联系地址；对方没注册就回临时失败。
ins sip_message 885 '<include>
  <extension name="sip_message" continue="false">
    <condition field="destination_number" expression="^(\d{3,10})$">
      <condition field="${sip_req_method}" expression="^MESSAGE$">
        <action application="lua" data="/usr/local/lua/pbx_sms_log.lua"/>
        <action application="set" data="hangup_after_bridge=true"/>
        <action application="set" data="continue_on_fail=false"/>
        <action application="bridge" data="user/${destination_number}@${domain_name}"/>
        <action application="hangup" data="NORMAL_TEMPORARY_FAILURE"/>
      </condition>
    </condition>
  </extension>
</include>'

# 2.3 外线：拨 9 + 号码，去掉前缀 9 后整串原样送下一级交换机（网关名固定 trunk）。
#     号码格式、是否加 0、归属地一律不在这里判断，交给对端。
#     没配网关时 bridge 直接 INVALID_GATEWAY，播一句"暂时无法接通"就挂断；
#     哪天把运营商账号填进 trunk 并注册成功，这条规则一个字都不用改就自动生效。
ins outbound_9 200 '<include>
  <extension name="outbound_9" continue="false">
    <condition field="destination_number" expression="^9(\d{3,18})$">
      <action application="set" data="hangup_after_bridge=true"/>
      <action application="set" data="continue_on_fail=true"/>
      <action application="set" data="sip_h_Max-Forwards=69"/>
      <action application="bridge" data="sofia/gateway/trunk/$1"/>
      <action application="answer"/>
      <action application="sleep" data="500"/>
      <action application="playback" data="/usr/share/freeswitch/sounds/zh/pbx-voice/vm-unavailable.wav"/>
      <action application="hangup" data="NO_ROUTE_DESTINATION"/>
    </condition>
  </extension>
</include>'

# ---- 3) 目录与权限 ----
mkdir -p /var/lib/freeswitch/storage/fax /var/lib/freeswitch/storage/voicemail
chown -R freeswitch:freeswitch /var/lib/freeswitch/storage 2>/dev/null || true

# ---- 4) 汇总，方便在启动日志里一眼确认 ----
log "分机：$(q "select string_agg(extension, ',') from v_extensions where domain_uuid = '$D'")"
log "留言箱：$(q "select string_agg(voicemail_id::text, ',') from v_voicemails")"
log "拨号计划：$(q "select string_agg(dialplan_name, ',') from v_dialplans where dialplan_name in ('pbx_reject_unauth','sip_message','outbound_9')")"
# 提前生成拨号计划文件：FS 紧接着就启动，能直接读到，不用等每分钟的同步
php /usr/local/bin/fs-pbx-sync-conf.php >/dev/null 2>&1 || log "sync-conf 预生成失败（不致命，一分钟后会自动补）"

log "完成"
