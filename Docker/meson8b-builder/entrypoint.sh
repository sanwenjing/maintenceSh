#!/bin/sh
# 容器启动：把镜像内置的包源同步进 <DATA_DIR>/ib/packages，重建索引，按环境变量生成 KWRT 包源，再起服务。
set -e

DATA_DIR="${DATA_DIR:-/data}"
KWRT_REPO_BASE="${KWRT_REPO_BASE:-http://repo.local.com:8080/kwrt}"
KWRT_REPO_BASE="${KWRT_REPO_BASE%/}"
KWRT_KERNEL="${KWRT_KERNEL:-6.12.121}"
if ! printf '%s' "$KWRT_REPO_BASE" | grep -Eq '^https?://[^[:space:]]+$'; then
    echo "[entrypoint] KWRT_REPO_BASE 非法：$KWRT_REPO_BASE（需 http:// 或 https:// 开头且不含空白）" >&2
    exit 1
fi
if ! printf '%s' "$KWRT_KERNEL" | grep -Eq '^[0-9A-Za-z][0-9A-Za-z._+-]*$'; then
    echo "[entrypoint] KWRT_KERNEL 非法：$KWRT_KERNEL" >&2
    exit 1
fi
FEED=/opt/feed
PKG="$DATA_DIR/ib/packages"
mkdir -p "$PKG"

# 1) 镜像内的包源为准（多退少不补：--checksum 覆盖同名，--delete 不用于保留热加包）
if [ -d "$FEED" ] && [ -n "$(ls -A "$FEED" 2>/dev/null)" ]; then
    rsync -a --checksum "$FEED"/ "$PKG"/ || cp -a "$FEED"/. "$PKG"/
fi

# 2) 热加目录：临时试包放 /data/feed-extra，不用重打镜像
if [ -d "$DATA_DIR/feed-extra" ]; then
    rsync -a --checksum "$DATA_DIR/feed-extra/" "$PKG"/ || true
fi

# 3) 重建索引（每次启动都重建，保证与目录一致）
python3 /app/feedindex.py "$PKG"

# 4) kwrt 底座：镜像里带一份干净的 ImageBuilder，首启同步到 <DATA_DIR>/kwrt（构建要写，不能直接用只读层）
if [ -d /opt/kwrt ] && [ -z "$(ls -A "$DATA_DIR/kwrt" 2>/dev/null)" ]; then
    mkdir -p "$DATA_DIR/kwrt"
    rsync -a /opt/kwrt/ "$DATA_DIR/kwrt/" || cp -a /opt/kwrt/. "$DATA_DIR/kwrt/"
fi
if [ -d /opt/kwrt-files ]; then
    mkdir -p "$DATA_DIR/kwrt-files"
    # 每次启动按校验和覆盖：镜像升级要能把新脚本带进来；不用 --delete，手工补的文件留着
    rsync -a --checksum /opt/kwrt-files/ "$DATA_DIR/kwrt-files/" || cp -a /opt/kwrt-files/. "$DATA_DIR/kwrt-files/"
fi

# 4.5) KWRT 包源：只由 KWRT_REPO_BASE / KWRT_KERNEL 生成，真正来源是内网包缓存站；
#      <DATA_DIR>/kwrt/dl 只作为 opkg 下载缓存（Makefile 的 --cache），不再当本地 offline 源。
mkdir -p "$DATA_DIR/kwrt"
CONF="$DATA_DIR/kwrt/repositories.conf"
NEWCONF="$DATA_DIR/kwrt/.repositories.conf.new"
cat > "$NEWCONF" <<EOF
## KWRT 包源（由 entrypoint 按 KWRT_REPO_BASE / KWRT_KERNEL 生成，改源请改环境变量）
src kwrt_core ${KWRT_REPO_BASE}/targets/amlogic/meson8b/${KWRT_KERNEL}
src kwrt_base ${KWRT_REPO_BASE}/packages/arm_cortex-a5_vfpv4/base
src kwrt_packages ${KWRT_REPO_BASE}/packages/arm_cortex-a5_vfpv4/packages
src kwrt_luci ${KWRT_REPO_BASE}/packages/arm_cortex-a5_vfpv4/luci
src kwrt_routing ${KWRT_REPO_BASE}/packages/arm_cortex-a5_vfpv4/routing
src kwrt_video ${KWRT_REPO_BASE}/packages/arm_cortex-a5_vfpv4/video
src kwrt_kiddin9 ${KWRT_REPO_BASE}/packages/arm_cortex-a5_vfpv4/kiddin9

## This is the local package repository, do not remove!
src imagebuilder file:packages
EOF
if [ ! -f "$CONF" ] || ! cmp -s "$NEWCONF" "$CONF"; then
    # 源变了：清掉缺包预检的旧索引缓存（服务启动后重新从缓存站拉）
    if [ -f "$CONF" ]; then
        rm -f "$DATA_DIR/onlineidx/kwrt_"*.txt "$DATA_DIR/onlineidx/small_flash.txt"
    fi
    mv -f "$NEWCONF" "$CONF"
    echo "[entrypoint] kwrt 包源：$KWRT_REPO_BASE（kernel $KWRT_KERNEL）"
else
    rm -f "$NEWCONF"
fi

# 5) 模板与打包脚本
mkdir -p "$DATA_DIR/template"
if [ -d /opt/template ] && [ -z "$(ls -A "$DATA_DIR/template" 2>/dev/null)" ]; then
    cp -a /opt/template/. "$DATA_DIR/template/"
fi
for f in build_burn.py amltool.py; do
    if [ -f "/app/$f" ]; then cp -f "/app/$f" "$DATA_DIR/$f"; fi
done

echo "[entrypoint] feed=$(grep -c '^Package: ' "$PKG/Packages" 2>/dev/null || echo 0) template=$(ls "$DATA_DIR/template" 2>/dev/null | tr '\n' ' ')"
exec python3 -u /app/server.py
