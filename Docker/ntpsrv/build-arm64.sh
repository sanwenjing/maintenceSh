#!/bin/sh
# 构建 arm64（aarch64）版本。
#
# 为什么不用 docker build --platform：构建机拉不到 docker hub（tonistiigi/binfmt 拉不下来），
# 装不了 qemu，arm 二进制在这台机器上根本执行不了，任何 RUN 都会失败。
# 所以改成"交叉装包"：用 amd64 的 apk 二进制以 --arch aarch64 把 arm 包解到 rootfs 里
# （apk 只是下载+解压 tar，不执行 arm 代码），配置全部用文件操作完成，最后 docker import 成镜像。
#
# 代价：镜像在这台机器上无法执行，首次真机验证只能在玩客云上做。
set -e

SRC=${SRC:-/root/git/maintenceSh/Docker/ntpsrv}
VER=${1:-0.3.4}
IMG=${IMG:-repo.local.com/ntpsrv:$VER-arm64}
WORK=/root/arm64
R=$WORK/rootfs

# 版本自述里的 commit：取 $SRC 当前的 git 短 sha；工作区脏（相对该目录）就带 -dirty 后缀
# 注意用子 shell cd，不用 git -C：构建机是 CentOS 7 的 git 1.8.3，没有 -C 选项（会静默回退成 nogit）
COMMIT=${COMMIT:-$(cd "$SRC" && git rev-parse --short HEAD 2>/dev/null || echo nogit)}
if [ -n "$(cd "$SRC" && git status --porcelain . 2>/dev/null)" ]; then COMMIT="$COMMIT-dirty"; fi
echo "  version=$VER commit=$COMMIT"

echo "== 1/6 铺 alpine minirootfs（aarch64）作为底座"
rm -rf "$WORK"
mkdir -p "$R"
# 空 rootfs 里没有 busybox 也没有 /etc/passwd，apk 装完包也启动不了容器，
# 所以先铺官方 minirootfs。apk 官方镜像站没有 armv7 的 docker 镜像，但有这个 tar。
wget -q "http://mirrors.aliyun.com/alpine/v3.23/releases/aarch64/alpine-minirootfs-3.23.0-aarch64.tar.gz" -O "$WORK/base.tgz"
tar -xzf "$WORK/base.tgz" -C "$R" 2>/dev/null || true
echo "  base: $(ls "$R" | tr '\n' ' ')"

echo "== 2/6 交叉装 aarch64 包（不执行 arm 代码，跳过 install 脚本）"
docker run --rm -v "$WORK":/w -v "$SRC":/src:ro repo.local.com/alpine:v3.23 sh -c '
set -e
# 底包的 /etc/apk/keys 只有三把（4a6a0840 / 5261cecb / 6165ee59），而 3.23 的 armv7 索引是
# 616adfeb 签的 —— 少了这把就一路 UNTRUSTED、索引里读不出任何包。从 alpine-keys 包里补全钥匙串。
mkdir -p /w/rootfs/etc/apk/keys /tmp/ak
cd /tmp
wget -q http://mirrors.aliyun.com/alpine/v3.23/main/x86_64/alpine-keys-2.6-r0.apk -O ak.apk
tar -xzf ak.apk -C /tmp/ak 2>/dev/null || true
# 完整钥匙串在 /usr/share/apk/keys（14 把），包里的 /etc/apk/keys 只有 3 把，别抄错目录
cp /tmp/ak/usr/share/apk/keys/*.pub /w/rootfs/etc/apk/keys/ 2>/dev/null || true
cp /tmp/ak/usr/share/apk/keys/*.pub /etc/apk/keys/ 2>/dev/null || true
cp /etc/apk/keys/* /w/rootfs/etc/apk/keys/
echo "keys: $(ls /w/rootfs/etc/apk/keys | wc -l)"
apk --root /w/rootfs --arch aarch64 --no-scripts --no-cache -U \
    --repository http://mirrors.aliyun.com/alpine/v3.23/main \
    --repository http://mirrors.aliyun.com/alpine/v3.23/community \
    add nginx php83 php83-fpm php83-pdo php83-pdo_sqlite php83-session \
        php83-mbstring php83-json php83-ctype chrony tzdata
'

echo "== 3/6 补 install 脚本本来会建的用户（--no-scripts 跳过了它们）"
# nginx 的 .pre-install 会建 nginx:nginx，chrony 的会建 chrony:chrony。
# 不补的话 nginx 启动报 getpwnam("nginx") failed，entrypoint 里的 chown chrony:chrony 也会失败。
add_user() { # name uid gid home
    grep -q "^$1:" "$R/etc/passwd"   || echo "$1:x:$2:$3:$1:$4:/sbin/nologin" >> "$R/etc/passwd"
    grep -q "^$1:" "$R/etc/group"    || echo "$1:x:$3:"                   >> "$R/etc/group"
    grep -q "^$1:" "$R/etc/shadow"   || echo "$1:!::0:::::"               >> "$R/etc/shadow"
}
add_user nginx  100 101 /var/lib/nginx
add_user chrony 101 102 /var/lib/chrony

echo "== 4/6 装进面板与门控，做与 Dockerfile 相同的文件操作"
mkdir -p "$R/html" "$R/data/sources.d" "$R/data/session" \
         "$R/run/nginx" "$R/run/chrony" "$R/var/lib/chrony" "$R/dev/shm/ntpsrv"
cp -r "$SRC/web/." "$R/html/"
cp "$SRC/gate.php" "$R/usr/local/bin/gate.php"
cp "$SRC/entrypoint.sh" "$R/entrypoint.sh"
cp "$SRC/default.conf" "$R/etc/nginx/http.d/ntpsrv.conf"
rm -f "$R/etc/nginx/http.d/default.conf" "$R/entrypoint.sh.orig"
rm -rf "$R/var/www/localhost" "$R/var/cache/apk"/*
chmod +x "$R/entrypoint.sh"
chmod 0700 "$R/data/session"
ln -sf /usr/share/zoneinfo/Asia/Shanghai "$R/etc/localtime"

# php-fpm：root 跑 + clear_env=no（与 Dockerfile 第 4 步一致）
sed -i 's/^user = .*/user = root/; s/^group = .*/group = root/; s/^clear_env = .*/clear_env = no/' \
    "$R/etc/php83/php-fpm.d/www.conf"
grep -q '^clear_env' "$R/etc/php83/php-fpm.d/www.conf" || echo 'clear_env = no' >> "$R/etc/php83/php-fpm.d/www.conf"
{
  echo 'upload_max_filesize = 2M'
  echo 'post_max_size = 4M'
  echo 'max_execution_time = 30'
  echo 'display_errors = Off'
  echo 'error_log = /proc/self/fd/2'
} > "$R/etc/php83/conf.d/99-ntpsrv.ini"

printf '{"name":"ntpsrv","version":"%s","commit":"%s","build_time":"%s","arch":"aarch64"}\n' \
    "$VER" "$COMMIT" "$(date -Iseconds)" > "$R/etc/ntpsrv-build.json"

echo "== 5/6 打包并 import 成镜像（--platform linux/arm64）"
tar -C "$R" --numeric-owner -cf "$WORK/rootfs.tar" .
docker import --platform linux/arm64 \
    --change 'ENV TZ=Asia/Shanghai' \
    --change 'ENV SETUP_WINDOW=300' \
    --change 'ENV GATE_MAX_AGE=48' \
    --change 'ENV GATE_MODE=drop' \
    --change 'LABEL org.opencontainers.image.title=ntpsrv' \
    --change "LABEL org.opencontainers.image.version=$VER" \
    --change 'EXPOSE 80 123/udp' \
    --change 'HEALTHCHECK --interval=30s --timeout=6s --start-period=60s --retries=3 CMD wget -q -O /dev/null http://127.0.0.1/healthz || exit 1' \
    --change 'ENTRYPOINT ["/entrypoint.sh"]' \
    "$WORK/rootfs.tar" "$IMG" >/dev/null

echo "== 6/6 自检（只能查结构，执行验证要上玩客云）"
docker image inspect "$IMG" --format 'arch={{.Architecture}} os={{.Os}} size={{.Size}}'
for f in /html/index.php /html/api.php /html/cli.php /usr/local/bin/gate.php \
         /entrypoint.sh /etc/nginx/http.d/ntpsrv.conf /etc/php83/php-fpm.d/www.conf \
         /usr/sbin/chronyd /usr/sbin/nginx /usr/bin/php83; do
    if [ -e "$R$f" ]; then echo "  ok   $f"; else echo "  MISS $f"; fi
done
grep -c 'user = root' "$R/etc/php83/php-fpm.d/www.conf" | sed 's/^/  www.conf root 行数: /'
grep -c '^clear_env = no' "$R/etc/php83/php-fpm.d/www.conf" | sed 's/^/  clear_env 行数: /'
echo "== 完成：$IMG（镜像大小按 docker images 看）"
