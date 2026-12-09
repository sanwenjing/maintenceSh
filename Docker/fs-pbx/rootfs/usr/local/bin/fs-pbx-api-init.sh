#!/bin/sh
# PBX API 初始化：建目录、落配置、修权限、首启生成 Host 主站 token。
#
# 为什么要有这一步：php-fpm（跑在 nginx 用户下）不继承 docker -e 的环境变量，
# 所以数据库连接这些运行时配置必须先落到 data/config.json，PHP 侧只读文件。
#
# 幂等：每次启动都跑，已有的 token 不动。
set -u

API_DIR=/var/www/pbxapi
DATA_DIR=$API_DIR/data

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
DOMAIN=${FPBX_DOMAIN:-$(hostname)}
RATE=${FPBX_API_RATE:-120}

say() { echo "[api-init] $*"; }

[ -d "$API_DIR" ] || { say "目录 $API_DIR 不存在，跳过"; exit 0; }

mkdir -p "$DATA_DIR"

# 可选来源白名单：留空即关闭，只靠 token。
# 写成 nginx 片段是因为 nginx 读不了环境变量；bootstrap 在 nginx 启动前调用本脚本，改动即时生效。
ALLOW=${FPBX_API_ALLOW:-}
if [ -n "$ALLOW" ]; then
  {
    for ip in $(echo "$ALLOW" | tr ',' ' '); do
      [ -n "$ip" ] && echo "allow $ip;"
    done
    echo "deny all;"
  } > /etc/nginx/api-allow.conf 2>/dev/null || true
  say "API 来源白名单：$ALLOW"
else
  : > /etc/nginx/api-allow.conf 2>/dev/null || true
fi

# 代码归 root、只读；data 归 nginx（php-fpm 用户）、可写
chown -R root:root "$API_DIR/lib" "$API_DIR/handlers" "$API_DIR/bin" "$API_DIR/index.php" "$API_DIR/routes.php" 2>/dev/null
chmod -R 755 "$API_DIR/lib" "$API_DIR/handlers" "$API_DIR/bin" 2>/dev/null
chmod 644 "$API_DIR/index.php" "$API_DIR/routes.php" 2>/dev/null
chmod 755 "$API_DIR/bin/pbxapi" 2>/dev/null

chown -R nginx:nginx "$DATA_DIR" 2>/dev/null
chmod 750 "$DATA_DIR" 2>/dev/null

# 配置落盘。用 php 生成，省得手拼 JSON 转义。
DB_HOST="$DB_HOST" DB_NAME="$DB_NAME" DB_USER="$DB_USER" DB_PASS="$DB_PASS" \
DOMAIN="$DOMAIN" RATE="$RATE" \
php -r '
$c = [
    "db_host"      => getenv("DB_HOST"),
    "db_name"      => getenv("DB_NAME"),
    "db_user"      => getenv("DB_USER"),
    "db_pass"      => getenv("DB_PASS"),
    "domain"       => getenv("DOMAIN"),
    "rate_per_min" => (int) getenv("RATE"),
];
file_put_contents($argv[1], json_encode($c, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES) . "\n");
' "$DATA_DIR/config.json" || say "config.json 写入失败"

# 审计文件先建好并给足权限，否则首条审计写不进去
touch "$DATA_DIR/audit.jsonl" 2>/dev/null

chown -R nginx:nginx "$DATA_DIR" 2>/dev/null
chmod 660 "$DATA_DIR/config.json" "$DATA_DIR/audit.jsonl" 2>/dev/null

# 日志要能被 nginx 用户读：security/events 从这里取认证失败
if [ -d /var/log/freeswitch ]; then
  chmod -R g+rX /var/log/freeswitch 2>/dev/null || true
fi

# 首启生成主站 token。明文打在启动日志里，只此一次。
if [ ! -s "$DATA_DIR/tokens.json" ]; then
  say "首次启动：生成 host-main token（scope: read,write）"
  php "$API_DIR/bin/pbxapi" token new --name host-main --scope read,write
  chown nginx:nginx "$DATA_DIR/tokens.json" 2>/dev/null
  chmod 660 "$DATA_DIR/tokens.json" 2>/dev/null
else
  N=$(php -r '$d=json_decode(file_get_contents($argv[1]),true); echo isset($d["tokens"])?count($d["tokens"]):0;' "$DATA_DIR/tokens.json" 2>/dev/null)
  say "已有 token $N 把，跳过生成"
fi

say "就绪：接口前缀 /api/v1/（面板同端口），帮助 GET /api/v1/help"

# ---- 录音下载：签名密钥 + 目录可读 ----
# 密钥只生成一次，换了密钥等于把已发出去的短链全部作废，所以有就不动。
KEY_FILE="$DATA_DIR/recording.key"
if [ ! -s "$KEY_FILE" ]; then
  head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$KEY_FILE" 2>/dev/null \
    && say "首次启动：生成录音签名密钥 recording.key"
fi
if [ -s "$KEY_FILE" ]; then
  chown nginx:nginx "$KEY_FILE" 2>/dev/null
  chmod 600 "$KEY_FILE" 2>/dev/null
else
  say "警告：recording.key 生成失败，录音下载接口会返回 upstream_error"
fi

# php-fpm 与 nginx 都以 nginx 用户跑：它要 stat 录音文件、nginx 要读文件内容。
# 录音由 freeswitch 写，通常 640；把 nginx 加进 freeswitch 组，再补组读位。
REC_DIR=${FPBX_REC_DIR:-/var/lib/freeswitch/recordings}
if [ -d "$REC_DIR" ]; then
  addgroup nginx freeswitch 2>/dev/null || true
  chmod -R g+rX "$REC_DIR" 2>/dev/null || true
  say "录音目录可读：$REC_DIR"
else
  say "录音目录不存在（$REC_DIR），录音接口会返回 404 not_ready"
fi
