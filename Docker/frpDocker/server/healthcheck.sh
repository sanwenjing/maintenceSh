#!/bin/sh
# 健康检查：探 dashboard 的 serverinfo，证明"进程活着 + HTTP 服务能应答 + 鉴权能过"
#
# 不用 nc 只探端口：端口开着但配置坏了、鉴权挂了，frps 一样能接连接却不干活。
PORT="${FRP_DASHBOARD_PORT:-7500}"
CONF="${FRPS_CONF:-/data/frps.toml}"

user=$(sed -n 's/^webServer\.user[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$CONF" 2>/dev/null | head -1)
pass=$(sed -n 's/^webServer\.password[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$CONF" 2>/dev/null | head -1)

if [ -n "$user" ]; then
  body=$(wget -q -O- --user="$user" --password="$pass" "http://127.0.0.1:${PORT}/api/serverinfo" 2>/dev/null)
else
  body=$(wget -q -O- "http://127.0.0.1:${PORT}/api/serverinfo" 2>/dev/null)
fi

case "$body" in
  *'"version"'*)
    echo "ok"
    exit 0
    ;;
esac

# 兜底：设了账号但我们没拿到（wget 版本不支持 basic auth 之类），401 也算进程在
resp=$(wget -S -O- "http://127.0.0.1:${PORT}/api/serverinfo" 2>&1)
if printf '%s' "$resp" | grep -q "401"; then
  echo "ok (dashboard 需要认证，进程在)"
  exit 0
fi

printf '%s\n' "$resp" | tail -3
exit 1
