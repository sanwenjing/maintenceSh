#!/bin/sh
# s6 cont-init：容器启动前把目录和数据库集群准备好（root 身份执行）
set -e

mkdir -p /run/postgresql /var/lib/postgresql/data /var/cache/fusionpbx \
         /var/run/fusionpbx /var/log/freeswitch /var/log/nginx /run/nginx
chown -R postgres:postgres /run/postgresql /var/lib/postgresql
chown -R freeswitch:freeswitch /var/log/freeswitch /var/run/freeswitch

# 首次启动初始化数据库集群；已有 PG_VERSION 就跳过
if [ ! -f /var/lib/postgresql/data/PG_VERSION ]; then
  echo "[cont-init] initdb ..."
  su postgres -s /bin/sh -c "initdb -D /var/lib/postgresql/data -U postgres \
      --auth-local=trust --auth-host=md5 -E UTF8 --locale=C" >/dev/null
fi

echo "[cont-init] done"
