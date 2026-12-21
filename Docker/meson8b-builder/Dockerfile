FROM repo.local.com/ssh-ubuntu:1.0

ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown

LABEL org.opencontainers.image.title="meson8b-builder" \
      org.opencontainers.image.description="玩客云(amlogic-meson8b)固件构建站：Web 勾选 -> ImageBuilder -> emmc.img.gz；包源内置，构建全程离线" \
      org.opencontainers.image.build-id="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}"

ENV DEBIAN_FRONTEND=noninteractive \
    DATA_DIR=/data \
    PORT=8000 \
    BUILD_ID=${BUILD_ID} \
    BUILD_COMMIT=${BUILD_COMMIT} \
    BUILD_TIME=${BUILD_TIME} \
    PYTHONUNBUFFERED=1

# ImageBuilder 自身要用的宿主工具：bash/perl/python3 用于脚本，gzip/xz/tar/cpio 用于打包
# apt 走内网代理缓存（repo.local.com:8080/ubuntu/）；Ubuntu 24.04 是 deb822 .sources，不能只改 .list
RUN sed -i -E 's#^URIs:.*#URIs: http://repo.local.com:8080/ubuntu/#' \
      /etc/apt/sources.list.d/ubuntu.sources 2>/dev/null || true; \
    sed -i -E 's#https?://[^ ]+/ubuntu/?#http://repo.local.com:8080/ubuntu/#g' \
      /etc/apt/sources.list /etc/apt/sources.list.d/*.list 2>/dev/null || true; \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      bash perl python3 gzip xz-utils tar cpio bzip2 unzip util-linux \
      rsync file findutils diffutils patch make wget ca-certificates \
      zlib1g-dev libncurses5-dev gawk && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app/server.py app/authn.py app/webui.py app/recipes.json app/changelog.json app/build_burn.py app/amltool.py app/netstack.py app/brand.py app/systemfix.py /app/

# 内置包源与烧录模板：构建时不再联网取包，换机器也不丢
# 底座 A（legacy）：我们自己的 6.18 内核 + 内置包源
COPY feed /opt/feed
COPY template /opt/template
# 底座 B（kwrt）：照 openwrt.ai 的做法 —— 它的 ImageBuilder（6.12 内核 + 配套 rtw88）与首启探测无线的文件层
COPY kwrt/ib /opt/kwrt
COPY kwrt/files /opt/kwrt-files
COPY app/feedindex.py /app/feedindex.py
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 底座镜像自带 ENTRYPOINT /bin/sh /np.start，会吃掉 CMD，必须清掉
ENTRYPOINT []

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import urllib.request,json,sys; \
d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=4)); \
sys.exit(0 if d['status']=='ok' else 1)"

EXPOSE 8000
ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
