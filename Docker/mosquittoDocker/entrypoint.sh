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
    # 0.2：面板改 admin 密码时要同步把新密码写回这里（php-fpm 以 nginx 身份跑），
    # 所以给组写权限 660；owner 仍是 root，mosquitto 不读这个文件。
    chown root:nginx "$SECRET"
    chmod 660 "$SECRET"
fi

chown -R mosquitto:mosquitto "$LOG_DIR"
chown nginx:nginx /var/log/nginx /run/nginx

# ------------------------------------------------------------ 0.2 日志：内存 + 可选落盘
# broker 日志（log_dest file）写在 /dev/shm/mosquitto.log —— tmpfs 内存文件，不碰闪存。
# 默认不落盘；面板「日志」页的「日志写盘」开关打开时，下面 logsync 循环才把新增内容
# 增量镜像到 /mosquitto/log/mosquitto.log（20MB 封顶，超了只留最近 10MB）。
MEMLOG=/dev/shm/mosquitto.log
DISKLOG="$LOG_DIR/mosquitto.log"
MEM_MAX=2097152      # 内存日志 2MB 封顶，超了留最近 1MB（tail_log 一次最多读 300KB，够看）
MEM_KEEP=1048576
DISK_MAX=20971520    # 落盘 20MB 封顶
DISK_KEEP=10485760
NSWITCH=/var/lib/mosquitto-panel/logging.enabled

# 面板（nginx 用户）要读内存日志出「日志」页；mosquitto 自己建的文件是 600，
# 提前建好放开组读权限；nginx 已加入 mosquitto 组。
# 注意属组必须留 mosquitto —— 改成别的组 mosquitto 会警告"Future versions
# will refuse to load this file"。
touch "$MEMLOG"
chown mosquitto:mosquitto "$MEMLOG"
chmod 640 "$MEMLOG"

# 原地截断保留尾部：保持 inode 不变，mosquitto 手里 append 模式的 fd 继续有效
trim_inplace() {
    sz=$(wc -c < "$1" 2>/dev/null || echo 0)
    [ "$sz" -le "$2" ] && return 0
    if tail -c "$2" "$1" > "$1.tmp" 2>/dev/null && [ -s "$1.tmp" ]; then
        cat "$1.tmp" > "$1" && rm -f "$1.tmp"
    else
        rm -f "$1.tmp"
    fi
}

logsync() {
    off=0
    while true; do
        sleep 2
        sz=0
        if [ -f "$MEMLOG" ]; then
            sz=$(wc -c < "$MEMLOG" 2>/dev/null || echo 0)
            if [ "$sz" -gt "$MEM_MAX" ]; then
                trim_inplace "$MEMLOG" "$MEM_KEEP"
                sz=$(wc -c < "$MEMLOG" 2>/dev/null || echo 0)
            fi
        fi
        # 内存日志被截断/重建过 → 偏移归零，避免一直读到 EOF 之外
        [ "$sz" -lt "$off" ] && off=0
        if [ "$(cat "$NSWITCH" 2>/dev/null)" = "1" ] && [ "$sz" -gt "$off" ]; then
            if [ ! -f "$DISKLOG" ]; then
                touch "$DISKLOG"
                chown mosquitto:mosquitto "$DISKLOG"
                chmod 640 "$DISKLOG"
            fi
            tail -c "+$((off + 1))" "$MEMLOG" >> "$DISKLOG" 2>/dev/null || true
            off=$sz
            dsz=$(wc -c < "$DISKLOG" 2>/dev/null || echo 0)
            [ "$dsz" -gt "$DISK_MAX" ] && trim_inplace "$DISKLOG" "$DISK_KEEP"
        fi
    done
}

# 面板状态目录（审计库 audit.sqlite3、$SYS 缓存 sys.json）归 nginx。
# 这个目录一旦以 root 身份留下同名文件（镜像旧层、匿名卷、手工 touch 都会），
# sqlite 就打不开；而 lib.php 里所有 db 操作都是 try/catch 吞异常的，
# 症状是"输错一次之后登录照样不要验证码"——计数根本没写进去。
# 所以每次启动都拉一遍属主，成本为零。
mkdir -p /var/lib/mosquitto-panel
chown -R nginx:nginx /var/lib/mosquitto-panel
chmod 750 /var/lib/mosquitto-panel

# ---------------------------------------------------------------- 起 broker
logsync &
LOGSYNC_PID=$!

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
    kill -TERM "$MOSQ_PID" "$FPM_PID" "$LOGSYNC_PID" 2>/dev/null || true
    wait "$MOSQ_PID" 2>/dev/null || true
}
trap cleanup TERM INT

log "启动 nginx（PID 1 前台）"
nginx -g 'daemon off;' &
NGX_PID=$!

wait "$NGX_PID"
cleanup
