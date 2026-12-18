#!/bin/sh
# 一次性造 armv7 的 alpine 底座：repo.local.com/alpine:v3.23-armv7
#
# 为什么单独造一枚：内网 registry 的 alpine:v3.23 只有 amd64（docker pull --platform linux/arm/v7
# 直接报 does not match），armv7 的机器拉不动它。构建机又没有 qemu，不能 docker build 一枚出来，
# 所以取官方 alpine-minirootfs（armv7）解包后 docker import --platform linux/arm/v7，与 ntpsrv 的
# armv7 路线同源。版本与 amd64 那枚对齐到 3.23.3（alpine-release）。
set -e

VER=${VER:-3.23.3}
IMG=${IMG:-repo.local.com/alpine:v3.23-armv7}
URL=${URL:-http://mirrors.aliyun.com/alpine/v3.23/releases/armv7/alpine-minirootfs-$VER-armv7.tar.gz}
CACHE=/root/bak/alpine-minirootfs-$VER-armv7.tar.gz
WORK=/root/armv7-alpine

mkdir -p "$WORK" /root/bak
if [ ! -s "$CACHE" ]; then
    echo "[i] 下载 $URL"
    wget -q "$URL" -O "$CACHE"
fi
ls -l "$CACHE"

rm -rf "$WORK/rootfs"
mkdir -p "$WORK/rootfs"
tar -xzf "$CACHE" -C "$WORK/rootfs"
echo "[i] alpine-release: $(cat "$WORK/rootfs/etc/alpine-release")"

# 内网 apk 源（armv7 索引实测存在），方便以后临时在容器里排障；运行时不需要 apk
sed -i 's|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g' "$WORK/rootfs/etc/apk/repositories"

tar -C "$WORK/rootfs" --numeric-owner -cf "$WORK/rootfs.tar" .

docker import --platform linux/arm/v7 \
    --change 'ENV TZ=Asia/Shanghai' \
    --change 'CMD ["/bin/sh"]' \
    "$WORK/rootfs.tar" "$IMG" >/dev/null

rm -f "$WORK/rootfs.tar"
rm -rf "$WORK/rootfs"

echo "== 完成 =="
docker image inspect "$IMG" --format 'arch={{.Architecture}} os={{.Os}} variant={{.Variant}} size={{.Size}}'