# fs-pbx —— 单机一体语音交换 + 管理面板镜像
#
# 【体积例外说明】按 image-skill「小而精」例外条款：
#   为什么不能拆：这是一台要交付到公网单机上的语音服务器。FreeSWITCH 与它的
#     Web 面板必须同容器，才能共享 /etc/freeswitch 配置目录（面板直接生成 FS 的
#     XML 配置）、录音目录和 unix socket。拆成多镜像会引入跨容器配置同步，
#     对一个不读代码的使用者来说是不可维护的。
#
# 本版（0.50）瘦身原则：
#   - 只做「用户看不见也不用」的减法，功能一个不减。
#   - 所有删除动作与产生文件的 apk add 放在同一个 RUN 里：
#     镜像按层叠加，事后另起一层 rm 不但不减小，反而多一层垃圾。
#   - 英文音库整套移除（提示音已全部改为中文整句录音），
#     先删 sounds/en 再建回空的 en/us/callie 目录，避免 sound_prefix 找不到目录刷警告。
#   - music 18MB 背景音乐一并移除：本机不使用等待音乐/会议背景音。
#   - FusionPBX 源码改为独立阶段解包，34.9MB 的原始 tar 不进最终镜像。
#
# 0.52 追加「日志治理」（不增体积）：公网被 SIP 扫描器刷到 928MB/1.5 天，
#   - loglevel 由 notice 钉到 warning（去掉占 74% 的 NOTICE 呼叫流水）；
#   - 新增 fs-pbx-logrotate.sh，crond 每小时按体积轮转（64MB/份，留 4 份），
#     绕开「cleanup 一天只跑一次、跨不过突发流量」的漏洞。

# ============ 阶段一：只负责解包 FusionPBX 源码 ============
FROM repo.local.com/alpine:v3.23 AS fusionpbx-src

COPY src/fusionpbx-5.6.5.tar.gz /tmp/fusionpbx.tar.gz
RUN mkdir -p /out \
 && tar xzf /tmp/fusionpbx.tar.gz -C /out --strip-components=1 \
 && rm -f /tmp/fusionpbx.tar.gz \
 && mkdir -p /out/resources/cache /out/resources/tmp

# ============ 阶段一之二：G.729 真编解码（bcg729）============
# Alpine 自带的 mod_g729 是纯透传：so 只有 14KB，里面写着
#   "This codec is only usable in passthrough mode!"
# 两端都用 G729 时能直穿，但只要服务器要参与媒体（放音、会议、语音信箱、
# 语音机器人），就转不了码 —— 现象是 SIP 显示接通、实际没声音。
# 这里编 bcg729 + mod_bcg729，让 G729 具备真编解码能力，才敢把它放进列表。
FROM repo.local.com/alpine:v3.23 AS codec-build

RUN sed -i 's#https://dl-cdn.alpinelinux.org#http://repo.local.com:8080#g' /etc/apk/repositories \
 && apk add --no-cache build-base cmake wget freeswitch-dev apr-dev openssl-dev zlib-dev \
 && rm -rf /var/cache/apk/*

# bcg729：LGPL 的 G.729 实现（官方源码站，构建机可达）
RUN cd /tmp \
 && wget -qO bcg729.tar.gz https://gitlab.linphone.org/BC/public/bcg729/-/archive/1.1.1/bcg729-1.1.1.tar.gz \
 && tar xzf bcg729.tar.gz && cd bcg729-1.1.1 \
 && cmake -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release -DENABLE_STATIC=OFF -DCMAKE_POLICY_VERSION_MINIMUM=3.5 . >/dev/null \
 && make -j"$(nproc)" >/dev/null && make install >/dev/null \
 && mkdir -p /out/lib && cp -a /usr/lib/libbcg729.so* /out/lib/ && ls -l /out/lib

# mod_bcg729：上游 release 与 master 都只有透传的 mod_g729，没有 bcg729 封装。
# 这里按 mod_g729.c 的骨架自写一个薄封装（codec/mod_bcg729.c），编解码交给 bcg729。
COPY codec/mod_bcg729.c /tmp/mod_bcg729.c
RUN cd /tmp \
 && mkdir -p /out \
 && gcc -shared -fPIC -O2 -Wall -o /out/mod_bcg729.so mod_bcg729.c -I/usr/include/freeswitch -lbcg729 \
 && ls -l /out/mod_bcg729.so

# ============ 阶段二：运行镜像 ============
FROM repo.local.com/alpine:v3.23

# ---- 构建版本（image-skill 版本管理要求）----
# 三个值都由构建命令通过 --build-arg 注入，缺省值只用于本地随手试：
#   API_VERSION   契约版本，API 消费方据此判断要不要改代码
#   BUILD_ID      镜像版本（如 0.63），核对线上跑的是哪一版用这个
#   BUILD_COMMIT  对应提交，出事后能追到源码
ARG API_VERSION=1.1.0
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
ARG BUILD_TAG=dev

LABEL description="FreeSWITCH + FusionPBX all-in-one voice server" \
      org.opencontainers.image.version="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}" \
      org.opencontainers.image.ref.name="${BUILD_TAG}"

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

# 管理面板（FusionPBX Web）监听端口。nginx 的 listen 在启动时按这个值改写，
# 所以换端口只需要 -e FPBX_WEB_PORT=8070，不用重建镜像。
# 注意：改了这里，话单回传地址（xml_cdr）会跟着改，健康检查也会跟着探新端口。
ENV FPBX_WEB_PORT=8060

# 默认分机：首启自动建，一部署就能互拨。
#   FPBX_DEFAULT_EXTENSIONS=1001,1002  -> 要建的分机号，留空则一个都不建
#   FPBX_DEFAULT_EXT_PASS=xxx          -> 统一密码；留空则每个分机随机生成并打在启动日志
ENV FPBX_DEFAULT_EXTENSIONS=1001,1002 \
    FPBX_DEFAULT_EXT_PASS=

# RTP 媒体端口段：3000 个口（约 1500 路并发）。公网部署时安全组只放这一段。
ENV FPBX_RTP_START=16384 \
    FPBX_RTP_END=19384

# ---- 公网部署（这套镜像就按公网单机交付，内网也能跑）----
# FPBX_PUBLIC_IP：公网地址通告。写进 vars.xml 的 external_rtp_ip / external_sip_ip。
#   auto（默认）= 本机网卡是公网 IP 就直接用；是内网 IP 则沿用 local_ip_v4
#   1.2.3.4     = 显式指定（NAT / 端口映射场景必须给，否则「能打通、没声音」）
#   local       = 强制用 local_ip_v4
# FPBX_SIP_ACL：入站来源限制（FreeSWITCH 里白名单命中 = 免认证，所以默认不开白名单）
#   auth（默认） = 关闭来源白名单，所有来源一律走 SIP 认证（用户名+密码）
#   domains      = 信任 FPBX_DOMAIN 解析出的 IP（免认证），其余要求认证
#   1.2.3.0/24   = 信任这些网段（免认证），其余要求认证
ENV FPBX_PUBLIC_IP=auto \
    FPBX_SIP_ACL=auth

# 磁盘增长策略：保留天数。改这里不用重建镜像，docker run -e 覆盖即可。
# 录音目录和 v_xml_cdr 的大小完全由这几个数字决定。
ENV FPBX_KEEP_RECORDINGS_DAYS=30 \
    FPBX_KEEP_CDR_DAYS=30 \
    FPBX_KEEP_VOICEMAIL_DAYS=30 \
    FPBX_KEEP_MISC_DAYS=30

# 日志体积控制（0.52 起）。公网环境会被 SIP 扫描器持续刷，日志级别已钉到
# warning；这里再给一个硬上限：单个文件超过 MAX_MB 就切走，最多留 KEEP 份。
# 最坏情况总占用 = MAX_MB * (KEEP + 1)，默认 64 x 5 = 320MB。
ENV FPBX_LOG_MAX_MB=64 \
    FPBX_LOG_KEEP=4

# ---- 运行依赖 ----
# freeswitch-sample-config：FusionPBX 首启前要先能起 FS；面板接管后这份样例会被覆盖。
# 瘦身移除：fonts(10.4M) 只服务会议/verto 字幕，htdocs(3.9M) 是 verto 网页客户端，都不用；
#           英文音库 en(23M) 与 music(18M) 本机不用（提示音全中文）。
# apk 只走内网源（image-skill 铁律）：官方 dl-cdn 是本机 30KB/s，
# 装 freeswitch 全家桶能跑半小时；内网源几秒级。
RUN sed -i 's#https://dl-cdn.alpinelinux.org#http://repo.local.com:8080#g' /etc/apk/repositories \
 && cat /etc/apk/repositories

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
      sox \
      zip unzip \
      s6-overlay \
      tzdata \
 && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
 && echo Asia/Shanghai > /etc/timezone \
 && apk del tzdata \
 && rm -rf /usr/share/freeswitch/fonts /usr/share/freeswitch/htdocs \
 && rm -rf /usr/share/freeswitch/sounds/en /usr/share/freeswitch/sounds/music \
 && mkdir -p /usr/share/freeswitch/sounds/en/us/callie \
 && rm -rf /etc/freeswitch/lang/de /etc/freeswitch/lang/es /etc/freeswitch/lang/fr \
           /etc/freeswitch/lang/he /etc/freeswitch/lang/pt /etc/freeswitch/lang/ru \
           /etc/freeswitch/lang/sv \
 && rm -f /etc/nginx/http.d/default.conf \
 && ln -sf /usr/bin/php83 /usr/bin/php \
 && mkdir -p /var/log/freeswitch /var/run/freeswitch /run/nginx /run/postgresql \
             /var/lib/postgresql/data /var/cache/fusionpbx /var/run/fusionpbx /etc/fusionpbx \
             /etc/freeswitch/languages /etc/freeswitch/tls \
             /usr/share/freeswitch/scripts /usr/share/freeswitch/sounds \
             /var/lib/freeswitch/recordings /var/lib/freeswitch/storage/voicemail \
             /var/lib/freeswitch/db /var/www/pbxapi/data \
 && ( grep -q '^www-data:' /etc/passwd \
      || echo "www-data:x:101:82:www-data:/var/www:/sbin/nologin" >> /etc/passwd ) \
 && addgroup nginx freeswitch 2>/dev/null || true \
 && chown -R freeswitch:freeswitch /var/log/freeswitch /var/run/freeswitch /var/lib/freeswitch /usr/share/freeswitch \
 && chmod -R g+rwX /var/lib/freeswitch /usr/share/freeswitch/scripts \
 && chown -R postgres:postgres /var/lib/postgresql /run/postgresql \
 && chown nginx:nginx /var/cache/fusionpbx /var/run/fusionpbx \
 && rm -rf /var/cache/apk/*

# ---- FusionPBX 源码：直接拿阶段一的解包结果，原始 tar 不进本镜像 ----
COPY --from=fusionpbx-src --chown=nginx:nginx /out /var/www/fusionpbx

# ---- 封禁能力：iptables + 文件能力 ----
# 单独一层，不动上面那条大的 apk 行，否则每次改这里都要重下 FreeSWITCH 全家桶。
# xtables 上的 cap_net_admin 让以 nginx 用户运行的 API 也能增删规则；
# /run/xtables.lock 必须可写，否则非 root 调用会失败。
RUN apk add --no-cache iptables libcap \
 && touch /run/xtables.lock && chmod 666 /run/xtables.lock \
 && setcap cap_net_admin+ep /usr/sbin/xtables-nft-multi \
 && rm -rf /var/cache/apk/*

# ---- 运行时文件（s6 服务定义、nginx 站点、PHP 配置、初始化脚本）----
COPY rootfs/ /

# ---- G.729 真编解码产物（阶段一之二）----
# libbcg729 只有 ~200KB；mod_bcg729.so 替掉原来的透传 mod_g729。
COPY --from=codec-build /out/lib/ /usr/lib/
COPY --from=codec-build /out/mod_bcg729.so /usr/lib/freeswitch/mod/mod_bcg729.so

# ---- 版本自述文件 ----
# API 从 /etc/pbx-build.json 读版本，而不是把常量写死在 core.php：
# 这样镜像里的代码永远等于仓库里的代码，排查时不会出现「这行是谁改的」对不上。
# 四个版本各归各的，全平铺、都以 _version 结尾：
#   api_version        接口契约版本，变了调用方要跟着改
#   image_version      这块代码打出来的镜像号，用来核对线上跑的是哪版
#   freeswitch_version 底下交换机的版本
#   fusionpbx_version  面板的版本
# API 和页面都读这一个文件，不各自算，避免「页面说 0.67、接口说 0.66」。
ARG FUSIONPBX_VERSION=5.6.5
RUN FS_VER=$(/usr/bin/freeswitch -version 2>&1 | head -1 | sed -n 's/.*version: \([0-9][0-9.]*\).*/\1/p') \
 && printf '{"api_version":"%s","image_version":"%s","image_commit":"%s","image_built_at":"%s","freeswitch_version":"%s","fusionpbx_version":"%s"}\n' \
      "$API_VERSION" "$BUILD_ID" "$BUILD_COMMIT" "$BUILD_TIME" "${FS_VER:-unknown}" "$FUSIONPBX_VERSION" \
      > /etc/pbx-build.json \
 && chmod 644 /etc/pbx-build.json \
 && echo "--- 版本自述 ---" && cat /etc/pbx-build.json

# ---- 语音模型：不在本镜像内（ASR/TTS 见独立镜像 fs-voice）----

RUN find /etc/s6-overlay/s6-rc.d -type f -name run -print0 \
      | xargs -0 chmod +x \
 && chmod +x /usr/local/bin/fs-pbx-bootstrap.sh /usr/local/bin/fs-pbx-fix-conf.sh \
             /usr/local/bin/fs-pbx-cleanup.sh /usr/local/bin/fs-pbx-notify.sh \
             /usr/local/bin/fs-pbx-net-conf.sh /usr/local/bin/fs-pbx-api-init.sh \
             /usr/local/bin/fs-pbx-darling.sh /usr/local/bin/fs-pbx-logrotate.sh \
             /usr/local/bin/fs-pbx-api-menu.php \
             /var/www/pbxapi/bin/pbxapi \
             /etc/cont-init.d/*.sh \
 && touch /etc/nginx/api-allow.conf \
 && ln -sf /var/www/pbxapi/bin/pbxapi /usr/local/bin/pbxapi \
 && ln -sf /usr/local/bin/fs-pbx-notify.sh /usr/local/bin/fs-pbx-notify \
 && chmod 600 /etc/crontabs/root \
 && /usr/local/bin/fs-pbx-fix-conf.sh --no-cert \
 && php /usr/local/bin/fs-pbx-zh-menu.php \
 && php /usr/local/bin/fs-pbx-zh-text.php

# 一条健康检查盖住整条链：交换机能应答 + 面板（PHP）能出页面
# 面板端口跟随 FPBX_WEB_PORT，换端口后健康检查不会误判
HEALTHCHECK --interval=20s --timeout=10s --start-period=90s --retries=3 \
  CMD fs_cli -x "status" 2>/dev/null | grep -q UP && \
      wget -q -O /dev/null "http://127.0.0.1:${FPBX_WEB_PORT:-8060}/" || exit 1

# EXPOSE 只是文档：实际监听端口由 FPBX_WEB_PORT 决定（换端口记得同步放行/映射）
EXPOSE 5060/tcp 5060/udp 5061/tcp 5080/tcp 5080/udp 7443/tcp 8060/tcp 16384-19384/udp

STOPSIGNAL SIGTERM
ENTRYPOINT ["/init"]
