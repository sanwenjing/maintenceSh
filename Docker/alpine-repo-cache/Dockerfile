# alpine-repo-cache —— apk 仓库站（本地静态优先 + 白名单路径按需回源缓存）+ 内嵌管理 API
# 底座 repo.local.com/alpine:v3.23，apk 只走内网源
FROM repo.local.com/alpine:v3.23

ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
ARG BUILD_TAG=dev

RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
    && apk add --no-cache nginx python3 tzdata ca-certificates \
    && rm -rf /var/cache/apk/* /etc/nginx/conf.d/*.conf

COPY nginx.conf /etc/nginx/nginx.conf
COPY mgr/repo_cache_mgr.py /opt/repo-cache/repo_cache_mgr.py

RUN mkdir -p /data/repo /data/cache /data/config /run/nginx \
    && printf '{"build_id":"%s","commit":"%s","time":"%s","tag":"%s"}\n' \
       "$BUILD_ID" "$BUILD_COMMIT" "$BUILD_TIME" "$BUILD_TAG" > /etc/repo-cache-build.json

ENV TZ=Asia/Shanghai \
    REPO_ROOT=/data/repo \
    CACHE_DIR=/data/cache \
    CONFIG_DIR=/data/config \
    PUBLIC_PORT=8080 \
    ADMIN_PORT=9090 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.title="alpine-repo-cache" \
      org.opencontainers.image.version="$BUILD_ID" \
      org.opencontainers.image.revision="$BUILD_COMMIT" \
      org.opencontainers.image.created="$BUILD_TIME"

EXPOSE 8080

# 探活走整条链：nginx(8080) → 管理进程(9090) → nginx 子进程在跑 + 缓存目录可写
HEALTHCHECK --interval=15s --timeout=5s --start-period=8s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1

ENTRYPOINT ["python3", "-u", "/opt/repo-cache/repo_cache_mgr.py"]