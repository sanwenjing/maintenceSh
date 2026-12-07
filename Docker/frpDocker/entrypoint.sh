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

exec /usr/local/bin/frpc-agent
