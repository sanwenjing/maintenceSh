#!/bin/sh
# ============================================================================
# mosquitto + 面板 启动脚本
#
# 顺序：dynsec 初始化 → 权限修正 → 起 broker → 等端口真能认证 → 补 admin ACL
#       → 起 php-fpm → 前台 nginx
#
# 踩过的坑（2026-12 实测）：
#   dynsec 配置文件由 root 生成时权限是 root:640，插件以 mosquitto 用户运行，
#   读不到会静默降级——日志里只有一行 "File is not readable"，然后所有连接
#   都被拒。所以 chown 必须做，而且必须在 broker 启动之前做。
# ============================================================================
set -eu

DATA_DIR=/mosquitto/data
LOG_DIR=/mosquitto/log
DYNCFG="$DATA_DIR/dynamic-security.json"
SECRET="$DATA_DIR/admin.secret"
ADMIN_USER="${PANEL_USER:-admin}"

log() { echo "[entrypoint] $*"; }

mkdir -p "$DATA_DIR" "$LOG_DIR" /run/nginx /var/log/nginx

# data 目录必须归 mosquitto：dynsec 每次改完配置要在这个目录里写回文件，
# 目录是 root:root 时它会静默失败（日志一行 "File is not writable"），
# 表现就是面板加的用户重启全丢。这一步要在 broker 启动前做。
chown mosquitto:mosquitto "$DATA_DIR"
chmod 750 "$DATA_DIR"

# ---------------------------------------------------------------- dynsec 初始化
ADMIN_PASS=""
if [ ! -s "$DYNCFG" ]; then
    if [ -n "${PANEL_PASS:-}" ]; then
        ADMIN_PASS="$PANEL_PASS"
    else
        ADMIN_PASS=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-16)
    fi
    log "首次启动，初始化 dynamic-security，管理员账号: $ADMIN_USER"
    mosquitto_ctrl dynsec init "$DYNCFG" "$ADMIN_USER" "$ADMIN_PASS" >/dev/null
    umask 027
    printf '%s' "$ADMIN_PASS" > "$SECRET"
    log "面板登录密码已生成，见 /mosquitto/data/admin.secret 或 docker logs 首行"
    log "========== PANEL PASSWORD: $ADMIN_PASS =========="
else
    log "沿用已有 $DYNCFG"
    if [ -s "$SECRET" ]; then
        ADMIN_PASS=$(cat "$SECRET")
    elif [ -n "${PANEL_PASS:-}" ]; then
        ADMIN_PASS="$PANEL_PASS"
    else
        log "警告：有 dynsec 配置但读不到 admin.secret，面板无法操作 broker；"
        log "      请设置 PANEL_PASS，或删掉 $DYNCFG 让脚本重建（会丢全部用户）"
    fi
fi

chown mosquitto:mosquitto "$DYNCFG"
chmod 600 "$DYNCFG"

if [ -f "$SECRET" ]; then
    chown root:nginx "$SECRET"
    chmod 640 "$SECRET"
fi

chown -R mosquitto:mosquitto "$LOG_DIR"
# 面板（nginx 用户）要读日志文件出"日志"页。mosquitto 自己建的文件是
# 600 mosquitto:mosquitto，所以提前建好放开组读权限；nginx 已加入 mosquitto 组。
# 注意属组必须留 mosquitto —— 改成别的组 mosquitto 会警告"Future versions
# will refuse to load this file"。
touch "$LOG_DIR/mosquitto.log"
chown mosquitto:mosquitto "$LOG_DIR/mosquitto.log"
chmod 640 "$LOG_DIR/mosquitto.log"
chown nginx:nginx /var/log/nginx /run/nginx

# ---------------------------------------------------------------- 起 broker
log "启动 mosquitto"
mosquitto -c /etc/mosquitto/mosquitto.conf &
MOSQ_PID=$!

# 等 broker 起来。判据不能用"订阅 $SYS 成功"：
# default_acl_access deny 下 admin 角色此时还没有 $SYS 订阅权限，
# 用它探测会永远失败（这个坑踩过）。dynsec 的管理通道在 init 时就已授权，
# 用它当探针才准。
i=0
READY=0
while [ $i -lt 40 ]; do
    if mosquitto_ctrl -h 127.0.0.1 -p 1883 -u "$ADMIN_USER" -P "$ADMIN_PASS" \
         dynsec getRole admin >/dev/null 2>&1; then
        READY=1
        break
    fi
    i=$((i + 1))
    sleep 0.5
done
if [ $READY -ne 1 ]; then
    log "broker 20 秒内没有响应管理通道，继续启动但面板会报 broker 异常"
else
    log "broker 就绪"
fi

# ---------------------------------------------------------------- 补 admin 权限
# init 生成的 admin 角色只有 $CONTROL 权限：读不了 $SYS、也发不了普通消息。
# 面板的概览和调试台都要用它，所以每次启动都保证这两条 ACL 在。
# 注意不能像以前那样吞掉错误——之前 addRoleACL 静默失败，结果面板"发布"
# 看着成功（QoS0 无回执），消息其实全被丢了。
if [ $READY -eq 1 ]; then
    for spec in subscribePattern publishClientSend; do
        out=$(mosquitto_ctrl -h 127.0.0.1 -p 1883 -u "$ADMIN_USER" -P "$ADMIN_PASS" \
                dynsec addRoleACL admin "$spec" '#' allow 2>&1 || true)
        case "$out" in
            *"already exists"*) ;;
            *"Error"*|*"error"*) log "警告：补 admin 的 $spec # 权限失败: $out" ;;
        esac
    done
fi

# 补完 ACL 再验一次：这一步不通过，面板概览和调试台就是空的
if [ $READY -eq 1 ]; then
    if mosquitto_sub -h 127.0.0.1 -p 1883 -u "$ADMIN_USER" -P "$ADMIN_PASS" \
         -t '$SYS/broker/version' -C 1 -W 2 >/dev/null 2>&1; then
        log "admin 可读取 \$SYS"
    else
        log "警告：admin 仍读不到 \$SYS，面板概览会空白，检查 dynsec 的 admin 角色 ACL"
    fi
fi

# ---------------------------------------------------------------- 面板
log "启动 php-fpm83"
/usr/sbin/php-fpm83 -F &
FPM_PID=$!

cleanup() {
    log "收到停止信号，收尾"
    kill -TERM "$MOSQ_PID" "$FPM_PID" 2>/dev/null || true
    wait "$MOSQ_PID" 2>/dev/null || true
}
trap cleanup TERM INT

log "启动 nginx（PID 1 前台）"
nginx -g 'daemon off;' &
NGX_PID=$!

wait "$NGX_PID"
cleanup
