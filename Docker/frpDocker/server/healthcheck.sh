#!/bin/sh
# 健康检查：探 dashboard 的 serverinfo，能证明"进程活着 + HTTP 服务能应答"
#
# 不用 nc 只探端口：端口开着但配置坏了、鉴权挂了，frps 一样能接连接却不干活。
# 如果将来给 dashboard 设了账号密码，这里 401 也算活着（进程与服务都在）。
PORT="${FRP_DASHBOARD_PORT:-7500}"

resp=$(wget -S -O- "http://127.0.0.1:${PORT}/api/serverinfo" 2>&1)
rc=$?

if [ "$rc" -eq 0 ]; then
  echo "ok"
  exit 0
fi

if printf '%s' "$resp" | grep -q "401"; then
  echo "ok (dashboard 需要认证，进程在)"
  exit 0
fi

printf '%s\n' "$resp" | tail -3
exit 1
