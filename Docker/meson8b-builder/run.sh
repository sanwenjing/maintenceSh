#!/bin/bash
# 31.33 上这个 docker 是 29.x，陪的却是 docker-compose v1，
# v1 读新镜像的 ContainerConfig 会 KeyError，所以重建容器走 docker run。
set -e

NAME=meson8b-builder
# 版本号只在 build.sh / 这里两处出现，且都以 IMAGE 的 tag 为准
IMAGE="${IMAGE:-repo.local.com/meson8b-builder:0.13.28}"
STACK="${STACK:-kwrt}"
KWRT_REPO_BASE="${KWRT_REPO_BASE:-http://repo.local.com:8080/kwrt}"
KWRT_KERNEL="${KWRT_KERNEL:-6.12.121}"
DATA=/srv/meson8b-builder

docker rm -f "$NAME" >/dev/null 2>&1 || true

docker run -d --name "$NAME" \
  --restart unless-stopped \
  --log-opt max-size=1m --log-opt max-file=1 \
  -p 8099:8000 \
  -v "$DATA":/data \
  -e DATA_DIR=/data -e PORT=8000 -e STACK="$STACK" \
  -e KWRT_REPO_BASE="$KWRT_REPO_BASE" -e KWRT_KERNEL="$KWRT_KERNEL" \
  --memory 6g --cpus 8 \
  "$IMAGE"

sleep 5
docker ps --filter "name=$NAME" --format "{{.Status}}"
curl -s localhost:8099/healthz; echo
