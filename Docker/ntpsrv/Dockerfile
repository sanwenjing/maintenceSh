# ntpsrv —— 局域网 NTP 服务器（chrony + Web 配置面板 + 上游失联即拒服的门控）
#
# 为什么一个容器里四个进程（chronyd / gate / php-fpm / nginx）：
#   门控必须能直接读 chronyd 的实时状态（chronyc），配置面板必须能写 chronyd 的配置并让它
#   热加载；拆成多个容器就要跨容器共享命令 socket、配置目录和"最后一跳"的 UDP，只会多出
#   三个失败点，不换来任何隔离收益。故按 image-skill 的例外条款处理：体积目标 60MB 以内，
#   实际大小与构成写在 readme.md「已知取舍」。
#
# 底座：repo.local.com/alpine:v3.23（内网唯一可用的两个版本之一，另一个 v3.9 只有 PHP7.2）
# 源：apk 只走 repo.local.com:8080，禁止改公网
#
# 构建：
#   docker build -t repo.local.com/ntpsrv:0.3.3 \
#     --build-arg BUILD_ID=0.3.3 --build-arg BUILD_COMMIT=<sha> --build-arg BUILD_TIME=<ISO8601> .

FROM repo.local.com/alpine:v3.23
MAINTAINER SANWENJING <42565592+sanwenjing@users.noreply.github.com>

# 面板用户名固定 admin；密码不入镜像，首次启动后在网页上设（或 docker logs 里的恢复码）。
ENV TZ=Asia/Shanghai \
    SETUP_WINDOW=300 \
    GATE_MAX_AGE=48 \
    GATE_MODE=drop

# 1) 换内网源（https 与 http 一起换，内网源没有 TLS）并装运行时。
#    换源与安装必须在同一层：单独一条 `apk update` 会留下 2.9MB 的索引缓存进镜像（实测）。
#    chrony 提供时间服务，php83 提供面板与门控（门控用 php 写，不引入新语言/新二进制）
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories && \
    apk add --no-cache \
        nginx \
        php83 \
        php83-fpm \
        php83-pdo \
        php83-pdo_sqlite \
        php83-session \
        php83-mbstring \
        php83-json \
        php83-ctype \
        chrony \
        tzdata && \
    ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    rm -rf /var/cache/apk/* /var/www/localhost

# 3) 目录。chrony 的 drift 落 /data（容器重造不丢）。
#    日志一律走 stdout（docker logs，由 compose 的 logging 封顶），不落 /data；
#    门控状态 state.json 放 /dev/shm（内存盘），只在运行时存在、重启由 gate 重建。
RUN mkdir -p /html /data/sources.d /data/session /run/nginx /run/chrony /var/lib/chrony && \
    rm -f /etc/nginx/http.d/default.conf && \
    chmod 0700 /data/session

COPY default.conf /etc/nginx/http.d/ntpsrv.conf
COPY web/ /html/
COPY gate.php /usr/local/bin/gate.php
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 4) php-fpm 用 root 跑（门控与面板要执行 chronyc 的修改类命令，命令 socket 是 root-only），
#    clear_env=no 让 WEB_* 这类变量能进到 pool 里
RUN sed -i 's/^user = .*/user = root/; s/^group = .*/group = root/; s/^clear_env = .*/clear_env = no/' \
        /etc/php83/php-fpm.d/www.conf && \
    (grep -q '^clear_env' /etc/php83/php-fpm.d/www.conf || echo 'clear_env = no' >> /etc/php83/php-fpm.d/www.conf) && \
    { \
      echo 'upload_max_filesize = 2M'; \
      echo 'post_max_size = 4M'; \
      echo 'max_execution_time = 30'; \
      echo 'display_errors = Off'; \
      echo 'error_log = /proc/self/fd/2'; \
    } > /etc/php83/conf.d/99-ntpsrv.ini

# 5) 版本自述：/healthz 与面板里的版本都读这个文件
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
RUN printf '{"name":"ntpsrv","version":"%s","commit":"%s","build_time":"%s"}\n' \
        "$BUILD_ID" "$BUILD_COMMIT" "$BUILD_TIME" > /etc/ntpsrv-build.json
LABEL org.opencontainers.image.title="ntpsrv" \
      org.opencontainers.image.version="$BUILD_ID" \
      org.opencontainers.image.revision="$BUILD_COMMIT"

EXPOSE 80 123/udp

# 探活要拉通整条链：gate 是否开门、chronyd 是否在跑、/data 是否有空间
HEALTHCHECK --interval=30s --timeout=6s --start-period=60s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1/healthz || exit 1

ENTRYPOINT ["/entrypoint.sh"]
