#!/bin/sh
# fs-pbx-net-conf —— 公网部署所需的两项 FreeSWITCH 配置，幂等，随时可跑。
#
# 这套镜像按「公网单机」交付，所以下面两件事都默认按公网处理：
#
#   1) 入站来源限制（SIP 403 的元凶）
#      镜像里 internal profile 是 apply-inbound-acl=domains，acl.conf.xml 的
#      domains 列表只有一条 <node type="allow" domain="$${domain}"/>。FPBX_DOMAIN
#      是 IP 时这条解析不出东西，等于「没规则」，FS 退回要求认证，内网能注册；
#      一旦域是能解析的域名，这条就变成「只放行域名解析出来的那个 IP」，任何
#      外部话机在认证之前就被 403 拒掉。
#      -> 默认把 apply-inbound-acl 整条关掉：所有来源一律走 SIP 认证，
#         既不 403，也不会像「白名单 0.0.0.0/0」那样把全世界当成免认证可信来源。
#
#   2) 公网地址通告
#      SDP 和 Contact 里的地址来自 vars.xml 的 external_rtp_ip / external_sip_ip，
#      默认是 $${local_ip_v4}。公网机器上本机网卡就是公网 IP，自动用上；
#      如果本机是内网地址（NAT 后面），必须显式给 FPBX_PUBLIC_IP，否则
#      表现为「注册得上、能打通、听不到声音」。
#
# 环境变量：
#   FPBX_PUBLIC_IP=auto（默认） 本机公网 IP 自动识别；内网地址则沿用 local_ip_v4
#   FPBX_PUBLIC_IP=1.2.3.4      显式指定（NAT / 端口映射场景必填）
#   FPBX_PUBLIC_IP=local        强制用 local_ip_v4
#   FPBX_SIP_ACL=auth（默认）   关闭来源白名单，所有来源都要 SIP 认证
#   FPBX_SIP_ACL=1.2.3.0/24     只信任这些网段（免认证），其余要求认证
#   FPBX_SIP_ACL=domains        信任域名解析出的 IP（免认证）
set -e

CONF=/etc/freeswitch
ACL="$CONF/autoload_configs/acl.conf.xml"
VARS="$CONF/vars.xml"

[ -d "$CONF" ] || exit 0

is_private() {
  case "$1" in
    10.*|127.*|169.254.*|192.168.*) return 0 ;;
    172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) return 0 ;;
    *) return 1 ;;
  esac
}

# ---------- 1) 入站 ACL ----------
# 关键：FreeSWITCH 里 apply-inbound-acl 命中 = 视同「已认证」，直接信任。
# 所以公网部署不能把白名单开成 0.0.0.0/0 —— 那等于谁都能免密呼叫。
# 正确做法是把这条白名单参数关掉：所有来源一律走 SIP 认证（用户名+密码）。
MODE=${FPBX_SIP_ACL:-auth}
NODES=""
TRUST_MODE=0     # 1 = 保留白名单（白名单内免认证）
case "$MODE" in
  ''|auth|open|any|public|all)
    NODES='<node type="allow" domain="$${domain}"/>'
    DESC="关闭来源白名单，所有来源都必须 SIP 认证"
    ;;
  domains)
    NODES='<node type="allow" domain="$${domain}"/>'
    TRUST_MODE=1
    DESC="信任域名解析出的 IP（免认证），其余要求认证"
    ;;
  *)
    for c in $(echo "$MODE" | tr ',;' '  '); do
      NODES="$NODES<node type=\"allow\" cidr=\"$c\"/>"
    done
    TRUST_MODE=1
    DESC="信任 $MODE（免认证），其余要求认证"
    ;;
esac

# 1a) 白名单内容
if [ -f "$ACL" ]; then
  TMP=$(mktemp)
  if grep -q '<list name="domains"' "$ACL"; then
    awk -v nodes="$NODES" '
      /<list name="domains"/ {
        print
        print "      <!-- fs-pbx: 由 FPBX_SIP_ACL 生成，改这里请改环境变量 -->"
        print "      " nodes
        skip = 1
        next
      }
      skip == 1 && /<\/list>/ { print; skip = 0; next }
      skip == 1 { next }
      { print }
    ' "$ACL" > "$TMP"
  else
    awk -v nodes="$NODES" '
      /<\/network-lists>/ && !done {
        print "    <list name=\"domains\" default=\"deny\">"
        print "      <!-- fs-pbx: 由 FPBX_SIP_ACL 生成 -->"
        print "      " nodes
        print "    </list>"
        done = 1
      }
      { print }
    ' "$ACL" > "$TMP"
  fi
  if ! cmp -s "$TMP" "$ACL"; then
    cat "$TMP" > "$ACL"
    chmod 644 "$ACL" 2>/dev/null || true
    ACL_CHANGED=1
  fi
  rm -f "$TMP"
fi

# 1b) profile 上的 apply-inbound-acl 开关
for P in "$CONF/sip_profiles/internal.xml" "$CONF/sip_profiles/external.xml"; do
  [ -f "$P" ] || continue
  OLDSUM=$(md5sum "$P" | cut -d' ' -f1)
  if [ "$TRUST_MODE" = "1" ]; then
    # 恢复/改为引用 domains 列表（白名单内免认证）
    if grep -q '<param name="apply-inbound-acl"' "$P"; then
      sed -i 's#<param name="apply-inbound-acl"[^>]*>#<param name="apply-inbound-acl" value="domains"/>#' "$P"
    else
      sed -i 's#<param name="apply-nat-acl"#<param name="apply-inbound-acl" value="domains"/>\n    <param name="apply-nat-acl"#' "$P"
    fi
    grep -q '<param name="apply-inbound-acl"' "$P" || \
      sed -i 's#</settings>#  <param name="apply-inbound-acl" value="domains"/>\n  </settings>#' "$P"
  else
    # 关掉：注释掉整行，所有来源一律要求认证
    sed -i 's#^\([[:space:]]*\)<param name="apply-inbound-acl"[^>]*>#\1<!-- fs-pbx: 关闭来源白名单，全部要求 SIP 认证 -->#' "$P"
  fi
  NEWSUM=$(md5sum "$P" | cut -d' ' -f1)
  if [ "$OLDSUM" != "$NEWSUM" ]; then
    PROF_CHANGED=1
  fi
done

# 1c) 关掉白名单之后，认证就是唯一门槛，必须确保 internal profile 真的要求认证。
#     它的 auth-calls 取的是 $${internal_auth_calls}，这个变量在 FusionPBX 的默认
#     设置里缺失时会被展开成空，等于「谁都能打进来」。这里显式钉死为 true。
if [ "$TRUST_MODE" = "0" ]; then
  INTP="$CONF/sip_profiles/internal.xml"
  if [ -f "$INTP" ]; then
    OS=$(md5sum "$INTP" | cut -d' ' -f1)
    sed -i 's#<param name="auth-calls"[^>]*/>#<param name="auth-calls" value="true"/>#' "$INTP"
    NS=$(md5sum "$INTP" | cut -d' ' -f1)
    if [ "$OS" != "$NS" ]; then PROF_CHANGED=1; fi
  fi
  if [ -f "$VARS" ]; then
    grep -q 'data="internal_auth_calls=' "$VARS" || \
      echo '<X-PRE-PROCESS cmd="set" data="internal_auth_calls=true"/>' >> "$VARS"
    sed -i 's#data="internal_auth_calls=[^"]*"#data="internal_auth_calls=true"#' "$VARS"
  fi
fi
echo "[net-conf] 入站策略：$MODE（$DESC）"

# ---------- 2) 公网地址通告 ----------
PUBIP=${FPBX_PUBLIC_IP:-auto}
AUTO=0
case "$PUBIP" in
  ''|auto) PUBIP=""; AUTO=1 ;;
  local|none|off|no) PUBIP="" ;;
esac

if [ -n "$PUBIP" ]; then
  case "$PUBIP" in
    *[!0-9.]*|.*|*.)
      echo "[net-conf] FPBX_PUBLIC_IP=$PUBIP 不是 IPv4，忽略（沿用 local_ip_v4）"
      PUBIP=""
      ;;
  esac
fi

if [ -z "$PUBIP" ] && [ "$AUTO" = "1" ]; then
  LIP=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
  if [ -n "$LIP" ] && ! is_private "$LIP"; then
    PUBIP=$LIP
  fi
fi

if [ -n "$PUBIP" ] && [ -f "$VARS" ]; then
  OLD=$(md5sum "$VARS" 2>/dev/null | cut -d' ' -f1)
  sed -i \
    -e "s#data=\"external_rtp_ip=[^\"]*\"#data=\"external_rtp_ip=$PUBIP\"#" \
    -e "s#data=\"external_sip_ip=[^\"]*\"#data=\"external_sip_ip=$PUBIP\"#" \
    "$VARS"
  grep -q 'data="external_rtp_ip=' "$VARS" || \
    echo "<X-PRE-PROCESS cmd=\"set\" data=\"external_rtp_ip=$PUBIP\"/>" >> "$VARS"
  grep -q 'data="external_sip_ip=' "$VARS" || \
    echo "<X-PRE-PROCESS cmd=\"set\" data=\"external_sip_ip=$PUBIP\"/>" >> "$VARS"
  NEW=$(md5sum "$VARS" 2>/dev/null | cut -d' ' -f1)
  if [ "$OLD" != "$NEW" ]; then VARS_CHANGED=1; fi
  echo "[net-conf] 公网地址通告：$PUBIP（external_rtp_ip / external_sip_ip）"
else
  if [ "$AUTO" = "1" ]; then
    echo "[net-conf] 本机是内网地址，媒体地址沿用 local_ip_v4；" \
         "若话机在公网侧，请设 FPBX_PUBLIC_IP=<公网IP>"
  else
    echo "[net-conf] 未设置 FPBX_PUBLIC_IP，媒体地址沿用 local_ip_v4"
  fi
fi

# ---------- 3) 运行中就热加载 ----------
if fs_cli -x status >/dev/null 2>&1; then
  if [ -n "$ACL_CHANGED" ]; then
    if fs_cli -x reloadacl >/dev/null 2>&1; then
      echo "[net-conf] 已 reloadacl"
    fi
  fi
  if [ -n "$VARS_CHANGED" ] || [ -n "$PROF_CHANGED" ]; then
    fs_cli -x "sofia profile internal restart" >/dev/null 2>&1 || true
    fs_cli -x "sofia profile external restart" >/dev/null 2>&1 || true
    echo "[net-conf] 已重启 sofia profile"
  fi
fi

exit 0
