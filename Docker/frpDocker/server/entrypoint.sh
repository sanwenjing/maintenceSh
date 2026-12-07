#!/bin/sh
# frps 启动器：env 只覆盖最常变的几个值，其余以 /data/frps.toml 为准
set -eu

# 交互调试用：docker run --rm -it <image> sh
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

BIND_PORT="${FRP_BIND_PORT:-7000}"
DASH_PORT="${FRP_DASHBOARD_PORT:-7500}"
LOG_LEVEL="${FRP_LOG_LEVEL:-info}"
TLS_FORCE="${FRP_TLS_FORCE:-false}"
CONF=/data/frps.toml

mkdir -p /data/logs

# token 落在文件里，配置中不出现明文（auth.tokenSource = file）
if [ -n "${FRP_TOKEN:-}" ] && [ ! -s /data/token ]; then
  printf '%s' "$FRP_TOKEN" > /data/token
  chmod 600 /data/token
  echo "[i] 已把 FRP_TOKEN 写入 /data/token"
fi
if [ ! -s /data/token ]; then
  echo "[x] 没有 token：给环境变量 FRP_TOKEN，或在 /data/token 放一份" >&2
  exit 1
fi

# 首次启动生成配置；之后 /data/frps.toml 存在就一律以它为准（中心下发的）
if [ ! -f "$CONF" ]; then
  sed -e "s|__BIND_PORT__|${BIND_PORT}|g" \
      -e "s|__DASH_PORT__|${DASH_PORT}|g" \
      -e "s|__LOG_LEVEL__|${LOG_LEVEL}|g" \
      -e "s|__TLS_FORCE__|${TLS_FORCE}|g" \
      /etc/frp/frps.toml > "${CONF}.tmp"
  mv "${CONF}.tmp" "$CONF"
  echo "[i] 首次启动，已生成 $CONF"
else
  echo "[i] 使用已有 $CONF"
fi

echo "[i] $(frps --version 2>&1 | head -1) bind=${BIND_PORT} dashboard=127.0.0.1:${DASH_PORT} tls_force=${TLS_FORCE}"

# frp 只能择一输出，这里落文件；再用 tail -F 镜像一份到 stdout，
# 让 docker logs 照常可用（轮转后 -F 会按文件名重新跟）
touch /data/logs/frps.log
tail -F /data/logs/frps.log 2>/dev/null &
exec frps -c "$CONF"
