#!/bin/sh
cd "$(dirname "$0")" || exit 1
[ -f ./.env ] && . ./.env
PASS=${PANEL_PASS:?需要在 .env 里设置 PANEL_PASS}
PORT=${PANEL_PORT:-18083}
echo "=== 面板在线客户端 ==="
curl -s -c /tmp/c.txt -X POST -H 'Content-Type: application/json' \
  -d "{\"user\":\"admin\",\"pass\":\"$PASS\",\"captcha\":\"\"}" \
  "http://127.0.0.1:$PORT/api.php?action=login" >/dev/null
curl -s -b /tmp/c.txt "http://127.0.0.1:$PORT/api.php?action=clients" | head -c 900
echo
echo "=== broker 日志里的拒绝/错误 ==="
docker logs mosquitto 2>&1 | grep -iE 'not authoris|denied|auth|error' | tail -15
echo "=== 最近连接记录 ==="
docker logs mosquitto 2>&1 | grep -E 'New client connected|as ' | tail -12
echo "=== emqttd 状态 ==="
docker inspect -f '{{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}' emqttd
echo "=== 容器 ==="
docker ps --format '{{.Names}} | {{.Image}} | {{.Status}} | {{.Ports}}' | grep -E 'mosquitto|emqttd'
rm -f /tmp/c.txt
