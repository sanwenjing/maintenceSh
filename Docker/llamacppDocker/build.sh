#!/bin/bash
# 构建 llamacpp 镜像。用法：
#   ./build.sh                 # 用默认 SRC_DIR 和 BUILD_ID=0.1
#   BUILD_ID=0.2 ./build.sh    # 出新版本
#   JOBS=12 ./build.sh         # 调整编译并发（默认 8，别把推理服务挤死）
set -euo pipefail
cd "$(dirname "$0")"

# shellcheck disable=SC1091
source ./versions.env

IMAGE="${IMAGE:-repo.local.com/llamacpp}"
BUILD_ID="${BUILD_ID:-0.1}"
SRC_DIR="${SRC_DIR:-/root/build/llama.cpp-src}"
JOBS="${JOBS:-8}"
# 桥接网络在这台机器上吞吐异常（同源 apt 只有几十 KB/s，宿主机 1.5MB/s），
# 走 host 网络才能把 apt 拉包跑满。构建期不需要隔离，所以固定 host。
NETWORK="${NETWORK:-host}"

[ -f "$SRC_DIR/CMakeLists.txt" ] || { echo "!! 源码目录不存在或不完整: $SRC_DIR"; exit 1; }

# 记录真实提交：有 .git 就取 HEAD，否则用 versions.env 里钉的 commit
COMMIT="$LLAMA_COMMIT"
DIRTY=""
if [ -d "$SRC_DIR/.git" ]; then
    COMMIT="$(git -C "$SRC_DIR" rev-parse --short HEAD)"
    if [ -n "$(git -C "$SRC_DIR" status --porcelain)" ]; then
        DIRTY="-dirty"
        echo "!! 工作区是脏的，commit 标记为 ${COMMIT}${DIRTY}"
    fi
fi
BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

echo "== 打包构建上下文 =="
# --sort/--mtime/--owner 固定住，保证同样的源码每次 tar 出来字节一致：
# 一是让 docker 层缓存真的能命中，二是这包本身可复现（diff 能比）。
tar czf llama.cpp-src.tar.gz \
    --sort=name --mtime='UTC 2026-01-01' --owner=0 --group=0 --numeric-owner \
    -C "$(dirname "$SRC_DIR")" "$(basename "$SRC_DIR")"
echo "   包大小: $(du -h llama.cpp-src.tar.gz | cut -f1)"

echo "== 构建 $IMAGE:$BUILD_ID (commit ${COMMIT}${DIRTY}, cuda ${CUDA_VER}, sm_${CUDA_ARCH}, -j ${JOBS}) =="
docker build \
    --network "$NETWORK" \
    --build-arg BUILD_ID="$BUILD_ID" \
    --build-arg BUILD_COMMIT="${COMMIT}${DIRTY}" \
    --build-arg BUILD_TIME="$BUILD_TIME" \
    --build-arg CUDA_VER="$CUDA_VER" \
    --build-arg CUDA_ARCH="$CUDA_ARCH" \
    --build-arg CMAKE_JOBS="$JOBS" \
    -t "$IMAGE:$BUILD_ID" \
    -t "$IMAGE:$BUILD_ID-${COMMIT}${DIRTY}" \
    .

echo "== 体检 =="
docker images --format '{{.Repository}}:{{.Tag}}  {{.Size}}' | grep -F "$IMAGE" || true
echo "-- 体积最大的几层 --"
docker history --no-trunc --format '{{.Size}}  {{.CreatedBy}}' "$IMAGE:$BUILD_ID" | head -5 | cut -c1-160
