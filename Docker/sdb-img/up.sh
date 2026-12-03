#!/bin/sh
# 起沙箱：先加防火墙规则，再起容器。重复执行是安全的。
set -e
cd "$(dirname "$0")"

IP=172.30.99.2
NET=172.30.99.0/24

# 1) 掐出站：这个容器发起的、目的地不在本网段的新连接，一律丢
#    已建立连接放行 —— 否则宿主映射过来的请求回不去
if ! iptables -C DOCKER-USER -s $IP ! -d $NET -m conntrack --ctstate NEW -j DROP 2>/dev/null; then
    iptables -I DOCKER-USER 1 -s $IP ! -d $NET -m conntrack --ctstate NEW -j DROP
    echo "已加防火墙规则：$IP 出站受限"
else
    echo "防火墙规则已存在"
fi

# 2) 起容器
docker-compose up -d

# 3) 看一眼
sleep 3
# 设了令牌就是 401（服务活着、在拦人）；没设令牌才是 200。两种都算起来。
if [ -n "${SANDBOX_TOKEN:-}" ]; then
    HDR="X-Sandbox-Token: $SANDBOX_TOKEN"
else
    HDR="X-Sandbox-Token:"
fi
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "$HDR" http://127.0.0.1:${PORT:-8099}/health || true)
echo "health=$CODE"
{ [ "$CODE" = "200" ] || [ "$CODE" = "401" ]; } || { echo "起是起来了，但探活不通，看 docker-compose logs"; exit 1; }
echo "OK"
