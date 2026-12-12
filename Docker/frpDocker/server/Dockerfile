# frps —— 转发 + 上报 agent，不带业务逻辑
#
# 结构：alpine:v3.23 + frps 二进制 + frps-agent（Go 静态，零第三方依赖）
# 体积：8.4MB + 20.8MB + ~2MB + tzdata，目标 35MB 以内。
# 一个入站端口：只有 bindPort；端口池靠 allowPorts 放行，dashboard 绑回环。
FROM repo.local.com/alpine:v3.23 AS builder

RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache go \
 && rm -rf /var/cache/apk/* /tmp/*

WORKDIR /src
COPY agent/ /src/

ARG AGENT_VERSION=dev
# 只用标准库：构建机不通 proxy.golang.org。测试不过就不出镜像。
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go vet ./... \
 && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go test ./... \
 && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath \
      -ldflags "-s -w -X main.agentVersion=${AGENT_VERSION}" \
      -o /out/frps-agent .


FROM repo.local.com/alpine:v3.23

ARG FRP_VERSION=0.69.1
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
# 镜像规范名（含发布 tag）在构建期写进 build.json：容器内看不到自己的 tag
ARG IMAGE_REF=
ARG IMAGE_VERSION=
# builder 阶段的 ARG 不会带到这个阶段，必须重新声明
ARG AGENT_VERSION=dev

LABEL org.opencontainers.image.title="frps" \
      org.opencontainers.image.description="frp 服务端 + 上报 agent；端口池由 allowPorts 放行，dashboard 只绑回环" \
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
COPY --from=builder --chmod=0755 /out/frps-agent /usr/local/bin/frps-agent
COPY frps.toml /etc/frp/frps.toml
COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --chmod=0755 healthcheck.sh /usr/local/bin/healthcheck.sh

RUN mkdir -p /data/logs \
 && FRPS_VER="$(frps -v)" \
 && IMG_VER="${IMAGE_VERSION:-${IMAGE_REF##*:}}" \
 && printf '{\n  "agent": "%s",\n  "frps": "%s",\n  "image": "%s",\n  "image_version": "%s",\n  "build_commit": "%s",\n  "built_at": "%s"\n}\n' \
      "$AGENT_VERSION" "$FRPS_VER" "$IMAGE_REF" "$IMG_VER" "$BUILD_COMMIT" "$BUILD_TIME" > /etc/frp/build.json \
 && cat /etc/frp/build.json

ENV TZ=Asia/Shanghai \
    FRP_BIND_PORT=7000 \
    FRP_DASHBOARD_PORT=7500 \
    FRP_LOG_LEVEL=info \
    FRP_TLS_FORCE=false \
    FRPS_HEARTBEAT=60

# 只开转发端口。7500（dashboard）刻意不 EXPOSE：它只绑回环，出不了容器。
EXPOSE 7000

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=4s --start-period=5s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
