#!/bin/bash
# 出镜像：把「标签 / git commit / 构建时间」烧进镜像，页面和 /healthz 都读这三个值。
# 用法：TAG=0.6.1 ./build.sh        （TAG 省略时用下面的默认值）
#      PUSH=1 TAG=0.6.1 ./build.sh  （同时推到内网 registry）
set -e
cd "$(dirname "$0")"

TAG="${TAG:-0.9.7}"
COMMIT="$(git rev-parse --short HEAD 2>/dev/null || echo nogit)"
NOW="$(date -Iseconds)"
IMAGE="repo.local.com/meson8b-builder:$TAG"

echo "==> 前置检查（feed 里 kmod 是否已剥 BTF）"
bash tools/check-feed-btf.sh

echo "==> 打 $IMAGE"
echo "    commit=$COMMIT  time=$NOW"
docker build -t "$IMAGE" \
  --build-arg BUILD_ID="$TAG" \
  --build-arg BUILD_COMMIT="$COMMIT" \
  --build-arg BUILD_TIME="$NOW" \
  .

if [ "${PUSH:-0}" = "1" ]; then
  echo "==> 推到 repo.local.com"
  docker push "$IMAGE"
fi

echo "==> 完成：$IMAGE"
echo "    改 run.sh 里的 IMAGE（或 IMAGE=$IMAGE ./run.sh）重启容器即可生效"
