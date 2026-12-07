#!/bin/sh
# 健康检查：不看端口，看隧道
#
# 只探 7400 等于没测：进程活着但一条隧道都没连上，一样算健康。
# 判据：
#   - /api/status 拿得到 JSON           → 进程与服务都在
#   - 配置里没有隧道（total=0）          → 放行，空配置不算故障
#   - 至少一条 status=running           → 健康
# 注意：frpc 的隧道状态词是 running，不是 online（实测 0.69.1）
PORT="${FRP_WEB_PORT:-7400}"

st=$(wget -q -O- "http://127.0.0.1:${PORT}/api/status" 2>/dev/null)
if [ -z "$st" ]; then
  echo "frpc admin api 无响应"
  exit 1
fi

total=$(printf '%s' "$st" | grep -o '"name":' | wc -l)
online=$(printf '%s' "$st" | grep -o '"status":"running"' | wc -l)

if [ "$total" -eq 0 ]; then
  echo "ok (暂无隧道)"
  exit 0
fi

if [ "$online" -gt 0 ]; then
  echo "ok ${online}/${total} online"
  exit 0
fi

echo "0/${total} online"
exit 1
