#!/bin/sh
cd "$(dirname "$0")" || exit 1
[ -f ./.env ] && . ./.env
PASS=${PANEL_PASS:?需要在 .env 里设置 PANEL_PASS}
echo "=== 1883 上的真实连接（按来源 IP 统计）==="
ss -tn state established '( sport = :1883 )' 2>/dev/null | awk 'NR>1{print $4}' | cut -d: -f1 | sort | uniq -c | sort -rn
echo
echo "=== 全部建立连接的来源 ==="
ss -tn state established '( sport = :1883 )' 2>/dev/null | awk 'NR>1{print $4" <- "$5}' | head -20
echo
echo "=== 日志里非本机的连接 ==="
docker logs mosquitto 2>&1 | grep 'New client connected from' | grep -v '127.0.0.1' | tail -15
echo
echo "=== 断开事件 ==="
docker logs mosquitto 2>&1 | grep 'disconnected' | tail -8
echo
echo "=== 当前连接的 clientid 统计 ==="
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -u admin -P "$PASS" -t '$SYS/broker/clients/connected' -C 1 -W 5
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -u admin -P "$PASS" -t '$SYS/broker/subscriptions/count' -C 1 -W 5
