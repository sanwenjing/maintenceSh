#!/usr/bin/env bash
# 构建 31.33 上的语音服务镜像。全程在构建机上跑，不需要网络拉基础镜像（走内网 registry）。
#
#   ./build.sh                      # 打 0.1
#   BUILD_ID=0.2 ./build.sh         # 打 0.2
#   IMAGE=repo.local.com/sensevoice ./build.sh
#
# 唯一的外部网络依赖：apt（腾讯云镜像）+ pypi（腾讯云镜像）。
set -euo pipefail
cd "$(dirname "$0")"

BUILD_ID="${BUILD_ID:-0.1}"
IMAGE="${IMAGE:-repo.local.com/sensevoice}"
BASE_IMAGE="${BASE_IMAGE:-repo.local.com/ssh-ubuntu:1.0}"

# 静态 ffmpeg 从 fs-voice 镜像里抠，不把 3MB 二进制提交进 git。
FFMPEG_FROM_IMG="${FFMPEG_FROM_IMG:-repo.local.com/fs-voice:2.12}"
FFMPEG_MD5_EXPECTED="3e3fddad98ad83f2eb0675ac6daf21cc"

# 1) 确保有 app 源码
if [ ! -f asr_app.py ]; then
    cp /opt/sensevoice/asr_app.py .
    echo "已从 /opt/sensevoice 拷入 asr_app.py"
fi

# 2) 确保有静态 ffmpeg，并校验（换了来源就必须显式改预期值）
if [ ! -f ffmpeg-static ]; then
    echo "从 ${FFMPEG_FROM_IMG} 取静态 ffmpeg ..."
    cid=$(docker create "$FFMPEG_FROM_IMG")
    docker cp "$cid:/usr/bin/ffmpeg" ffmpeg-static
    docker rm -f "$cid" >/dev/null
    chmod +x ffmpeg-static
fi
got=$(md5sum ffmpeg-static | awk '{print $1}')
if [ "$got" != "$FFMPEG_MD5_EXPECTED" ]; then
    echo "!! ffmpeg md5 不符：$got != $FFMPEG_MD5_EXPECTED" >&2
    exit 1
fi

REV=$(sha256sum asr_app.py | cut -c1-12)
NOW=$(date -u +%FT%TZ)
echo "BUILD_ID=$BUILD_ID  REV=$REV  BASE=$BASE_IMAGE"

# 3) 构建（--network host：默认桥接在这台机器上吞吐异常慢，llamacpp 那次已踩过）
docker build --network host \
    --build-arg BASE_IMAGE="$BASE_IMAGE" \
    --build-arg BUILD_ID="$BUILD_ID" \
    --build-arg BUILD_REV="$REV" \
    --build-arg BUILD_TIME="$NOW" \
    -t "$IMAGE:$BUILD_ID" \
    -t "$IMAGE:$BUILD_ID-$REV" \
    .

# 4) 体检
echo
docker images "$IMAGE" --format '{{.Repository}}:{{.Tag}}  {{.Size}}  {{.ID}}'
echo "--- 分层 ---"
docker history --no-trunc --format '{{.Size}}\t{{.CreatedBy}}' "$IMAGE:$BUILD_ID" | head -12
