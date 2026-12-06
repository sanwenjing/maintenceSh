#!/bin/sh
# s6 cont-init：容器启动前把目录和数据库集群准备好（root 身份执行）
set -e

# s6-overlay 会把容器环境变量搬进 /var/run/s6/container_environment/ 并从自身
# 环境里抹掉，服务类脚本看不到 docker run -e 的值。这里先补回来。
if [ -d /var/run/s6/container_environment ]; then
  for f in /var/run/s6/container_environment/FPBX_*; do
    [ -f "$f" ] && export "$(basename "$f")=$(cat "$f")"
  done
fi

mkdir -p /run/postgresql /var/lib/postgresql/data /var/cache/fusionpbx \
         /var/run/fusionpbx /var/log/freeswitch /var/log/nginx /run/nginx
chown -R postgres:postgres /run/postgresql /var/lib/postgresql
chown -R freeswitch:freeswitch /var/log/freeswitch /var/run/freeswitch

# pbxapi 的运行期状态（令牌表、审计、封禁台账）都在 /var/www/pbxapi/data。
# 这个目录在 compose 里挂成卷：宿主机上的目录可能是 root 建的、属主不对，
# nginx（uid 101）就写不进令牌，签发直接 502。每次启动校正一次，幂等。
mkdir -p /var/www/pbxapi/data
chown -R nginx:nginx /var/www/pbxapi/data
chmod 0750 /var/www/pbxapi/data

# 管理面板端口：nginx 的 listen 是静态配置，启动时按 FPBX_WEB_PORT 改写。
# 非法值（空、非数字、超出 1-65535）一律回落到 8060，避免 nginx 起不来。
WEB_PORT=${FPBX_WEB_PORT:-8060}
case "$WEB_PORT" in
  ''|*[!0-9]*) WEB_PORT=8060 ;;
esac
if [ "$WEB_PORT" -lt 1 ] || [ "$WEB_PORT" -gt 65535 ]; then WEB_PORT=8060; fi
NGX=/etc/nginx/http.d/00-default.conf
if [ -f "$NGX" ]; then
  sed -i "s/^\([[:space:]]*\)listen [0-9]\{1,5\};/\1listen ${WEB_PORT};/" "$NGX"
  echo "[cont-init] 管理面板端口 ${WEB_PORT}"
fi

# 首次启动初始化数据库集群；已有 PG_VERSION 就跳过
if [ ! -f /var/lib/postgresql/data/PG_VERSION ]; then
  echo "[cont-init] initdb ..."
  su postgres -s /bin/sh -c "initdb -D /var/lib/postgresql/data -U postgres \
      --auth-local=trust --auth-host=md5 -E UTF8 --locale=C" >/dev/null
fi

# 公网部署的两项配置（入站 ACL / 公网地址通告）。
# 必须赶在 FreeSWITCH 起来之前跑：ACL 和 vars.xml 都是 profile 启动时读的。
if [ -x /usr/local/bin/fs-pbx-net-conf.sh ]; then
  /usr/local/bin/fs-pbx-net-conf.sh || echo "[cont-init] net-conf 失败，继续启动"
fi

echo "[cont-init] done"
