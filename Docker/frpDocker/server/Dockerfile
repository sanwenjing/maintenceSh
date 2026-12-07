# frps —— 只有转发和观测，不带业务逻辑
#
# 体积策略：底座 8.4MB + frps 静态二进制 ~15MB + tzdata ~3.3MB，目标 25MB 以内。
# 不装 curl / vim / tcpdump，busybox 的 wget 就够做健康检查。
FROM repo.local.com/alpine:v3.23

ARG FRP_VERSION=0.69.1
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown

LABEL org.opencontainers.image.title="frps" \
      org.opencontainers.image.description="frp 服务端，配置由环境变量/挂载文件提供，不做业务逻辑" \
      org.opencontainers.image.version="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}" \
      frp.version="${FRP_VERSION}"

# 内网源是唯一的 apk 源，且内网没有 TLS
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache tzdata \
 && rm -rf /var/cache/apk/* /tmp/*

# --chmod 直接写在 COPY 上：先 COPY 再 RUN chmod 会让 20MB 的二进制
# 在下一层被整份复制一遍（实测白胖 20.8MB）
COPY --chmod=0755 frps /usr/local/bin/frps
COPY frps.toml /etc/frp/frps.toml
COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --chmod=0755 healthcheck.sh /usr/local/bin/healthcheck.sh

RUN mkdir -p /data/logs \
 && frps --version > /etc/frp-build.txt \
 && printf 'build_id=%s commit=%s time=%s\n' "${BUILD_ID}" "${BUILD_COMMIT}" "${BUILD_TIME}" >> /etc/frp-build.txt

ENV TZ=Asia/Shanghai \
    FRP_BIND_PORT=7000 \
    FRP_DASHBOARD_PORT=7500 \
    FRP_LOG_LEVEL=info \
    FRP_TLS_FORCE=false

# 只开转发端口。7500（dashboard）刻意不 EXPOSE：它只绑回环，出不了容器。
EXPOSE 7000

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=4s --start-period=5s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
