#!/bin/sh
# 首启：建库建角色、灌 schema、建 domain 和管理员。
# 之后每次启动：等数据库 → 按 FPBX_DOMAIN 对账域 → 重新适配容器配置 → 退出。
# 域随时可以用 docker run -e 改，不需要清库重建。
set -e

# s6-overlay v3 的 /init 会把容器环境变量搬进 /var/run/s6/container_environment/，
# 再从自身环境里抹掉；由它启动的服务（本脚本）因此看不到 docker run -e 的值，
# 会静默退回默认值。这里先补回来，否则 FPBX_DOMAIN / FPBX_ADMIN_PASS 全部失效。
if [ -d /var/run/s6/container_environment ]; then
  for f in /var/run/s6/container_environment/FPBX_*; do
    [ -f "$f" ] && export "$(basename "$f")=$(cat "$f")"
  done
fi

DB_HOST=${FPBX_DB_HOST:-127.0.0.1}
DB_NAME=${FPBX_DB_NAME:-fusionpbx}
DB_USER=${FPBX_DB_USER:-fusionpbx}
DB_PASS=${FPBX_DB_PASS:-fpbx_local_only}
ADMIN_USER=${FPBX_ADMIN_USER:-admin}
ADMIN_PASS=${FPBX_ADMIN_PASS:-FusionPBX2026!}
DEFAULT_EXTS=${FPBX_DEFAULT_EXTENSIONS:-1001,1002,1003,1004,1005,1006,1007,1008,1009,1010,1011,1012,1013,1014,1015,1016,1017,1018,1019,1020}
DEFAULT_EXT_PASS=${FPBX_DEFAULT_EXT_PASS:-}
DOMAIN=${FPBX_DOMAIN:-$(hostname)}
MARKER=/var/lib/postgresql/data/.fs-pbx-initialized

say() { echo "[bootstrap] $*"; }

# 挂载目录属主修正：compose 里的 fsdb / logs 目录由 docker 在宿主机上新建，
# 属主是 root:root；而 FreeSWITCH 以 freeswitch 用户运行，写不进去。
# 不修的症状是：注册数恒 0（sofia 存不了 sqlite）、日志文件 0 字节、
# 于是「分机能拨出去、却谁也打不进来」。必须在 postgres 和 FS 起来之前修。
FS_UID=$(id -u freeswitch 2>/dev/null || echo "")
FS_GID=$(id -g freeswitch 2>/dev/null || echo "")
if [ -n "$FS_UID" ]; then
  for d in /var/lib/freeswitch/db /var/log/freeswitch; do
    [ -d "$d" ] && chown -R "$FS_UID:$FS_GID" "$d" 2>/dev/null || true
  done
  for d in /var/lib/freeswitch /var/lib/freeswitch/recordings /var/lib/freeswitch/storage; do
    [ -d "$d" ] && chown "$FS_UID:$FS_GID" "$d" 2>/dev/null || true
  done
fi

say "等待 postgres ..."
i=0
until pg_isready -h "$DB_HOST" -q; do
  i=$((i + 1))
  if [ "$i" -gt 90 ]; then
    say "postgres 90 秒未就绪，放弃"
    exit 1
  fi
  sleep 1
done
say "postgres 就绪"

export PGPASSWORD="$DB_PASS"
psqld() { psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -qtAX "$@"; }

# ---- 每次启动都对账域：换 IP / 域名只改 -e FPBX_DOMAIN，业务数据（分机、中继、
#      CDR）全部保留，因为所有表引用的是 domain_uuid，改的只是显示名。
#      只在单域环境下动手；多租户时域由面板管理，这里不碰。
if [ -f "$MARKER" ] && [ -n "$FPBX_DOMAIN" ]; then
  N=$(psqld -c "SELECT count(*) FROM v_domains;" 2>/dev/null | tr -d ' ')
  CUR=$(psqld -c "SELECT domain_name FROM v_domains LIMIT 1;" 2>/dev/null | tr -d ' ')
  if [ "$N" = "1" ] && [ -n "$CUR" ] && [ "$CUR" != "$DOMAIN" ]; then
    say "域变更：$CUR -> $DOMAIN"
    psqld -c "UPDATE v_domains SET domain_name = '$DOMAIN';" >/dev/null
    psqld -c "UPDATE v_vars SET var_value = '$DOMAIN' WHERE var_name = 'domain_name';" >/dev/null 2>&1 || true
    rm -rf /var/cache/fusionpbx/* 2>/dev/null || true
  elif [ "$N" != "1" ]; then
    say "检测到 $N 个域，跳过多租户对账（FPBX_DOMAIN 只影响新建域）"
  fi
elif [ -f "$MARKER" ]; then
  say "未设置 FPBX_DOMAIN，域保持不变"
fi

say "写 /etc/fusionpbx/config.conf"
mkdir -p /etc/fusionpbx /var/cache/fusionpbx /var/run/fusionpbx
sed -e "s#{database_host}#$DB_HOST#" \
    -e "s#{database_name}#$DB_NAME#" \
    -e "s#{database_username}#$DB_USER#" \
    -e "s#{database_password}#$DB_PASS#" \
    /etc/fusionpbx/config.conf.tpl > /etc/fusionpbx/config.conf
chmod 664 /etc/fusionpbx/config.conf

if [ -f "$MARKER" ]; then
  say "已初始化过，跳过建库建管理员"
else
  say "创建角色 $DB_USER 与库 $DB_NAME"
  su postgres -s /bin/sh -c "psql -tAc \"SELECT 1 FROM pg_roles WHERE rolname='$DB_USER'\"" | grep -q 1 \
    || su postgres -s /bin/sh -c "psql -c \"CREATE ROLE $DB_USER WITH SUPERUSER LOGIN PASSWORD '$DB_PASS'\""
  su postgres -s /bin/sh -c "psql -tAc \"SELECT 1 FROM pg_database WHERE datname='$DB_NAME'\"" | grep -q 1 \
    || su postgres -s /bin/sh -c "createdb -O $DB_USER $DB_NAME"

  cd /var/www/fusionpbx

  say "灌 schema"
  php core/upgrade/upgrade.php --schema

  say "建默认域 $DOMAIN"
  DOMAIN_UUID=$(php resources/uuid.php)
  psqld -c "SELECT 1 FROM v_domains WHERE domain_name = '$DOMAIN'" | grep -q 1 || \
    psqld -c "INSERT INTO v_domains (domain_uuid, domain_name, domain_enabled) VALUES ('$DOMAIN_UUID', '$DOMAIN', 'true');" >/dev/null

  say "跑 app defaults（会生成 /etc/freeswitch 配置）"
  php core/upgrade/upgrade.php --defaults

  say "建管理员 $ADMIN_USER"
  if psqld -c "SELECT 1 FROM v_users WHERE username = '$ADMIN_USER'" | grep -q 1; then
    say "管理员已存在"
  else
    USER_UUID=$(php resources/uuid.php)
    USER_SALT=$(php resources/uuid.php)
    USER_HASH=$(php -r "echo md5('$USER_SALT$ADMIN_PASS');")
    DOMAIN_UUID=$(psqld -c "SELECT domain_uuid FROM v_domains WHERE domain_name = '$DOMAIN' LIMIT 1;")
    psqld -c "INSERT INTO v_users (user_uuid, domain_uuid, username, password, salt, user_enabled) VALUES ('$USER_UUID', '$DOMAIN_UUID', '$ADMIN_USER', '$USER_HASH', '$USER_SALT', 'true');" >/dev/null
    GROUP_UUID=$(psqld -c "SELECT group_uuid FROM v_groups WHERE group_name = 'superadmin' LIMIT 1;")
    USER_GROUP_UUID=$(php resources/uuid.php)
    psqld -c "INSERT INTO v_user_groups (user_group_uuid, domain_uuid, group_name, group_uuid, user_uuid) VALUES ('$USER_GROUP_UUID', '$DOMAIN_UUID', 'superadmin', '$GROUP_UUID', '$USER_UUID');" >/dev/null
  fi

  say "写权限"
  php core/upgrade/upgrade.php --permissions

  # 默认分机：一部署就能互相拨通，不必先进面板建号。
  # 密码优先取 -e FPBX_DEFAULT_EXT_PASS；没给就逐个随机生成并打在启动日志里。
  if [ -n "$DEFAULT_EXTS" ]; then
    for EXT in $(echo "$DEFAULT_EXTS" | tr ',' ' '); do
      [ -z "$EXT" ] && continue
      EXISTS=$(psqld -c "SELECT 1 FROM v_extensions WHERE extension = '$EXT' LIMIT 1;" 2>/dev/null)
      [ -n "$EXISTS" ] && continue
      if [ -n "$DEFAULT_EXT_PASS" ]; then
        PW="$DEFAULT_EXT_PASS"
      else
        # 20 位、大小写+数字+符号，与 API 侧同一套生成逻辑（单一真相源）
        PW=$(php -r 'require "/var/www/pbxapi/lib/util.php"; echo pwd_generate();' 2>/dev/null)
        [ -z "$PW" ] && PW=$(tr -dc 'A-Za-z0-9!%*-_.~' < /dev/urandom | head -c 20)
      fi
      DOM_UUID=$(psqld -c "SELECT domain_uuid FROM v_domains WHERE domain_name = '$DOMAIN' LIMIT 1;")
      EXT_UUID=$(php resources/uuid.php)
      VM_UUID=$(php resources/uuid.php)
      psqld -c "INSERT INTO v_extensions (extension_uuid, domain_uuid, extension, password, accountcode,
                  effective_caller_id_name, effective_caller_id_number,
                  outbound_caller_id_name, outbound_caller_id_number,
                  user_context, call_timeout, call_group, enabled, description, insert_date,
                  directory_visible, directory_exten_visible, max_registrations)
                VALUES ('$EXT_UUID', '$DOM_UUID', '$EXT', '$PW', '$DOMAIN',
                  '$EXT', '$EXT', '$EXT', '$EXT', '$DOMAIN', 30, 'sales', 'true', '默认分机', now(),
                  'true', 'true', '1');" >/dev/null
      psqld -c "INSERT INTO v_voicemails (voicemail_uuid, domain_uuid, voicemail_id, voicemail_password,
                  voicemail_enabled, voicemail_file, voicemail_local_after_email, voicemail_description, insert_date)
                VALUES ('$VM_UUID', '$DOM_UUID', '$EXT', '$EXT', 'true', 'attach', 'true', '默认分机留言', now());" >/dev/null
      say "默认分机 $EXT 已建立，SIP 密码：$PW（面板里可改）"
    done
  fi

  # 界面语言：只在首建库时写默认值，之后由面板控制，免得把用户的选择覆盖掉
  if [ -n "$FPBX_LANGUAGE" ]; then
    say "界面语言 $FPBX_LANGUAGE"
    psqld -c "UPDATE v_default_settings SET default_setting_value = '$FPBX_LANGUAGE' WHERE default_setting_category = 'domain' AND default_setting_subcategory = 'language' AND default_setting_name = 'code';" >/dev/null 2>&1 || true
  fi

  touch "$MARKER"
fi

# 管理员密码：每次启动对账。改 -e FPBX_ADMIN_PASS 重启即生效，不必清库。
if psqld -c "SELECT 1 FROM v_users WHERE username = '$ADMIN_USER' LIMIT 1;" 2>/dev/null | grep -q 1; then
  SALT=$(psqld -c "SELECT salt FROM v_users WHERE username = '$ADMIN_USER' LIMIT 1;")
  HAVE=$(psqld -c "SELECT password FROM v_users WHERE username = '$ADMIN_USER' LIMIT 1;")
  if [ -n "$SALT" ]; then
    export SALT ADMIN_PASS
    WANT=$(php -r 'echo md5(getenv("SALT") . getenv("ADMIN_PASS"));')
    if [ "$WANT" != "$HAVE" ]; then
      say "管理员密码已变更，同步到数据库"
      psqld -c "UPDATE v_users SET password = '$WANT' WHERE username = '$ADMIN_USER';" >/dev/null
    fi
  fi
fi

# 通话详单：FusionPBX 默认把 cdr/http_enabled 关着，写入端会直接“access denied”，
# 表现为面板通话记录永远 0 条。这里每次启动校正为 true，并去掉历史重复行。
psqld -c "UPDATE v_default_settings SET default_setting_value = 'true', default_setting_enabled = true
          WHERE default_setting_category = 'cdr' AND default_setting_subcategory = 'http_enabled';" >/dev/null 2>&1 || true
psqld -c "INSERT INTO v_default_settings (default_setting_uuid, default_setting_category, default_setting_subcategory,
            default_setting_name, default_setting_value, default_setting_enabled, insert_date)
          SELECT gen_random_uuid(), 'cdr', 'http_enabled', 'boolean', 'true', true, now()
          WHERE NOT EXISTS (SELECT 1 FROM v_default_settings
            WHERE default_setting_category = 'cdr' AND default_setting_subcategory = 'http_enabled');" >/dev/null 2>&1 || true
psqld -c "DELETE FROM v_default_settings a USING v_default_settings b
          WHERE a.default_setting_category = b.default_setting_category
            AND a.default_setting_subcategory = b.default_setting_subcategory
            AND a.default_setting_name = b.default_setting_name
            AND a.ctid > b.ctid
            AND a.default_setting_category = 'cdr' AND a.default_setting_subcategory = 'http_enabled';" >/dev/null 2>&1 || true

# 每次都跑：把 IPv6 绑定摘掉、补齐 vars.xml 端口与域、确保 TLS 证书存在。
# 放在 FS 启动之前（freeswitch 服务依赖 bootstrap），改完即时生效。
say "重新适配容器配置（IPv6 / 模块 / 域）"
/usr/local/bin/fs-pbx-fix-conf.sh

# 日志体积兜底：容器是新建的，通常此时还没有日志文件；但若把
# /var/log/freeswitch 挂了卷（继承上个容器的几百兆），这里先切一刀再起 FS，
# 免得新进程一启动就顶着个巨型文件继续写。
/usr/local/bin/fs-pbx-logrotate.sh >/dev/null 2>&1 || true

# 分机目录与拨号方案：数据库是唯一事实来源，每次启动重建配置文件。
# 少了这一步，容器换了镜像/换了机器就会出现「分机注册得上、一拨号 NO_ROUTE」。
say "同步分机目录与拨号方案"
php /usr/local/bin/fs-pbx-sync-conf.php || say "同步失败（不阻塞启动，面板保存时会自行重建）"

# 默认值兜底：分机目录可见、拨错号/未注册提示。必须在 sync-conf 之后，
# 它写的是数据库（v_dialplans），重新同步一次把新规则落成文件。
say "补齐默认值（目录可见 / 拨号保护）"
if php /usr/local/bin/fs-pbx-defaults.php; then
  php /usr/local/bin/fs-pbx-sync-conf.php --reload >/dev/null 2>&1 || true
else
  say "默认值补齐失败（不阻塞启动）"
fi

# 公网部署：入站 ACL 与公网地址通告。必须在 fix-conf 之后（它会重写 vars.xml），
# 也必须在 FS 启动之前（profile 启动时读 acl.conf.xml 和 vars.xml）。
say "应用公网配置（ACL / 公网 IP 通告）"
/usr/local/bin/fs-pbx-net-conf.sh || say "net-conf 失败（不阻塞启动，每分钟巡检会重试）"

# 菜单中文：上游 zh-cn 是机翻（Home→家、Login→伐木），用行业术语覆盖一遍。
# 幂等，每次启动跑，耗时几十毫秒。
say "中文化菜单"
php /usr/local/bin/fs-pbx-zh-menu.php --db || true

# API 令牌菜单：镜像里新增 app/api_tokens 页面后，补一条 v_menu_items 记录。
# 上游的 --apps 升级只在首建库时扫一次，之后加的 app 不会自己出现，所以每次启动核对。
php /usr/local/bin/fs-pbx-api-menu.php || say "API 令牌菜单注册失败（面板里可能看不到入口）"

# 短信记录菜单：镜像里新增 app/pbx_sms/sms.php 页面后，补一条 v_menu_items 记录。
# 同样幂等，每次启动核对。
php /usr/local/bin/fs-pbx-sms-menu.php || say "短信记录菜单注册失败（面板里可能看不到入口）"

# 语音助手：拨 8100 进来，说话—识别—回答全在本机。
# 拨号计划文件按域放（域是变量，只能启动时写），提示音首次生成后复用。
if [ -d /opt/voice ]; then
  DOMDIR="/etc/freeswitch/dialplan/${DOMAIN}"
  mkdir -p "$DOMDIR" /tmp/ai /opt/voice/sounds
  cp -f /opt/voice/conf/ai_dialplan.xml "$DOMDIR/zz_ai_console.xml" 2>/dev/null || true
  if [ ! -s /opt/voice/sounds/hello.wav ]; then
    say "生成语音助手开场白"
    python3 /opt/voice/bin/piper_tts.py "你好，我是语音助手。说完停一下，我就会回答。可以说现在几点，或者问最近的通话记录，说再见就挂断。" /opt/voice/sounds/hello.wav >/dev/null 2>&1 || true
  fi
  if [ -s /opt/voice/sounds/hello.wav ]; then
    say "语音助手就绪：拨打 8100"
  else
    say "语音助手提示音生成失败（8100 仍可用，只是没有开场白）"
  fi
fi

chown -R nginx:nginx /var/www/fusionpbx /var/cache/fusionpbx /var/run/fusionpbx 2>/dev/null || true

# 管理 API 初始化：目录权限、配置落盘、首启生成 host-main token。
# 必须在 nginx 启动前完成（bootstrap 是 nginx 的依赖）。
/usr/local/bin/fs-pbx-api-init.sh || say "API 初始化失败（接口可能不可用，面板不受影响）"

say "就绪：面板 http://<主机>:${FPBX_WEB_PORT:-8060}/  账号 $ADMIN_USER@$DOMAIN"
