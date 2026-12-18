# 31.33 上的语音服务（SenseVoice ASR + MeloTTS）镜像
#
# 设计要点（跟 llamacppDocker 一脉相承，但取舍相反）：
#   1. 模型不进镜像，405MB 走 :ro 挂载 —— 换模型不用重建镜像
#   2. 运行时只有 python + venv + ffmpeg，目标 <500MB
#   3. ffmpeg 用 fs-voice 镜像里那个 3.1MB 静态版（musl static，Ubuntu 上实测可跑），
#      不走 apt 那套 54MB。它只有解码器：本服务的 wav/pcm 输出不需要 ffmpeg，
#      mp3/opus/aac 三种 response_format 会不可用（小丽只用 wav，已确认）
#   4. 底座 python 必须 3.12（Ubuntu 24.04 自带），sherpa-onnx 的 wheel 才好对

ARG BASE_IMAGE=repo.local.com/ssh-ubuntu:1.0
FROM ${BASE_IMAGE}

# 底座自带 ENTRYPOINT /bin/sh /np.start，会把 CMD 吃掉（llamacpp 那次踩过同款坑），必须清空。
# 重新声明 BASE_IMAGE 是为了让下面的 build.json 能取到这个值（ARG 在 FROM 前声明，进 stage 后要再声明一次）。
ARG BASE_IMAGE
ARG APT_MIRROR=mirrors.cloud.tencent.com
ARG PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple
ARG BUILD_ID=dev
ARG BUILD_REV=unknown
ARG BUILD_TIME=unknown

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# ---- 系统依赖：libsndfile1（soundfile 必需）+ venv 模块 ----
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
        [ -f "$f" ] || continue; \
        sed -i -E "s#https?://(archive|security)\.ubuntu\.com/ubuntu/?#http://${APT_MIRROR}/ubuntu/#g" "$f"; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends libsndfile1 ca-certificates python3.12-venv; \
    rm -rf /var/lib/apt/lists/*

# ---- venv：只装 9 个包，版本与 2026-12-11 线上瘦身环境完全一致 ----
COPY requirements.txt /tmp/requirements.txt
RUN set -eux; \
    python3 -m venv /opt/sensevoice/venv; \
    /opt/sensevoice/venv/bin/pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r /tmp/requirements.txt; \
    /opt/sensevoice/venv/bin/pip check; \
    rm -f /tmp/requirements.txt

# ---- 应用与 ffmpeg ----
COPY asr_app.py /opt/sensevoice/asr_app.py
COPY ffmpeg-static /usr/local/bin/ffmpeg
RUN chmod +x /usr/local/bin/ffmpeg

# 构建指纹：容器启动时一眼看清跑的是哪一版
RUN printf '{"build":"%s","rev":"%s","time":"%s","base":"%s","python":"3.12","ffmpeg":"8.0-static","asr":"SenseVoiceSmall-int8","tts":"vits-melo-tts-zh_en"}\n' \
        "${BUILD_ID}" "${BUILD_REV}" "${BUILD_TIME}" "${BASE_IMAGE}" > /etc/voice-build.json

WORKDIR /opt/sensevoice
ENTRYPOINT []
EXPOSE 9100

# 健康检查必须验到"模型真加载完"，不能只验端口：
# 冷启动 ASR 约 1.6s + TTS 约 3.9s，而小丽那边 ASR 超时只有 5 秒。
HEALTHCHECK --interval=10s --timeout=5s --start-period=25s --retries=3 \
    CMD ["/opt/sensevoice/venv/bin/python3", "-c", "import json,sys,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:9100/healthz',timeout=3)); ok=d.get('asr',{}).get('load_sec') is not None and d.get('tts',{}).get('load_sec') is not None and not d.get('tts',{}).get('error'); sys.exit(0 if ok else 1)"]

CMD ["/opt/sensevoice/venv/bin/uvicorn", "asr_app:app", "--host", "0.0.0.0", "--port", "9100", "--workers", "1"]
