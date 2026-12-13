#!/bin/sh
# 把 FusionPBX / FreeSWITCH 的配置改成容器可用状态。幂等，构建时和首启后各跑一次。
#
# 为什么要跑两次：构建时改的是 Alpine 样例配置；首启时 FusionPBX 的 --defaults
# 会重新生成 /etc/freeswitch 下的大部分文件，可能把 IPv6 绑定又写回来、
# 也可能漏写容器里必须有的变量。
set -e

CONF=/etc/freeswitch
VARS="$CONF/vars.xml"
DOMAIN=${FPBX_DOMAIN:-$(hostname)}

# 1) 容器里没有 IPv6。绑 :: 会让 event_socket 起不来（fs_cli 连不上、健康检查挂），
#    ipv6 profile 创建失败会让 mod_sofia 整个模块加载失败（电话全废）。
rm -f "$CONF/sip_profiles/internal-ipv6.xml" "$CONF/sip_profiles/external-ipv6.xml"
rm -rf "$CONF/sip_profiles/internal-ipv6" "$CONF/sip_profiles/external-ipv6"
if [ -f "$CONF/autoload_configs/event_socket.conf.xml" ]; then
  sed -i 's#value="::"#value="127.0.0.1"#' "$CONF/autoload_configs/event_socket.conf.xml"
fi

# 2) 摘掉 Alpine 没打包的模块，加载即 CRIT。
#    样例写 module="xxx"，FusionPBX 可能写 name="mod_xxx"，两种都覆盖。
if [ -f "$CONF/autoload_configs/modules.conf.xml" ]; then
  sed -i '/module="mod_av"/d; /module="mod_signalwire"/d; /module="mod_fsv"/d; /module="mod_verto"/d' \
      "$CONF/autoload_configs/modules.conf.xml"
  sed -i '/name="mod_av"/d; /name="mod_signalwire"/d; /name="mod_fsv"/d; /name="mod_verto"/d' \
      "$CONF/autoload_configs/modules.conf.xml"
  sed -i 's#<!--<load module="mod_h26x"/>-->#<load module="mod_h26x"/>#' \
      "$CONF/autoload_configs/modules.conf.xml"
fi

# 2.5) 日志级别 = warning。
#      样例配置是 debug，上游 FusionPBX 生成的是 info，两者都会让一通电话写十几行。
#      实测（2026-12，公网）：境外扫描器每 2 秒一个假号码，1.5 天写出 928MB，
#      其中 NOTICE 级（New Channel / Session Ended / Hangup）占 74%。
#      warning 只留告警与错误：认证失败（log-auth-failures 依赖它）、
#      用户不存在、模块异常都还在，业务流水不再刷盘。
#      话单有 CDR 落 PostgreSQL，不依赖这份日志，降级不丢业务记录。
#      排障时临时提回：fs_cli -x "console loglevel debug"（重启即回落，不用改文件）。
SWC="$CONF/autoload_configs/switch.conf.xml"
if [ -f "$SWC" ]; then
  if grep -q 'name="loglevel"' "$SWC"; then
    sed -i 's#\(<param name="loglevel" value=\)"[^"]*"#\1"warning"#' "$SWC"
    sed -i "s#\(<param name='loglevel' value=\)'[^']*'#\1'warning'#" "$SWC"
  else
    # 上游万一整行删掉了，补在 <settings> 第一行，否则默认值可能回到 debug
    sed -i 's#<settings>#<settings>\n    <param name="loglevel" value="warning"/>#' "$SWC"
  fi
fi

# 2.6) 样例网关 example.xml（joeuser@example.com）会在 sofia status 里常驻一条
#      NOREG，看着像故障。真网关由面板「中继网关」页生成，这个删掉。
rm -f "$CONF/sip_profiles/external/example.xml"

# 2.7) 样例分机：1000-1019、brian、example.com、skinny-example 共 24 个文件，
#      密码就是 default_password=1234，放到公网上等于留了一排后门账号。
#      这些还顺带产生了那条 example.com 网关（example.com.xml 里有 <gateway>）。
#      真分机由面板写到 directory/<域>.xml，所以 default/ 下的样例可以全清。
rm -f "$CONF/directory/default/"*.xml

# 2.7.1) 样例域的清单文件 default.xml 也必须删。
#        它的 <domain name="$${domain}"> 会被展开成当前域，于是和面板生成的
#        <域>.xml 变成「同名两个域」。FreeSWITCH 按文件名顺序加载，default.xml
#        排在前面（d 在 f/p 之前），会被优先取到 —— 里面只有 1000-1019 的
#        <user type="pointer"/>，没有真用户，注册时直接报
#        "Can't register a pointer" 并回 403。
#        这也是「域名是 192.168.31.150 时能注册、换成域名就 403」的真正原因。
rm -f "$CONF/directory/default.xml"

# 2.8) RTP 端口段。样例里这两行是注释掉的，等于用默认 16384-32768（一万六千个口）。
#      说明：端口号段本身不占内存，占的是每路的 socket，范围开大开小都能跑；
#      显式限定到 3000 个口（约 1500 路并发），防火墙/安全组也只需要放这一段。
RTP_START=${FPBX_RTP_START:-16384}
RTP_END=${FPBX_RTP_END:-19384}
SW="$CONF/autoload_configs/switch.conf.xml"
if [ -f "$SW" ]; then
  sed -i '/name="rtp-start-port"/d; /name="rtp-end-port"/d' "$SW"
  sed -i "s#<settings>#<settings>\n    <param name=\"rtp-start-port\" value=\"$RTP_START\"/>\n    <param name=\"rtp-end-port\" value=\"$RTP_END\"/>#" "$SW"
fi

# 2.9) 话单（CDR）。前几版这里漏了：mod_xml_cdr 在 modules.conf.xml 里是注释状态，
#      结果一通电话都不落库，排查问题时没有任何通话记录可查。
#      FusionPBX 的 xml_cdr.php 接收端本来就在，只差把模块打开 + 指向面板端口。
if [ -f "$CONF/autoload_configs/modules.conf.xml" ]; then
  sed -i 's#<!-- *<load module="mod_xml_cdr"/> *-->#<load module="mod_xml_cdr"/>#' \
      "$CONF/autoload_configs/modules.conf.xml"
  grep -q 'load module="mod_xml_cdr"' "$CONF/autoload_configs/modules.conf.xml" || \
      sed -i 's#</modules>#  <load module="mod_xml_cdr"/>\n</modules>#' "$CONF/autoload_configs/modules.conf.xml"
fi
if [ -f /usr/local/share/fpbx-conf/xml_cdr.conf.xml ]; then
  cp -f /usr/local/share/fpbx-conf/xml_cdr.conf.xml "$CONF/autoload_configs/xml_cdr.conf.xml"
  # 面板端口可改（FPBX_WEB_PORT），话单回传地址必须跟着走，否则 CDR 全丢
  sed -i "s#127\.0\.0\.1:[0-9]\{1,5\}/app/xml_cdr#127.0.0.1:${FPBX_WEB_PORT:-8060}/app/xml_cdr#" \
      "$CONF/autoload_configs/xml_cdr.conf.xml"
fi

# 3) vars.xml 补齐关键变量。
#    缺 internal_sip_port / external_sip_port 时两个 profile 都退到 5060 抢端口，
#    external 先绑上，internal 直接起不来 —— 这是实测踩到的坑。
if [ -f "$VARS" ]; then
  add_var() {
    grep -q "data=\"$1=" "$VARS" || \
      echo "<X-PRE-PROCESS cmd=\"set\" data=\"$1=$2\" />" >> "$VARS"
  }
  add_var internal_sip_port 5060
  add_var external_sip_port 5080
  add_var internal_tls_port 5061
  add_var external_tls_port 5081
  # 域是唯一允许"改已有值"的变量：换 IP / 域名时要能覆盖。
  #   FPBX_DOMAIN 显式给了 -> 强制写成它
  #   没给但文件里已有   -> 保持原样（否则每次重启会被 hostname 覆盖掉）
  #   都没有            -> 用 hostname 兜底
  if [ -n "$FPBX_DOMAIN" ] && grep -q 'data="domain=' "$VARS"; then
    sed -i 's#data="domain=[^"]*"#data="domain='"$DOMAIN"'"#g' "$VARS"
  else
    add_var domain "$DOMAIN"
  fi
  add_var default_password 1234

  # 开机去公网 STUN 拿外网地址，内网会卡启动。改成本机 IPv4。
  sed -i 's#cmd="stun-set" data="\(external_[a-z_]*ip\)=stun:stun.freeswitch.org"#cmd="set" data="\1=$${local_ip_v4}"#' "$VARS"
fi

# 3.5) 安全基线。两条都必须在 FS 起来之前写进 profile，否则不生效。
#   a) log-auth-failures：样例是 false，等于有人爆破 SIP 一个字都不留。
#      pbxapi 的 /security/events 正是解析这行日志，不开则接口永远吐空。
#   b) max-registrations-per-extension：样例不限（0）。密码外泄后对方可以挂
#      任意多终端长期在线，既能偷听也能盗打。限 1 = 一个号只允许一台终端在线，
#      同一账号第二台注册会被 403 拒（FreeSWITCH 日志：
#      "reaching max allowed registrations"）。
#   c) sip-force-expires：把注册租约压到 300 秒。b 是"拒新的"，不是"顶掉旧的"，
#      所以旧绑定到期前，换网后的设备会被挡在门外；租约越短，这个窗口越小。
#      实测（1.04 实验）：客户端申请 3600，服务端回 expires=300，DB 到期时间也是 +300。
#      代价：每台设备每 5 分钟重注册一次（5 台 = 每小时 60 次，可忽略），
#      但弱网下换 IP 后最多要被挡 5 分钟。
#   注：FusionPBX 面板「高级→SIP Profile」若被保存会从数据库重生成该文件，
#      所以这里每次启动都重新钉一遍，属于幂等修补。
INTP="$CONF/sip_profiles/internal.xml"
if [ -f "$INTP" ]; then
  sed -i 's#<param name="log-auth-failures" value="false"/>#<param name="log-auth-failures" value="true"/>#' "$INTP"

  # 值要能改（旧版本写的是 3），不能只在缺失时插
  if grep -q 'name="max-registrations-per-extension"' "$INTP"; then
    sed -i 's#<param name="max-registrations-per-extension" value="[^"]*"/>#<param name="max-registrations-per-extension" value="1"/>#' "$INTP"
  else
    awk '{print} index($0,"log-auth-failures")>0 && !done {print "    <param name=\"max-registrations-per-extension\" value=\"1\"/>"; done=1}' \
        "$INTP" > "$INTP.tmp" && mv "$INTP.tmp" "$INTP"
  fi

  if grep -q 'name="sip-force-expires"' "$INTP"; then
    sed -i 's#<param name="sip-force-expires" value="[^"]*"/>#<param name="sip-force-expires" value="300"/>#' "$INTP"
  else
    awk '{print} index($0,"max-registrations-per-extension")>0 && !done {print "    <param name=\"sip-force-expires\" value=\"300\"/>"; done=1}' \
        "$INTP" > "$INTP.tmp" && mv "$INTP.tmp" "$INTP"
  fi
fi

# 3.6) 编码协商。策略：PCMA,PCMU 打头（G711 是 SIP 强制标准，任何手机/软电话/
#      运营商网关都必支持，先保接通），G729 第三（0.76 起用 bcg729 做真编解码，
#      不再是透传，放前面也不会抢 G711 的通路），G722 收尾（不少客户端默认没开）。
#      OPUS 不进列表：开源版无 opus 编码能力，主叫只发 opus 时会被原样转发，
#      对端不支持就 488 —— 这是「拨了直接进语音信箱」的历史原因之一。
#      media_mix_inbound_outbound_codecs 关掉：它把 in/out 列表混在一起，
#      会让 offer 里出现终端看不懂的组合。
if [ -f "$VARS" ]; then
  if grep -q 'data="global_codec_prefs=' "$VARS"; then
    sed -i 's#data="global_codec_prefs=[^"]*"#data="global_codec_prefs=PCMA,PCMU,G729,G722"#' "$VARS"
  else
    echo '<X-PRE-PROCESS cmd="set" data="global_codec_prefs=PCMA,PCMU,G729,G722" />' >> "$VARS"
  fi
  if grep -q 'data="outbound_codec_prefs=' "$VARS"; then
    sed -i 's#data="outbound_codec_prefs=[^"]*"#data="outbound_codec_prefs=PCMA,PCMU,G729,G722"#' "$VARS"
  else
    echo '<X-PRE-PROCESS cmd="set" data="outbound_codec_prefs=PCMA,PCMU,G729,G722" />' >> "$VARS"
  fi
  sed -i 's#data="media_mix_inbound_outbound_codecs=true"#data="media_mix_inbound_outbound_codecs=false"#' "$VARS"
fi

# 3.7) 等待音与传真。
#      hold_music 默认指向 local_stream://default，但镜像里没有 default 目录，
#      转接/保持/排队全是静音。镜像已在 sounds/moh 放了循环等待音，这里钉到 moh。
#      T.38 关掉：没有传真业务，开着只会让某些网关在 INVITE 里谈 T.38 把语音通道拿走。
if [ -f "$VARS" ]; then
  if grep -q 'data="hold_music=' "$VARS"; then
    sed -i 's#data="hold_music=[^"]*"#data="hold_music=local_stream://moh"#' "$VARS"
  else
    echo '<X-PRE-PROCESS cmd="set" data="hold_music=local_stream://moh" />' >> "$VARS"
  fi
  grep -q 'data="fax_enable_t38=' "$VARS" || \
    echo '<X-PRE-PROCESS cmd="set" data="fax_enable_t38=false" />' >> "$VARS"
  grep -q 'data="fax_enable_t38_request=' "$VARS" || \
    echo '<X-PRE-PROCESS cmd="set" data="fax_enable_t38_request=false" />' >> "$VARS"
fi

# 3.8) DTMF 明确 rfc2833。样例里是注释状态（等于 auto），国内手机和运营商网关
#      最容易在这里丢按键（IVR 按 1 没反应）。面板保存 profile 会从数据库重生成
#      该文件，所以每次启动都钉一遍。
for _p in "$CONF/sip_profiles/internal.xml" "$CONF/sip_profiles/external.xml"; do
  [ -f "$_p" ] || continue
  if grep -q '<!--<param name="dtmf-type"' "$_p"; then
    # 样例里 internal.xml 是注释掉的形式，先解注释再定值
    sed -i 's#<!--<param name="dtmf-type" value="[^"]*"/>-->#<param name="dtmf-type" value="rfc2833"/>#' "$_p"
  elif grep -q '<param name="dtmf-type"' "$_p"; then
    sed -i 's#<param name="dtmf-type" value="[^"]*"/>#<param name="dtmf-type" value="rfc2833"/>#' "$_p"
  else
    awk '{print} index($0,"inbound-codec-negotiation")>0 && !done {print "    <param name=\"dtmf-type\" value=\"rfc2833\"/>"; done=1}' \
        "$_p" > "$_p.tmp" && mv "$_p.tmp" "$_p"
  fi
done

# 3.11) rport 兜底：让 401/200 "从哪来就回哪去"。
#      背景（0.97）：华为 HG8321R 这类 ONU/语音网关的 REGISTER 里，Via 只写私网地址
#      和 5060，不带 rport 参数。按 RFC，FreeSWITCH 照 Via 的端口回 401 质询，而这类
#      设备穿 NAT 后的源端口是随机的（现场抓包是 2357），回包到不了设备。现象：
#      设备一直重发 CSeq:1 的同一个 REGISTER，永远升不到带 Authorization 的那一次，
#      最后报 408 注册超时；PBX 日志里只有反复的 "SIP auth challenge (REGISTER)"，
#      注册表里始终看不到这台设备。网络、密码、账号全是好的，只有回包端口不对。
#      打开 NDLB-force-rport=true 后 FS 一律回到请求的源端口；对本来就带 rport 的
#      正常终端（软电话、IP 话机）行为不变，它们一直就是这么工作的。
#      注意：面板「高级→SIP Profile」保存会从数据库重生成该文件，所以每次启动都钉一遍。
if [ -f "$INTP" ]; then
  if grep -q '<!--<param name="NDLB-force-rport"' "$INTP"; then
    sed -i 's#<!--<param name="NDLB-force-rport" value="[^"]*"/>-->#<param name="NDLB-force-rport" value="true"/>#' "$INTP"
  elif grep -q '^[[:space:]]*<param name="NDLB-force-rport"' "$INTP"; then
    sed -i 's#^[[:space:]]*<param name="NDLB-force-rport" value="[^"]*"/>#    <param name="NDLB-force-rport" value="true"/>#' "$INTP"
  else
    awk '{print} index($0,"apply-nat-acl")>0 && !done {print "    <param name=\"NDLB-force-rport\" value=\"true\"/>"; done=1}' \
        "$INTP" > "$INTP.tmp" && mv "$INTP.tmp" "$INTP"
  fi
fi

# 3.9) 注册有效期 + OPTIONS 探活。
#      背景：终端 App 被系统挂起后不会发 unregister，注册记录按 60 分钟有效期
#      一直挂着（僵尸注册）。打过去时 FreeSWITCH 往已经没人听的 NAT 端口发 INVITE，
#      UDP 重传 5 次（0.5/1.5/3.5/7.5 秒）后放弃，主叫只听到 7 秒本地回铃就被挂，
#      表现为"响两声就断"，但 CDR 里 answer_stamp 是 1970、billsec=0。
#      两条一起用：有效期压到 3 分钟，僵尸最多赖 3 分钟；同时每 30 秒 OPTIONS 探活，
#      探不到就标记 down，bridge 直接快速失败，不会空响 7 秒。
#      sip-expires-min 保持 60，避免部分客户端请求过短的有效期。
#      注意：这两类参数属于 SIP profile，改完必须重启 profile（容器重启即可），
#      不能靠 reloadxml 热更。
if [ -f "$INTP" ]; then
  if ! grep -q 'sip-expires-max' "$INTP"; then
    awk 'index($0,"</settings>")>0 && !done {
      print "    <param name=\"sip-expires-max\" value=\"180\"/>"
      print "    <param name=\"sip-expires-default\" value=\"120\"/>"
      print "    <param name=\"all-reg-options-ping\" value=\"true\"/>"
      print "    <param name=\"ping\" value=\"30\"/>"
      done=1
    } {print}' "$INTP" > "$INTP.tmp" && mv "$INTP.tmp" "$INTP"
    echo "fix-conf: internal.xml 已钉注册有效期(180s)与 OPTIONS 探活(30s)"
  fi
fi

# 3.10) FusionPBX 的 app.lua 软链 + lua 搜索路径 + mod_shout（录音 mp3）
#      mod_lua 默认只找 /etc/freeswitch/scripts/，FusionPBX 的 app.lua 在
#      /var/www/fusionpbx/app/switch/resources/scripts/，不软链的话
#      lua app.lua failure_handler 直接报 cannot open，bridge 失败后掉到 voicemail。
#      mod_shout 未加载时 record_ext=mp3 录音全部失败（Invalid file format [mp3]）。
if [ -d /var/www/fusionpbx ]; then
  mkdir -p "$CONF/scripts"
  ln -sf /var/www/fusionpbx/app/switch/resources/scripts/app.lua "$CONF/scripts/app.lua"
  LC="$CONF/autoload_configs/lua.conf.xml"
  if [ -f "$LC" ] && ! grep -q 'switch/resources/scripts/?' "$LC"; then
    awk 'index($0,"</settings>")>0 && !done {
      print "    <param name=\"script-directory\" value=\"/var/www/fusionpbx/app/switch/resources/scripts/?.lua\"/>"
      done=1
    } {print}' "$LC" > "$LC.tmp" && mv "$LC.tmp" "$LC"
    echo "fix-conf: lua.conf.xml 已加 /var/www/fusionpbx 搜索路径"
  fi
fi
MS="$CONF/autoload_configs/modules.conf.xml"
if [ -f "$MS" ] && grep -q '<!--<load module="mod_shout"/>-->' "$MS"; then
  sed -i 's|<!--<load module="mod_shout"/>-->|<load module="mod_shout"/>|' "$MS"
  echo "fix-conf: 已启用 mod_shout"
fi

# 4) internal profile 带 wss 绑定（7443），没有证书会整个 profile 创建失败：
#    "[ERR] Error Creating SIP UA for profile: internal ... Bad WSS.PEM certificate"
#    生成一张自签证书，wss.pem = 证书 + 私钥拼接（FS 要求）。
TLS="$CONF/tls"
mkdir -p "$TLS"
# 构建阶段跳过（--no-cert）：证书要按容器生成，不能烤进镜像里让所有实例共用一把私钥
if [ "$1" != "--no-cert" ] && [ ! -s "$TLS/wss.pem" ]; then
  php -r '
    $cfg = ["private_key_bits" => 2048, "private_key_type" => OPENSSL_KEYTYPE_RSA];
    $k = openssl_pkey_new($cfg);
    $csr = openssl_csr_new(["commonName" => "fs-pbx"], $k, ["digest_alg" => "sha256"]);
    $crt = openssl_csr_sign($csr, null, $k, 3650, ["digest_alg" => "sha256"]);
    openssl_x509_export($crt, $c);
    openssl_pkey_export($k, $p);
    file_put_contents($argv[1], $c . $p);
  ' "$TLS/wss.pem"
  echo "fix-conf: 生成自签证书 $TLS/wss.pem"
fi
chmod 644 "$TLS/wss.pem" 2>/dev/null || true

# 5) 权限：面板（nginx, uid 101）要能写 /etc/freeswitch 生成配置；
#    FS（freeswitch, uid 100, gid 101）只需要读，靠组权限。
chown -R nginx:freeswitch "$CONF" 2>/dev/null || true
chmod -R u+rwX,g+rX,o-rwx "$CONF" 2>/dev/null || true

echo "fix-conf: done (domain=$DOMAIN)"
