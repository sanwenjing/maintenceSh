# registry-admin — 官方 registry:3 底座 + Go 管理进程（单容器一体：PID 1 = /bin/registry-admin，由它拉起 /bin/registry serve 子进程）
# 一体原因：删除 tag 后的 GC 需要「切只读 → 跑 garbage-collect → 切回可写」直接控制 registry 进程与配置文件；
# 拆成两个容器就无法在同一存储上安全停写做 GC。体积目标 ≤ 90MB（底座 55MB + Go 二进制约 10MB + 前端内嵌）。
ARG REGISTRY_BASE=repo.local.com/registry:3
ARG GO_IMAGE=docker.m.daocloud.io/library/golang:1.25-alpine

FROM ${GO_IMAGE} AS build
WORKDIR /src
COPY src/ ./
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
RUN CGO_ENABLED=0 GOFLAGS=-trimpath go build -trimpath -ldflags="-s -w -X main.buildVersion=${BUILD_ID} -X main.buildCommit=${BUILD_COMMIT} -X main.buildTime=${BUILD_TIME}" -o /out/registry-admin .
RUN printf '{"version":"%s","commit":"%s","time":"%s"}\n' "${BUILD_ID}" "${BUILD_COMMIT}" "${BUILD_TIME}" > /out/registry-admin-build.json

FROM ${REGISTRY_BASE}
LABEL org.opencontainers.image.title="registry-admin" \
      org.opencontainers.image.description="Docker Registry (official distribution) + admin API / GC / project docs / deploy command generator"
COPY --from=build /out/registry-admin /bin/registry-admin
COPY --from=build /out/registry-admin-build.json /etc/registry-admin-build.json
ENV LISTEN_ADDR=:8080 \
    PUBLIC_BASE_URL=http://127.0.0.1:8080 \
    ADMIN_DATA_DIR=/var/lib/registry-admin
EXPOSE 5000 8080
VOLUME ["/var/lib/registry", "/var/lib/registry-admin"]
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:8080/api/v1/healthz || exit 1
ENTRYPOINT ["/bin/registry-admin"]