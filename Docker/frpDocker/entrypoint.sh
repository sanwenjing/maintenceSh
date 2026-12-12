#!/bin/sh
# 启动器只做两件事：把 token 落到 /data，然后把 stage 交给 frpc-agent。
# 看住 frpc、心跳、下发配置都由 agent 负责。
set -eu

# 交互调试：docker run --rm -it <image> sh
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

mkdir -p /data/logs /data/dots

if [ -n "${FRP_TOKEN:-}" ] && [ ! -s /data/token ]; then
  printf '%s' "$FRP_TOKEN" > /data/token
  chmod 600 /data/token
  echo "[i] 已把 FRP_TOKEN 写入 /data/token"
fi

if [ ! -s /data/token ]; then
  echo "[x] 没有 token：给环境变量 FRP_TOKEN，或在 /data/token 放一份" >&2
  exit 1
fi

# 自检行：装完 docker logs 就能一眼核对版本与镜像（与心跳上报的是同一来源）
BUILD_JSON=/etc/frp/build.json
IMG=$(sed -n 's/.*"image"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUILD_JSON" 2>/dev/null || true)
CMT=$(sed -n 's/.*"build_commit"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUILD_JSON" 2>/dev/null || true)
AT=$(sed -n 's/.*"built_at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUILD_JSON" 2>/dev/null || true)
echo "[i] 自检 frpc_version=$(frpc -v 2>/dev/null || true) frpc_image=${IMG} build_commit=${CMT} built_at=${AT}"

exec /usr/local/bin/frpc-agent
