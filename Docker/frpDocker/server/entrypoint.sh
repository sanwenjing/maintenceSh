#!/bin/sh
# frps 启动器：把 token 与首份配置准备好，然后把 stage 交给 frps-agent。
# 看住 frps、心跳、按中心下发改配置，都由 agent 负责。
set -eu

# 交互调试用：docker run --rm -it <image> sh
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

BIND_PORT="${FRP_BIND_PORT:-7000}"
DASH_PORT="${FRP_DASHBOARD_PORT:-7500}"
LOG_LEVEL="${FRP_LOG_LEVEL:-info}"
TLS_FORCE="${FRP_TLS_FORCE:-false}"
DASH_USER="${FRP_DASH_USER:-}"
DASH_PASS="${FRP_DASH_PASS:-}"
ALLOW_PORTS="${FRP_ALLOW_PORTS:-}"
CONF=/data/frps.toml

mkdir -p /data/logs

if [ -n "${FRP_TOKEN:-}" ] && [ ! -s /data/token ]; then
  printf '%s' "$FRP_TOKEN" > /data/token
  chmod 600 /data/token
  echo "[i] 已把 FRP_TOKEN 写入 /data/token"
fi

if [ ! -f "$CONF" ]; then
  sed -e "s|__BIND_PORT__|${BIND_PORT}|g" \
      -e "s|__DASH_PORT__|${DASH_PORT}|g" \
      -e "s|__DASH_USER__|${DASH_USER}|g" \
      -e "s|__DASH_PASS__|${DASH_PASS}|g" \
      -e "s|__LOG_LEVEL__|${LOG_LEVEL}|g" \
      -e "s|__TLS_FORCE__|${TLS_FORCE}|g" \
      /etc/frp/frps.toml > "${CONF}.tmp"
  if [ -n "$ALLOW_PORTS" ]; then
    START="${ALLOW_PORTS%%-*}"
    END="${ALLOW_PORTS##*-}"
    printf '\nallowPorts = [{ start = %s, end = %s }]\n' "$START" "$END" >> "${CONF}.tmp"
  fi
  mv "${CONF}.tmp" "$CONF"
  echo "[i] 首次启动，已生成 $CONF"
else
  echo "[i] 使用已有 $CONF"
fi

# token 要么在文件里，要么内联在配置里；两处都没有才算错
if [ ! -s /data/token ] && ! grep -qE '^auth\.token[[:space:]]*=' "$CONF"; then
  echo "[x] 没有 token：给 FRP_TOKEN、放 /data/token，或在配置里写 auth.token" >&2
  exit 1
fi

echo "[i] $(frps --version 2>&1 | head -1) bind=${BIND_PORT} dashboard=127.0.0.1:${DASH_PORT} tls_force=${TLS_FORCE}"

# 自检行：装完 docker logs 就能一眼核对版本与镜像（与心跳上报的是同一来源）
BUILD_JSON=/etc/frp/build.json
IMG=$(sed -n 's/.*"image"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUILD_JSON" 2>/dev/null || true)
CMT=$(sed -n 's/.*"build_commit"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUILD_JSON" 2>/dev/null || true)
AT=$(sed -n 's/.*"built_at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUILD_JSON" 2>/dev/null || true)
echo "[i] 自检 frps_version=$(frps -v 2>/dev/null || true) frps_image=${IMG} build_commit=${CMT} built_at=${AT}"

exec /usr/local/bin/frps-agent
