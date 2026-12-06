# ============================================================================
# mosquitto 2.0.22 + Web 管理面板（nginx + php83 + dynamic-security）
#
# 为什么单个容器里跑三个进程（mosquitto / php-fpm / nginx）：
#   面板要在同一条 $CONTROL 通道上管 broker，而 dynsec 的状态文件
#   dynamic-security.json 必须与 broker 挂在同一个数据目录里。
#   拆成两个容器就得共享卷、再配一套网络凭据，部署与排障成本翻倍，
#   而这三者加起来不到 90MB。PID 1 是 nginx，entrypoint 负责转发信号。
#
# 体积目标：<= 90MB（主要是 php83 运行时，约 40MB）
# ============================================================================
FROM repo.local.com/alpine:v3.23

ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown

LABEL org.opencontainers.image.title="mosquitto-panel" \
      org.opencontainers.image.description="mosquitto broker with web admin panel (dynamic-security)" \
      org.opencontainers.image.version="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}"

ENV TZ=Asia/Shanghai \
    PANEL_USER=admin

# 内网源：必须在任何 apk 之前换掉，否则会静默走公网 dl-cdn
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache \
        mosquitto mosquitto-clients \
        nginx \
        php83 php83-fpm php83-session php83-sqlite3 php83-pdo_sqlite \
        php83-openssl php83-mbstring php83-ctype \
        tzdata \
 && rm -rf /var/cache/apk/* /tmp/*

COPY mosquitto.conf        /etc/mosquitto/mosquitto.conf
COPY php-fpm-www.conf      /etc/php83/php-fpm.d/www.conf
COPY php-panel.ini         /etc/php83/conf.d/99-panel.ini
COPY nginx-panel.conf      /etc/nginx/http.d/default.conf
COPY panel/                /var/www/panel/
COPY entrypoint.sh         /usr/local/bin/entrypoint.sh
COPY healthcheck.sh        /usr/local/bin/healthcheck.sh

RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.sh \
 && addgroup nginx mosquitto \
 && mkdir -p /mosquitto/data /mosquitto/log /run/nginx /var/log/nginx /var/lib/mosquitto-panel \
 && chown -R mosquitto:mosquitto /mosquitto \
 && chown -R nginx:nginx /var/www/panel /var/log/nginx /var/lib/mosquitto-panel \
 && chmod -R a+rX /var/www/panel \
 && printf '{"build":"%s","commit":"%s","built_at":"%s","runtime":"alpine3.23 / mosquitto 2.0.22 / php83"}\n' \
      "$BUILD_ID" "$BUILD_COMMIT" "$BUILD_TIME" > /etc/mosquitto-panel-build.json

EXPOSE 1883 9001 8080

HEALTHCHECK --interval=30s --timeout=8s --start-period=20s --retries=3 \
  CMD ["/usr/local/bin/healthcheck.sh"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
