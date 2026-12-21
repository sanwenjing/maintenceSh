#!/bin/sh
# ntpsrv 启动脚本
#   1) 建库 / 渲染 chrony 配置 / 生成面板口令
#   2) chronyd 只监听 127.0.0.1:10123（不直接对外）
#   3) gate.php 监听 0.0.0.0:123，只在上游样本新鲜时转发
#   4) nginx 顶前台当 PID 1，docker stop 能秒停
set -u

# /dev/shm 是内存盘：门控状态 state.json 写这里（每 5 秒一次，不能写 /data 磨 eMMC）
mkdir -p /data/sources.d /data/session /run/nginx /run/chrony /var/lib/chrony /dev/shm/ntpsrv
chmod 755 /dev/shm/ntpsrv

export GATE_MAX_AGE="${GATE_MAX_AGE:-48}"
export FAILOVER_AGE="${FAILOVER_AGE:-36}"
export GATE_MODE="${GATE_MODE:-drop}"
export TZ="${TZ:-Asia/Shanghai}"
SETUP_WINDOW="${SETUP_WINDOW:-300}"
export SETUP_WINDOW

# chronyd 启动后降权到 chrony 用户（PRIVDROP）：driftfile 所在目录得让它可写。
# 命令 socket 目录必须是 chrony 用户所有、且权限 0700（755 会被判 "Wrong permissions"，
# root 所有会被判 "Wrong owner"）；两种都会被它静默关掉命令 socket，之后 chronyc 一律 506。
chown chrony:chrony /run/chrony && chmod 700 /run/chrony
chown chrony:chrony /var/lib/chrony
chown chrony:chrony /data

php83 /html/cli.php init     || echo "[entrypoint] db init failed"
php83 /html/cli.php sync-env || true
php83 /html/cli.php render   || echo "[entrypoint] render conf failed"

# 每次启动重新生成恢复码并打到 stdout（经 syslogd 进 docker logs）。
# 面板不再用 nginx basic auth：登录态由 /data/auth.json + PHP session 管，
# 这样可以做"首次免密设置密码"和"忘记密码用恢复码登录"。
php83 /html/cli.php boot     || echo "[entrypoint] auth boot failed"

# chronyd 只往 syslog 写，容器里没 syslogd 就什么都看不见 —— 转进 docker logs
syslogd -n -O /dev/stdout &
sleep 0.3

chronyd -x -n -f /data/chrony.conf &
CHRONY_PID=$!

# chronyd 起来之后才能落策略（chronyc 要连 daemon）：
#   strict     → chronyc local off（未同步不答），顺手清掉历史手动偏移
#   standalone → chronyc local stratum 10（未同步也答，对外 stratum 10）
for i in 1 2 3 4 5 6 7 8 9 10; do
  sleep 0.5
  if php83 /html/cli.php policy 2>/dev/null; then break; fi
done || echo "[entrypoint] policy apply failed"

# -R：允许 php-fpm 的 pool 以 root 跑（面板与门控要执行 chronyc 的修改类命令）
/usr/sbin/php-fpm83 -D -R || echo "[entrypoint] php-fpm failed"

# gate 的日志直接写容器 stdout（docker logs），由 compose 的 logging（max-size/max-file）封顶，
# 不再落 /data —— 0.3.3 起 /data 下不写任何日志文件。
php83 /usr/local/bin/gate.php &
GATE_PID=$!

# 看门狗：chronyd 与门控谁死了就拉起来（两个都是维持服务的关键进程）。
# 这里必须用 PID（kill -0）判活，不能用 `pgrep -f gate.php`：刚 & 出去的瞬间子进程还没 exec，
# 命令行还是父 shell，pgrep 会漏判一次 → 每次启动都会多拉第二个 gate（0.3.3 及以前实测两个 gate 并存）。
(
  while true; do
    if ! kill -0 "$CHRONY_PID" 2>/dev/null; then
      echo "[watchdog] chronyd down, restarting"
      chronyd -x -n -f /data/chrony.conf &
      CHRONY_PID=$!
    fi
    if ! kill -0 "$GATE_PID" 2>/dev/null; then
      echo "[watchdog] gate down, restarting"
      php83 /usr/local/bin/gate.php &
      GATE_PID=$!
    fi
    sleep 5
  done
) &

exec /usr/sbin/nginx -g 'daemon off;'
