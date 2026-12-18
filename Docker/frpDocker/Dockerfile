# frpc —— 只负责把本机端口挂出去，配置由 Host 后台下发
#
# 结构：底座 alpine:v3.23 + frpc 二进制 + frpc-agent（Go 静态编译，零第三方依赖）
# 体积：8.4MB + 17MB + ~2MB(压缩后的 agent) + tzdata，目标 35MB 以内。
# 一个入站端口都不开：frpc 只出站，管理面（7400）绑回环。
FROM repo.local.com/alpine:v3.23 AS builder

RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache go \
 && rm -rf /var/cache/apk/* /tmp/*

WORKDIR /src
COPY agent/ /src/

ARG AGENT_VERSION=dev
# 只用标准库：构建机不通 proxy.golang.org，没有任何 go.sum 依赖。
# 单元测试失败就不出镜像 —— 比构建完再发现问题便宜。
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go vet ./... \
 && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go test ./... \
 && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath \
      -ldflags "-s -w -X main.agentVersion=${AGENT_VERSION}" \
      -o /out/frpc-agent .


FROM repo.local.com/alpine:v3.23

ARG FRP_VERSION=0.69.1
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
# IMAGE_REF 是这张镜像的规范名（含发布 tag），构建期写进 build.json。
# 容器里拿不到自己的 tag，只能在这里给；给空就上报空字符串。
ARG IMAGE_REF=
ARG IMAGE_VERSION=
# 镜像变体的架构标记，写进 build.json 的 arch 字段（armv7 版是 armv7）
ARG ARCH=amd64
# builder 阶段的 ARG 不会自动带到这个阶段，必须重新声明（否则 build.json 里 agent 是空的）
ARG AGENT_VERSION=dev

LABEL org.opencontainers.image.title="frpc" \
      org.opencontainers.image.description="frp 客户端 + 上报 agent，只出站；隧道由中心下发到 /data/frpc.toml" \
      org.opencontainers.image.version="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}" \
      frp.version="${FRP_VERSION}"

RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache tzdata \
 && rm -rf /var/cache/apk/* /tmp/*

# --chmod 直接写在 COPY 上：先 COPY 再 chmod 会让 17MB 的二进制多复制一层
COPY --chmod=0755 frpc /usr/local/bin/frpc
COPY --from=builder --chmod=0755 /out/frpc-agent /usr/local/bin/frpc-agent
COPY frpc.toml /etc/frp/frpc.toml
COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --chmod=0755 healthcheck.sh /usr/local/bin/healthcheck.sh

RUN mkdir -p /data/logs /data/dots \
 && FRPC_VER="$(frpc -v)" \
 && IMG_VER="${IMAGE_VERSION:-${IMAGE_REF##*:}}" \
 && printf '{\n  "agent": "%s",\n  "frpc": "%s",\n  "image": "%s",\n  "image_version": "%s",\n  "build_commit": "%s",\n  "built_at": "%s",\n  "arch": "%s"\n}\n' \
      "$AGENT_VERSION" "$FRPC_VER" "$IMAGE_REF" "$IMG_VER" "$BUILD_COMMIT" "$BUILD_TIME" "$ARCH" > /etc/frp/build.json \
 && cat /etc/frp/build.json

ENV TZ=Asia/Shanghai \
    FRP_SERVER_PORT=7000 \
    FRP_LOG_LEVEL=info \
    FRP_HEARTBEAT=60

VOLUME ["/data"]

# 没有 EXPOSE：这个容器不接受任何入站连接
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
