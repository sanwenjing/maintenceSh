# 单镜像 all-in-one 例外（image-skill 多进程条款）：
# 为什么不能拆：用户明确要求 all-in-one。Headscale、内嵌 DERP 与管理面板共享同一个
#   unix socket、SQLite 数据目录、网络命名空间和启动生命周期；拆成多容器只会把
#   部署复杂度重新加回来。面板作为 PID 1，负责拉起/看护 headscale 子进程。
# 体积目标：< 100MB。实测约 71MB，主要构成：Headscale 二进制约 52.5MB、
#   面板静态二进制约 9.1MB、Alpine 底座约 8.4MB、ca-certificates/tzdata 与配置约 1MB。
#
# 构建前确保构建上下文根目录有一份 Linux amd64 的 `headscale` 文件：
#   GitHub release: headscale_<version>_linux_amd64 (v0.29.8)
# 该二进制是构建输入，不进 Git（见 .gitignore）。

FROM repo.local.com/alpine:v3.23 AS builder

# apk 只走内网源
RUN sed -i 's#https://dl-cdn.alpinelinux.org#http://repo.local.com:8080#g' /etc/apk/repositories \
    && apk add --no-cache go \
    && rm -rf /var/cache/apk/*

WORKDIR /src
COPY panel/go.mod ./
COPY panel/*.go ./
COPY panel/templates ./templates
RUN CGO_ENABLED=0 GOTOOLCHAIN=local GOOS=linux GOARCH=amd64 \
    go build -trimpath -ldflags="-s -w" -o /out/headnode-admin .


FROM repo.local.com/alpine:v3.23

ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
ARG HEADSCALE_VERSION=0.29.8

LABEL org.opencontainers.image.title="headnode" \
      org.opencontainers.image.version="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}" \
      org.opencontainers.image.description="All-in-one private Tailscale headnode: Headscale + embedded DERP + headnode-admin panel"

RUN sed -i 's#https://dl-cdn.alpinelinux.org#http://repo.local.com:8080#g' /etc/apk/repositories \
    && apk add --no-cache ca-certificates tzdata \
    && rm -rf /var/cache/apk/* /tmp/* \
    && mkdir -p /etc/headnode /var/lib/headscale/admin \
    && chmod 700 /var/lib/headscale /var/lib/headscale/admin

COPY headscale /usr/local/bin/headscale
COPY --from=builder /out/headnode-admin /usr/local/bin/headnode-admin
COPY config.yaml.tmpl /etc/headnode/config.yaml.tmpl

RUN printf '{"build_id":"%s","build_commit":"%s","build_time":"%s","headscale_version":"%s","panel":"headnode-admin"}\n' \
       "$BUILD_ID" "$BUILD_COMMIT" "$BUILD_TIME" "$HEADSCALE_VERSION" > /etc/headnode-build.json \
    && chmod 0644 /etc/headnode-build.json

ENV TZ=Asia/Shanghai \
    HEADNODE_DATA_DIR=/var/lib/headscale \
    HEADNODE_TEMPLATE=/etc/headnode/config.yaml.tmpl \
    HEADNODE_LISTEN_ADDR=0.0.0.0:8081 \
    HEADNODE_HEADSCALE_LISTEN_ADDR=0.0.0.0:8080 \
    HEADNODE_METRICS_LISTEN_ADDR=127.0.0.1:9090 \
    HEADNODE_GRPC_LISTEN_ADDR=127.0.0.1:50443 \
    HEADNODE_STUN_LISTEN_ADDR=0.0.0.0:3478 \
    HEADNODE_SERVER_URL=https://vpn.example.com \
    HEADNODE_BASE_DOMAIN=headnode.internal \
    HEADNODE_TRUSTED_PROXIES=172.30.88.0/24,127.0.0.1/32,::1/128 \
    HEADNODE_DERP_REGION_ID=999 \
    HEADNODE_DERP_REGION_CODE=headnode \
    HEADNODE_DERP_REGION_NAME=Headnode

EXPOSE 8080 8081 3478/udp

# 面板 /healthz 会同时检查 Headscale /health 与数据目录剩余空间
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8081/healthz || exit 1

ENTRYPOINT ["/usr/local/bin/headnode-admin"]