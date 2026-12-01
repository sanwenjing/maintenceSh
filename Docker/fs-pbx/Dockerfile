# fs-pbx —— 单机一体语音交换 + 管理面板镜像
#
# 【体积例外说明】按 image-skill「小而精」例外条款：
#   为什么不能拆：这是一台要交付到公网单机上的语音服务器。FreeSWITCH 与它的
#     Web 面板必须同容器，才能共享 /etc/freeswitch 配置目录（面板直接生成 FS 的
#     XML 配置）、录音目录和 unix socket。拆成多镜像会引入跨容器配置同步，
#     对一个不读代码的使用者来说是不可维护的。
#   体积目标：v0.4 ≤ 400MB（FusionPBX 源码解压后本身就 135MB）。
#
# 底座：内网 alpine v3.23（内网源唯一可用版本之一）
FROM repo.local.com/alpine:v3.23

LABEL description="FreeSWITCH + FusionPBX all-in-one voice server"

ENV TZ=Asia/Shanghai

# s6-overlay 默认给服务 3s 宽限 + 收尾再等 3s，docker stop 实测要 8s。
# FS 自己关停只要 1.4s，把两段宽限压到 1s 以内，做到「秒停」。
ENV S6_SERVICES_GRACETIME=500 \
    S6_KILL_GRACETIME=500

# 首次启动用；容器起来后都可以用 -e 覆盖。
# 数据库只监听 127.0.0.1，这些默认值不出容器。
ENV FPBX_DB_HOST=127.0.0.1 \
    FPBX_DB_NAME=fusionpbx \
    FPBX_DB_USER=fusionpbx \
    FPBX_DB_PASS=fpbx_local_only \
    FPBX_ADMIN_USER=admin \
    FPBX_ADMIN_PASS=FusionPBX2026! \
    FPBX_DOMAIN= \
    FPBX_LANGUAGE=zh-cn

# 默认分机：首启自动建，一部署就能互拨。
#   FPBX_DEFAULT_EXTENSIONS=1001,1002  -> 要建的分机号，留空则一个都不建
#   FPBX_DEFAULT_EXT_PASS=xxx          -> 统一密码；留空则每个分机随机生成并打在启动日志
ENV FPBX_DEFAULT_EXTENSIONS=1001,1002 \
    FPBX_DEFAULT_EXT_PASS=

# RTP 媒体端口段：3000 个口（约 1500 路并发）。公网部署时安全组只放这一段。
ENV FPBX_RTP_START=16384 \
    FPBX_RTP_END=19384

# 磁盘增长策略：保留天数。改这里不用重建镜像，docker run -e 覆盖即可。
# 录音目录和 v_xml_cdr 的大小完全由这几个数字决定。
ENV FPBX_KEEP_RECORDINGS_DAYS=30 \
    FPBX_KEEP_CDR_DAYS=30 \
    FPBX_KEEP_VOICEMAIL_DAYS=30 \
    FPBX_KEEP_MISC_DAYS=30

# ---- 源改写 + 时区（副本落地后立刻删 tzdata，净增 0）----
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache tzdata \
 && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
 && echo Asia/Shanghai > /etc/timezone \
 && apk del tzdata

# ---- 语音识别：whisper.cpp（本机离线，不联网、不需要密钥）----
# 上游没有 alpine 包，单独编一个静态链接的 whisper-cli（1.7MB），
# 只依赖镜像本来就有的 libstdc++，运行期不背包袱。
FROM repo.local.com/alpine:v3.23 AS whisperbuild
RUN apk add --no-cache build-base cmake curl \
 && curl -sL -o /tmp/w.tar.gz https://ghproxy.net/https://github.com/ggml-org/whisper.cpp/archive/refs/tags/v1.7.4.tar.gz \
 && mkdir -p /w && tar xzf /tmp/w.tar.gz -C /w --strip-components=1 \
 && cd /w && cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
      -DWHISPER_BUILD_TESTS=OFF -DGGML_OPENMP=OFF >/dev/null \
 && cmake --build build -j4 --target whisper-cli >/dev/null

# ---- 主镜像 ----
FROM repo.local.com/alpine:v3.23

# ---- 运行依赖 ----
# freeswitch-sample-config：FusionPBX 首启前要先能起 FS；面板接管后这份样例会被覆盖。
# 瘦身：fonts(10.4M) 只服务会议/verto 字幕，htdocs(3.9M) 是 verto 网页客户端，都不用。
RUN apk add --no-cache \
      freeswitch freeswitch-sample-config \
      freeswitch-sounds-en-us-callie-8000 freeswitch-sounds-music-8000 \
      nginx \
      php83 php83-fpm \
      php83-pdo_pgsql php83-session php83-gd php83-curl php83-mbstring \
      php83-xml php83-zip php83-iconv php83-intl php83-pcntl php83-posix php83-opcache \
      php83-openssl php83-fileinfo \
      php83-simplexml php83-dom php83-xmlreader php83-xmlwriter \
      php83-bcmath php83-pgsql php83-sodium \
      postgresql16 postgresql16-client \
      sox espeak-ng py3-onnxruntime py3-numpy \
      zip unzip \
      s6-overlay \
 && rm -rf /usr/share/freeswitch/fonts /usr/share/freeswitch/htdocs \
 && rm -f /usr/share/freeswitch/sounds/en/us/callie/misc/8000/misc-*.wav \
 && rm -f /etc/nginx/http.d/default.conf \
 && ln -sf /usr/bin/php83 /usr/bin/php \
 && mkdir -p /var/log/freeswitch /var/run/freeswitch /run/nginx /run/postgresql \
             /var/lib/postgresql/data /var/cache/fusionpbx /var/run/fusionpbx /etc/fusionpbx \
             /etc/freeswitch/languages /etc/freeswitch/tls \
             /usr/share/freeswitch/scripts /usr/share/freeswitch/sounds \
             /var/lib/freeswitch/recordings /var/lib/freeswitch/storage/voicemail \
             /var/lib/freeswitch/db \
 && ( grep -q '^www-data:' /etc/passwd \
      || echo "www-data:x:101:82:www-data:/var/www:/sbin/nologin" >> /etc/passwd ) \
 && addgroup nginx freeswitch 2>/dev/null || true \
 && chown -R freeswitch:freeswitch /var/log/freeswitch /var/run/freeswitch /var/lib/freeswitch /usr/share/freeswitch \
 && chmod -R g+rwX /var/lib/freeswitch /usr/share/freeswitch/scripts \
 && chown -R postgres:postgres /var/lib/postgresql /run/postgresql \
 && rm -rf /var/cache/apk/*

# ---- FusionPBX 源码（5.6.5，tarball 已在构建上下文 src/ 下）----
COPY src/fusionpbx-5.6.5.tar.gz /tmp/fusionpbx.tar.gz
RUN mkdir -p /var/www/fusionpbx \
 && tar xzf /tmp/fusionpbx.tar.gz -C /var/www/fusionpbx --strip-components=1 \
 && rm -f /tmp/fusionpbx.tar.gz \
 && mkdir -p /var/www/fusionpbx/resources/cache /var/www/fusionpbx/resources/tmp \
 && chown -R nginx:nginx /var/www/fusionpbx /var/cache/fusionpbx /var/run/fusionpbx

# ---- 运行时文件（s6 服务定义、nginx 站点、PHP 配置、初始化脚本）----
COPY rootfs/ /

# ---- 语音模型（离线）：识别用 whisper tiny（31MB），合成用 piper 中文音色（60MB）----
# 都是纯数据文件，构建时一次拉齐，运行期不联网。
COPY --from=whisperbuild /w/build/bin/whisper-cli /opt/voice/bin/whisper-cli
RUN mkdir -p /opt/voice/models /opt/voice/sounds /tmp/ai \
 && chmod +x /opt/voice/bin/whisper-cli \
 && wget -q -O /opt/voice/models/ggml-tiny-q5_1.bin \
      https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny-q5_1.bin \
 && wget -q -O /opt/voice/models/piper-zh.onnx \
      https://hf-mirror.com/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx \
 && wget -q -O /opt/voice/models/piper-zh.onnx.json \
      https://hf-mirror.com/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx.json \
 && ls -lh /opt/voice/models/

RUN find /etc/s6-overlay/s6-rc.d -type f -name run -print0 \
      | xargs -0 chmod +x \
 && chmod +x /usr/local/bin/fs-pbx-bootstrap.sh /usr/local/bin/fs-pbx-fix-conf.sh \
             /usr/local/bin/fs-pbx-cleanup.sh /usr/local/bin/fs-pbx-notify.sh \
             /opt/voice/bin/fs-pbx-voice-turn.sh \
             /etc/cont-init.d/*.sh \
 && ln -sf /usr/local/bin/fs-pbx-notify.sh /usr/local/bin/fs-pbx-notify \
 && chmod 600 /etc/crontabs/root \
 && /usr/local/bin/fs-pbx-fix-conf.sh --no-cert \
 && php /usr/local/bin/fs-pbx-zh-menu.php \
 && php /usr/local/bin/fs-pbx-zh-text.php

# 一条健康检查盖住整条链：交换机能应答 + 面板（PHP）能出页面
HEALTHCHECK --interval=20s --timeout=10s --start-period=90s --retries=3 \
  CMD fs_cli -x "status" 2>/dev/null | grep -q UP && \
      wget -q -O /dev/null http://127.0.0.1:8060/ || exit 1

EXPOSE 5060/tcp 5060/udp 5061/tcp 5080/tcp 5080/udp 7443/tcp 8060/tcp 16384-19384/udp

STOPSIGNAL SIGTERM
ENTRYPOINT ["/init"]
