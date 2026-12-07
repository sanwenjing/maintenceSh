#!/bin/bash
# 在 150 上跑：假后台 + frps + frpc(agent)，验证心跳/下发/热加载/删隧道/日志/失败回滚
set -u
IMG=${IMG:-repo.local.com/alpine-frp:0.69.1}
FRPS=repo.local.com/alpine-frp-server:0.69.1

docker rm -f frps-t frpc-t >/dev/null 2>&1
rm -rf /tmp/frpc-data /tmp/mock_host.log
mkdir -p /tmp/frpc-data

docker run -d --name frps-t --network host -e FRP_TOKEN=tok123 "$FRPS" >/dev/null
python3 /tmp/mock_host.py &
MOCK=$!
sleep 2

docker run -d --name frpc-t --network host --hostname osticket \
  -v /tmp/frpc-data:/data \
  -e FRP_API_URL=http://127.0.0.1:18099/hostadd.php \
  -e FRP_API_KEY=hk_test \
  -e FRP_HOSTNAME=osticket \
  -e FRP_HEARTBEAT=8 \
  -e FRP_SERVER_ADDR=127.0.0.1 \
  -e FRP_SERVER_PORT=17000 \
  -e FRP_TOKEN=seed \
  "$IMG" >/dev/null

sleep 75

echo "===== agent 日志 ====="
docker logs frpc-t 2>&1 | tail -45
echo
echo "===== 最终配置 ====="
cat /tmp/frpc-data/frpc.toml
echo "===== 最终隧道 ====="
docker exec frpc-t wget -qO- http://127.0.0.1:7400/api/status
echo
echo "===== 后台收到 ====="
python3 - <<'EOF'
import json
for i, line in enumerate(open('/tmp/mock_host.log')):
    d = json.loads(line)
    print(i + 1, d.get('action'),
          '| applied_rev=', d.get('applied_rev'),
          '| rev=', d.get('rev'),
          '| result=', d.get('result'),
          '| err=', (d.get('error') or '')[:50],
          '| lines=', (d.get('lines') or '')[:40])
EOF
echo "===== 状态文件 ====="
cat /tmp/frpc-data/agent-state.json
echo
echo "===== 隧道实测 ====="
(exec 3<>/dev/tcp/127.0.0.1/17001 && head -c 20 <&3) 2>/dev/null && echo "" || echo "17001 未连通"
echo "===== health ====="
docker inspect -f '{{.State.Health.Status}}' frpc-t

# 收尾
docker rm -f frps-t frpc-t >/dev/null 2>&1
kill $MOCK 2>/dev/null
exit 0
