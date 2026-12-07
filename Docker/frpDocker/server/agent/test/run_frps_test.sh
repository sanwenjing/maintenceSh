#!/bin/bash
# 在 150 上跑：假后台 + frps(agent) + 一个 frpc，验证下发/换token/扩端口池/强制TLS
set -u
IMG_S=${IMG_S:-repo.local.com/alpine-frp-server:0.69.1}
IMG_C=${IMG_C:-repo.local.com/alpine-frp:0.69.1}
ROOT=/tmp/frps-t

docker rm -f frps-t frpc-t >/dev/null 2>&1
pkill -f mock_host_frps.py >/dev/null 2>&1
rm -rf $ROOT /tmp/mock_frps.log; mkdir -p $ROOT/frps $ROOT/frpc

# 模拟打包端：配置里内联 auth.token（不给 /data/token），带 dashboard 账号
cat > $ROOT/frps/frps.toml <<'EOF'
bindAddr = "0.0.0.0"
bindPort = 17000
auth.token = "oldtok"
webServer.addr = "127.0.0.1"
webServer.port = 7500
webServer.user = "probe"
webServer.password = "probe123"
transport.tls.force = false
log.to = "/data/logs/frps.log"
log.level = "info"
allowPorts = [{ start = 16000, end = 16019 }]
EOF

python3 /tmp/mock_host_frps.py >/tmp/mock_frps.err 2>&1 &
MOCK=$!
sleep 2

docker run -d --name frps-t --network host -v $ROOT/frps:/data \
  -e FRPS_API_URL=http://127.0.0.1:18098/hostadd.php \
  -e FRPS_API_KEY=hk_test \
  -e FRPS_NAME=主站 \
  -e FRPS_HEARTBEAT=8 \
  -e FRP_BIND_PORT=17000 \
  "$IMG_S" >/dev/null

sleep 25

echo "===== agent 日志 ====="
docker logs frps-t 2>&1 | grep -E "^\[agent\]|^frps \| 20" | tail -25
echo
echo "===== 配置现状（token 应已转成 tokenSource，allowPorts 应扩到 16024）====="
grep -vE "^#|^$" $ROOT/frps/frps.toml
echo
echo "===== dashboard 实测 ====="
python3 /tmp/probe.py http://127.0.0.1:7500/api/serverinfo probe probe123
echo
echo "===== 新 token 能不能连（frpc 用 newtok）====="
mkdir -p $ROOT/frpc
cat > $ROOT/frpc/frpc.toml <<'EOF'
serverAddr = "127.0.0.1"
serverPort = 17000
auth.tokenSource.type = "file"
auth.tokenSource.file.path = "/data/token"
log.to = "/data/logs/frpc.log"
log.level = "info"
webServer.addr = "127.0.0.1"
webServer.port = 7400
transport.tls.enable = true
[[proxies]]
name = "sip"
type = "tcp"
localIP = "127.0.0.1"
localPort = 22
remotePort = 16021
EOF
printf 'newtok' > $ROOT/frpc/token; chmod 600 $ROOT/frpc/token
docker run -d --name frpc-t --network host -v $ROOT/frpc:/data "$IMG_C" >/dev/null
sleep 6
docker logs frpc-t 2>&1 | grep -viE "http/middleware|api/status" | tail -5
echo "-- 16021 实测 --"
(exec 3<>/dev/tcp/127.0.0.1/16021 && head -c 20 <&3) 2>/dev/null && echo "" || echo "16021 未连通"
echo
echo "===== 旧 token 应被拒 ====="
mkdir -p $ROOT/frpc2
sed 's/16021/16022/' $ROOT/frpc/frpc.toml > $ROOT/frpc2/frpc.toml
printf 'oldtok' > $ROOT/frpc2/token; chmod 600 $ROOT/frpc2/token
sed -i 's|webServer.port = 7400|webServer.port = 7401|' $ROOT/frpc2/frpc.toml
docker run -d --name frpc-t2 --network host -v $ROOT/frpc2:/data "$IMG_C" >/dev/null
sleep 5
docker logs frpc-t2 2>&1 | grep -iE "token|login" | tail -3
echo
echo "===== 健康 ====="
docker inspect -f '{{.State.Health.Status}}' frps-t
echo "===== 后台收到 ====="
python3 - <<'EOF'
import json
for i, line in enumerate(open('/tmp/mock_frps.log')):
    d = json.loads(line)
    print(i + 1, d.get('action'), '| name=', d.get('name'), '| allow_ports=', d.get('allow_ports'),
          '| token_fp=', d.get('token_fp'), '| applied_rev=', d.get('applied_rev'),
          '| proxies=', (d.get('proxies') or '')[:60])
EOF

docker rm -f frps-t frpc-t frpc-t2 >/dev/null 2>&1
kill $MOCK 2>/dev/null
exit 0
