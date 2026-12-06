#!/bin/sh
# 阶段 A：在备用端口起一套，把账号建好、连通性验完，不碰线上 EMQ。
# 用法：先 cp .env.example .env 并填好 PANEL_PASS / CLIENT_USERS / CLIENT_PASS / 备用端口，再 sh stage_a.sh
set -u
D=$(cd "$(dirname "$0")" && pwd)
cd "$D" || exit 1
[ -f ./.env ] && . ./.env
PASS=${PANEL_PASS:?需要在 .env 里设置 PANEL_PASS}
CLIENT_USERS=${CLIENT_USERS:?需要在 .env 里设置 CLIENT_USERS（空格分隔）}
CLIENT_PASS=${CLIENT_PASS:?需要在 .env 里设置 CLIENT_PASS}

mkdir -p data log certs

echo "== 起实例（11883/18085）=="
docker-compose up -d 2>&1 | tail -2
for i in $(seq 1 40); do
    st=$(docker inspect -f '{{.State.Health.Status}}' mosquitto 2>/dev/null || echo none)
    [ "$st" = "healthy" ] && break
    sleep 1
done
echo "health: $st"
if [ "$st" != "healthy" ]; then
    echo "FAIL: 没起来，日志尾部："
    docker logs --tail 30 mosquitto
    exit 1
fi

echo "== 面板密码 =="
cat data/admin.secret; echo

echo "== 建用户 $CLIENT_USERS =="
CTL="docker exec mosquitto mosquitto_ctrl -h 127.0.0.1 -p 1883 -u admin -P $PASS dynsec"
$CTL createRole all-rw 2>&1 | head -2
$CTL addRoleACL all-rw subscribePattern '#' allow 2>&1 | head -1
$CTL addRoleACL all-rw publishClientSend '#' allow 2>&1 | head -1
for u in $CLIENT_USERS; do
    $CTL createClient "$u" -p "$CLIENT_PASS" 2>&1 | head -1
    $CTL addClientRole "$u" all-rw 2>&1 | head -1
done

U1=${CLIENT_USERS%% *}
echo "== 用 $U1 实测收发 =="
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -p 1883 -u "$U1" -P "$CLIENT_PASS" -t 'prodtest/#' -C 1 -W 5 > /tmp/sub.out 2>&1 &
SUB=$!
sleep 1
docker exec mosquitto mosquitto_pub -h 127.0.0.1 -p 1883 -u "$U1" -P "$CLIENT_PASS" -t 'prodtest/hello' -m 'ok' 2>&1
wait $SUB
echo "订阅端收到: $(cat /tmp/sub.out)"

echo "== retained 写入测试 =="
docker exec mosquitto mosquitto_pub -h 127.0.0.1 -p 1883 -u "$U1" -P "$CLIENT_PASS" -t 'prodtest/retain' -m 'r1' -r
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -p 1883 -u "$U1" -P "$CLIENT_PASS" -t 'prodtest/retain' -C 1 -W 5
docker exec mosquitto mosquitto_pub -h 127.0.0.1 -p 1883 -u "$U1" -P "$CLIENT_PASS" -t 'prodtest/retain' -n -r

echo "== 面板可达 =="
curl -s -o /dev/null -w 'panel %{http_code}\n' http://127.0.0.1:18085/
curl -s http://127.0.0.1:18085/healthz.php; echo

echo "== 用户列表 =="
$CTL listClients 2>&1 | head -10
