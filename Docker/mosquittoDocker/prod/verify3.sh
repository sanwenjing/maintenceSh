#!/bin/sh
echo "=== WS 端口握手 ==="
curl -s -i --max-time 5 -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
  -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: x3JJHMbDL1EzLkh9GBhXDw==' \
  http://127.0.0.1:8083/mqtt | head -5
echo
echo "=== mosquitto 监听配置 ==="
docker exec mosquitto grep -E 'listener|protocol|allow_anonymous|plugin' /etc/mosquitto/mosquitto.conf | grep -v '^#'
echo "=== 镜像 ==="
docker images repo.local.com/mosquitto
echo "=== 容器 ==="
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'mosquitto|emqttd'
