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
# AGENT_VERSION 在 builder 阶段声明过一次，作用域只到那段结束；这里的 RUN 要写进
# /etc/frp-build.txt，得在本阶段重新声明一次，否则镜像自述里 agent= 永远是空。
ARG AGENT_VERSION=dev
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown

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
 && frpc --version > /etc/frp-build.txt \
 && printf 'agent=%s\nbuild_id=%s commit=%s time=%s\n' "${AGENT_VERSION}" "${BUILD_ID}" "${BUILD_COMMIT}" "${BUILD_TIME}" >> /etc/frp-build.txt

ENV TZ=Asia/Shanghai \
    FRP_SERVER_PORT=7000 \
    FRP_LOG_LEVEL=info \
    FRP_HEARTBEAT=60

VOLUME ["/data"]

# 没有 EXPOSE：这个容器不接受任何入站连接
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
