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

# ---- 2) 拨号计划：先清同名，再整条插入 ----
q "delete from v_dialplans where dialplan_name like 'darling_%';" >/dev/null

ins() { # $1=name $2=order $3=xml（不含外层 include，sync 会自己包）
  xml=$(printf '%s\n' "$3" | sed '/^<include>[[:space:]]*$/d; /^<\/include>[[:space:]]*$/d' )
  q "insert into v_dialplans (dialplan_uuid, domain_uuid, app_uuid, dialplan_context,
        dialplan_name, dialplan_number, dialplan_continue, dialplan_order,
        dialplan_enabled, dialplan_xml, dialplan_description, insert_date)
      values (gen_random_uuid(), '$D', null, '\${domain_name}',
        '$1', '', false, $2, true, \$xml\$$xml\$xml\$, '达令底座', now());" >/dev/null
}

# 2.1 无人接听 → 语音留言（覆盖 10XX 的内部互拨，接不通就进信箱）
ins darling_voicemail 880 '<include>
  <extension name="darling_voicemail" continue="false">
    <condition field="destination_number" expression="^(10[0-9][0-9])$">
      <action application="set" data="call_timeout=25"/>
      <action application="set" data="hangup_after_bridge=true"/>
      <action application="set" data="continue_on_fail=true"/>
      <action application="set" data="vm_profile=default"/>
      <action application="bridge" data="user/${destination_number}@${domain_name}"/>
      <action application="answer"/>
      <action application="sleep" data="600"/>
      <action application="voicemail" data="default ${domain_name} ${destination_number}"/>
    </condition>
  </extension>
</include>'

# 2.2 SIP 短信：MESSAGE 直接投到分机的注册联系地址
ins darling_message 885 '<include>
  <extension name="darling_message" continue="false">
    <condition field="destination_number" expression="^(10[0-9][0-9])$">
      <condition field="${sip_req_method}" expression="^MESSAGE$">
        <action application="set" data="hangup_after_bridge=true"/>
        <action application="set" data="continue_on_fail=false"/>
        <action application="bridge" data="user/${destination_number}@${domain_name}"/>
        <action application="hangup" data="NORMAL_TEMPORARY_FAILURE"/>
      </condition>
    </condition>
  </extension>
</include>'

# 2.3 会议室 8000
ins darling_conference 700 '<include>
  <extension name="darling_conference" continue="false">
    <condition field="destination_number" expression="^8000$">
      <action application="answer"/>
      <action application="sleep" data="300"/>
      <action application="conference" data="8000@default+flags{mintwo|moderator}"/>
    </condition>
  </extension>
</include>'

# 2.4 语音菜单 3000：按 1 找阿哨(1004)、按 2 找阿簿(1005)、按 0 进自己的留言
ins darling_ivr 710 '<include>
  <extension name="darling_ivr" continue="false">
    <condition field="destination_number" expression="^3000$">
      <action application="answer"/>
      <action application="sleep" data="300"/>
      <action application="read" data="1 1 $${sounds_dir}/zh/darling/menu.wav darling_dtmf 5000 # 1"/>
      <condition field="${darling_dtmf}" expression="^1$">
        <action application="transfer" data="1004 XML ${domain_name}"/>
      </condition>
      <condition field="${darling_dtmf}" expression="^2$">
        <action application="transfer" data="1005 XML ${domain_name}"/>
      </condition>
      <condition field="${darling_dtmf}" expression="^0$">
        <action application="voicemail" data="default ${domain_name} ${caller_id_number}"/>
      </condition>
      <action application="playback" data="$${sounds_dir}/zh/darling/bye.wav"/>
      <action application="hangup"/>
    </condition>
  </extension>
</include>'

# 2.5 收传真 9000（T.38 优先，退回音频传真）
ins darling_fax 720 '<include>
  <extension name="darling_fax" continue="false">
    <condition field="destination_number" expression="^9000$">
      <action application="answer"/>
      <action application="sleep" data="500"/>
      <action application="set" data="fax_enable_t38=true"/>
      <action application="set" data="fax_enable_t38_request=true"/>
      <action application="rxfax" data="/var/lib/freeswitch/storage/fax/${strftime(%Y%m%d-%H%M%S)}-${uuid}.tif"/>
      <action application="hangup"/>
    </condition>
  </extension>
</include>'

log "拨号计划：留言/短信/会议/菜单/传真 已写入"

# ---- 3) 目录与权限 ----
mkdir -p /var/lib/freeswitch/storage/fax /var/lib/freeswitch/storage/voicemail
chown -R freeswitch:freeswitch /var/lib/freeswitch/storage 2>/dev/null || true

# ---- 4) 汇总，方便在启动日志里一眼确认 ----
log "分机：$(q "select string_agg(extension, ',') from v_extensions where domain_uuid = '$D'")"
log "留言箱：$(q "select string_agg(voicemail_id::text, ',') from v_voicemails")"
log "拨号计划：$(q "select string_agg(dialplan_name, ',') from v_dialplans where dialplan_name like 'darling_%'")"
# 提前生成拨号计划文件：FS 紧接着就启动，能直接读到，不用等每分钟的同步
php /usr/local/bin/fs-pbx-sync-conf.php >/dev/null 2>&1 || log "sync-conf 预生成失败（不致命，一分钟后会自动补）"

log "完成"
