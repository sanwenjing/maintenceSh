#!/bin/sh
# 阶段 B：抓 retained → 停 EMQ → 换端口起 mosquitto → 回灌 retained → 验收
# 失败自动回滚：拉起 emqttd 并停掉 mosquitto
set -u
D=$(cd "$(dirname "$0")" && pwd)
cd "$D" || exit 1
[ -f ./.env ] && . ./.env
PASS=${PANEL_PASS:?需要在 .env 里设置 PANEL_PASS}
CLIENT_USER=${CLIENT_USER:?需要在 .env 里设置 CLIENT_USER}
CLIENT_PASS=${CLIENT_PASS:?需要在 .env 里设置 CLIENT_PASS}
OLD_HOST=${OLD_HOST:?需要在 .env 里设置 OLD_HOST}

echo "===== 1. 抓 EMQ 全部 retained ====="
docker exec mosquitto mosquitto_sub -h "$OLD_HOST" -p 1883 \
    -u "$CLIENT_USER" -P "$CLIENT_PASS" -t '#' -F '%t %p' -W 6 -C 300 > /tmp/emq_retained.txt 2>/tmp/emq_err.txt
echo "抓到 $(wc -l < /tmp/emq_retained.txt) 条"
head -3 /tmp/emq_retained.txt
if [ "$(wc -l < /tmp/emq_retained.txt)" -lt 5 ]; then
    echo "FAIL: retained 抓取太少，可能连不上 EMQ，终止（线上未动）"
    exit 1
fi

echo "===== 2. 停 EMQ（保留容器，可回滚）====="
docker update --restart=no emqttd >/dev/null 2>&1
docker stop emqttd

echo "===== 3. 切到正式端口并重建 ====="
sed -i 's/^MQTT_PORT=.*/MQTT_PORT=1883/; s/^WS_PORT=.*/WS_PORT=8083/; s/^PANEL_PORT=.*/PANEL_PORT=18083/' .env
grep PORT .env
docker-compose up -d --force-recreate 2>&1 | tail -2

st=none
for i in $(seq 1 40); do
    st=$(docker inspect -f '{{.State.Health.Status}}' mosquitto 2>/dev/null || echo none)
    [ "$st" = "healthy" ] && break
    sleep 1
done
echo "health: $st"

if [ "$st" != "healthy" ]; then
    echo "FAIL: mosquitto 没起来，自动回滚"
    docker logs --tail 40 mosquitto
    docker-compose down
    docker start emqttd
    exit 1
fi

echo "===== 4. 回灌 retained ====="
n=0
while IFS= read -r line; do
    case "$line" in
        \$SYS*) continue ;;
        "") continue ;;
    esac
    t=${line%% *}
    p=${line#* }
    [ -z "$t" ] && continue
    docker exec mosquitto mosquitto_pub -h 127.0.0.1 -p 1883 \
        -u "$CLIENT_USER" -P "$CLIENT_PASS" -t "$t" -r -m "$p" 2>/dev/null && n=$((n+1))
done < /tmp/emq_retained.txt
echo "回灌 $n 条"

echo "===== 5. 验收 ====="
echo "-- 端口监听 --"
ss -tlnp 2>/dev/null | grep -E ':1883|:8083|:18083' | awk '{print $4}'
echo "-- HA discovery 是否还在 --"
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -p 1883 -u "$CLIENT_USER" -P "$CLIENT_PASS" \
    -t 'homeassistant/#' -C 3 -W 6 | cut -c1-80
echo "-- 设备 LWT / 状态 --"
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -p 1883 -u "$CLIENT_USER" -P "$CLIENT_PASS" \
    -t 'probe/#' -t 'rf8266/#' -t 'home/#' -C 4 -W 6
echo "-- 面板 --"
curl -s -o /dev/null -w 'panel %{http_code}\n' "http://127.0.0.1:${PANEL_PORT:-18083}/"
curl -s "http://127.0.0.1:${PANEL_PORT:-18083}/healthz.php"; echo
echo "-- 连接数 --"
sleep 2
docker exec mosquitto mosquitto_sub -h 127.0.0.1 -p 1883 -u admin -P "$PASS" \
    -t '$SYS/broker/clients/connected' -C 1 -W 6
echo "-- 用户 --"
docker exec mosquitto mosquitto_ctrl -h 127.0.0.1 -p 1883 -u admin -P "$PASS" dynsec listClients 2>/dev/null
echo "===== 完成 ====="
