#!/bin/sh
# 容器启动：把镜像内置的包源同步进 /data/ib/packages，重建索引，再起服务。
set -e

FEED=/opt/feed
PKG=/data/ib/packages
mkdir -p "$PKG"

# 1) 镜像内的包源为准（多退少不补：--checksum 覆盖同名，--delete 不用于保留热加包）
if [ -d "$FEED" ] && [ -n "$(ls -A "$FEED" 2>/dev/null)" ]; then
    rsync -a --checksum "$FEED"/ "$PKG"/ || cp -a "$FEED"/. "$PKG"/
fi

# 2) 热加目录：临时试包放 /data/feed-extra，不用重打镜像
if [ -d /data/feed-extra ]; then
    rsync -a --checksum /data/feed-extra/ "$PKG"/ || true
fi

# 3) 重建索引（每次启动都重建，保证与目录一致）
python3 /app/feedindex.py "$PKG"

# 4) kwrt 底座：镜像里带一份干净的 ImageBuilder，首启同步到 /data/kwrt（构建要写，不能直接用只读层）
if [ -d /opt/kwrt ] && [ -z "$(ls -A /data/kwrt 2>/dev/null)" ]; then
    mkdir -p /data/kwrt
    rsync -a /opt/kwrt/ /data/kwrt/ || cp -a /opt/kwrt/. /data/kwrt/
fi
if [ -d /opt/kwrt-files ]; then
    mkdir -p /data/kwrt-files
    # 每次启动按校验和覆盖：镜像升级要能把新脚本带进来；不用 --delete，手工补的文件留着
    rsync -a --checksum /opt/kwrt-files/ /data/kwrt-files/ || cp -a /opt/kwrt-files/. /data/kwrt-files/
fi

# 4.5) 离线兜底源：/data/kwrt/dl 里留着的 ipk 直接当本地源用（断网时的最后一层）
CONF=/data/kwrt/repositories.conf
if [ -f "$CONF" ] && ! grep -q "^src offline " "$CONF"; then
    printf '\nsrc offline file:/data/kwrt/dl\n' >> "$CONF"
fi

# 4.6) 给离线源重建索引：dl 里攒的 ipk 要有一份 Packages 才找得到
if [ -d /data/kwrt/dl ] && ls /data/kwrt/dl/*.ipk >/dev/null 2>&1; then
    python3 /app/feedindex.py /data/kwrt/dl >/dev/null 2>&1 || true
fi

# 5) 模板与打包脚本
mkdir -p /data/template
if [ -d /opt/template ] && [ -z "$(ls -A /data/template 2>/dev/null)" ]; then
    cp -a /opt/template/. /data/template/
fi
for f in build_burn.py amltool.py; do
    if [ -f "/app/$f" ]; then cp -f "/app/$f" "/data/$f"; fi
done

echo "[entrypoint] feed=$(grep -c '^Package: ' "$PKG/Packages" 2>/dev/null || echo 0) template=$(ls /data/template 2>/dev/null | tr '\n' ' ')"
exec python3 -u /app/server.py
