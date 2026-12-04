# fs-voice —— 中文语音能力（ASR + TTS）＋ 作为一个 SIP 分机接进 FreeSWITCH
#
# 【2.11 的体积改造，2026-12-04】
#   1) 本地 whisper 变成可选：默认不打进镜像（ASR 走 192.168.31.33:9100 的 SenseVoice）。
#      需要兜底时 --build-arg WITH_LOCAL_ASR=1，回归旧行为。
#   2) ffmpeg 从 apk 整体包换成自己编的最小静态版：只要 matroska/mov/wav/mp3/ogg 解封装
#      ＋ opus/aac/mp3/flac/pcm 解码，视频那一整套（x265/aom/SvtAv1）一个不留。
#      apk 的 ffmpeg 约 74MB 且拆不开，最小版只要几 MB。
#   3) 删掉 py3-onnxruntime 自带的命令行工具 onnx_test_runner（17MB，推理路径不用）。
#   4) 删 pjproject-dev：只有编译期需要，运行期用的是 pjproject 本身。
#   espeak-ng 和它的数据**不能删**：Piper 念中文要先 espeak-ng -v cmn 出 IPA，
#   删了 TTS 直接哑。
#
# 对外：
#   5070/udp（SIP 分机）、HTTP 18090：/status /tts /asr /call /notify /jobs /tasks /inbox /persons /skills/share
#
# 和 fs-pbx 的关系：完全不碰，fs-pbx 保持最小形态；这里用 SIP 注册成 1004/1005 分机。

ARG WITH_LOCAL_ASR=0

# ---- 阶段 1：编 whisper.cpp（只在 WITH_LOCAL_ASR=1 时真正用得上）----
FROM repo.local.com/alpine:v3.23 AS whisperbuild
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache build-base cmake curl \
 && curl -sL -o /tmp/w.tar.gz https://ghproxy.net/https://github.com/ggml-org/whisper.cpp/archive/refs/tags/v1.7.4.tar.gz \
 && mkdir -p /w && tar xzf /tmp/w.tar.gz -C /w --strip-components=1 \
 && cd /w && cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
      -DWHISPER_BUILD_TESTS=OFF -DGGML_OPENMP=OFF >/dev/null \
 && cmake --build build -j4 --target whisper-cli >/dev/null

# ---- 阶段 2：编 pjsua2 的 Python 绑定（链接系统 pjproject 2.16）----
FROM repo.local.com/alpine:v3.23 AS pjsipbuild
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache pjproject pjproject-dev swig python3 python3-dev build-base wget openssl-dev \
 && rm -rf /var/cache/apk/*
RUN wget -q -O /tmp/pj.tar.gz https://ghproxy.net/https://github.com/pjsip/pjproject/archive/refs/tags/2.16.tar.gz \
 && mkdir -p /src && tar xzf /tmp/pj.tar.gz -C /src --strip-components=1 \
 && cp /usr/include/pj/config_site.h /src/pjlib/include/pj/config_site.h
WORKDIR /src/pjsip-apps/src/swig
# -threads 必须加：pjsua 的回调是在它自己的工作线程里进来的，
# 没有 -threads 时 SWIG 不会做 GIL 处理，Python 侧的 onIncomingCall/onRegState 永远不触发。
RUN swig -c++ -python -threads -py3 -I/usr/include \
      -I../../../pjlib/include -I../../../pjlib-util/include -I../../../pjnath/include \
      -I../../../pjmedia/include -I../../../pjsip/include -I../../../pjsua2/include \
      -o pjsua2_wrap.cpp pjsua2.i \
 && g++ -shared -fPIC -O2 -DSWIG_PYTHON_THREADS pjsua2_wrap.cpp -o _pjsua2.so \
      -I/usr/include/python3.12 -I/usr/include \
      -I../../../pjlib/include -I../../../pjlib-util/include -I../../../pjnath/include \
      -I../../../pjmedia/include -I../../../pjsip/include -I../../../pjsua2/include \
      -lpjsua2 -lpjsua -lpjsip-ua -lpjsip-simple -lpjsip -lpjmedia-codec -lpjmedia \
      -lpjnath -lpjlib-util -lssl -lcrypto \
 && python3 -c "import sys; sys.path.insert(0,'.'); import pjsua2; print('pjsua2 ok')"

# ---- 阶段 3：最小的 ffmpeg（只解音频）----
# 收语音条只需要：matroska(.mka/opus)、mov(.m4a/aac)、wav、mp3、ogg 读得进来，
# 统一输出 8k 单声道 wav。别的编解码器一个不要，静态链接省掉运行时依赖。
FROM repo.local.com/alpine:v3.23 AS ffmpegbuild
COPY ffmpeg-8.0.tar.xz /src.tar.xz
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache build-base linux-headers \
 && mkdir -p /src && tar xJf /src.tar.xz -C /src --strip-components=1 \
 && cd /src && ./configure \
      --disable-everything --disable-doc --disable-network --disable-autodetect \
      --disable-x86asm --disable-programs --enable-ffmpeg \
      --enable-protocol=file,pipe \
      --enable-demuxer=matroska,mov,wav,mp3,ogg,flac,aac,amr \
      --enable-decoder=opus,aac,mp3,flac,vorbis,alac,pcm_s16le,pcm_s16be,pcm_u8,pcm_mulaw,pcm_alaw \
      --enable-parser=aac,opus,vorbis,mpegaudio,flac \
      --enable-filter=aresample,aformat,anull,atrim,anullsrc \
      --enable-muxer=wav --enable-encoder=pcm_s16le \
      --enable-swresample --enable-avfilter --enable-static --disable-shared \
      --extra-ldflags=-static \
      >/tmp/conf.log 2>&1 \
 && make -j4 >/tmp/make.log 2>&1 \
 && strip ffmpeg && ls -lh ffmpeg

# ---- 阶段 4：运行时 ----
FROM repo.local.com/alpine:v3.23
ARG WITH_LOCAL_ASR=0

ENV TZ=Asia/Shanghai \
    FPBX_TTS_MODEL=/opt/voice/models/piper-zh.onnx \
    HTTP_PORT=18090 \
    SIP_DOMAIN=192.168.31.150 \
    SIP_EXT=8100 \
    SIP_PASS=fs8100pass \
    SIP_PORT=5070 \
    SIP_RTP_START=40000 \
    SIP_RTP_COUNT=100 \
    VOICE_TMP=/opt/voice/tmp \
    VOICE_ASR_URL=http://192.168.31.33:9100/v1/audio/transcriptions

# 关于几处体积决定（2.11）：
#   espeak-ng / espeak-ng-data —— Piper 中文必须先转 IPA，删了 TTS 直接哑。
#   tzdata —— musl 解 TZ 要读 /usr/share/zoneinfo，删了会静默回落 UTC。
#   sympy —— onnxruntime 的包元数据依赖（导出模型才用），推理路径不 import，直接删。
#   /usr/include、pjproject-dev —— 编译期的东西，运行期不需要。
#   onnx_test_runner —— onnxruntime 包里的命令行工具，17MB，没人调用。
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache tzdata \
 && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
 && echo Asia/Shanghai > /etc/timezone \
 && apk add --no-cache python3 py3-numpy py3-onnxruntime sox espeak-ng wget pjproject \
 && rm -rf /var/cache/apk/* \
 && rm -rf /usr/lib/python3.12/site-packages/sympy /usr/include \
 && rm -f /usr/bin/onnx_test_runner

COPY --from=ffmpegbuild /src/ffmpeg /usr/bin/ffmpeg
COPY --from=pjsipbuild /src/pjsip-apps/src/swig/_pjsua2.so /usr/lib/python3.12/site-packages/_pjsua2.so
COPY --from=pjsipbuild /src/pjsip-apps/src/swig/pjsua2.py /usr/lib/python3.12/site-packages/pjsua2.py
COPY app/ /opt/voice/app/

# 本地 ASR 兜底：默认不打。WITH_LOCAL_ASR=1 时把 whisper-cli 和 tiny 模型装回来。
COPY --from=whisperbuild /w/build/bin/whisper-cli /tmp/whisper-cli
RUN mkdir -p /opt/voice/models /opt/voice/tmp \
 && if [ "$WITH_LOCAL_ASR" = "1" ]; then \
      mv /tmp/whisper-cli /opt/voice/bin/whisper-cli 2>/dev/null || { mkdir -p /opt/voice/bin && mv /tmp/whisper-cli /opt/voice/bin/whisper-cli; } ; \
      chmod +x /opt/voice/bin/whisper-cli ; \
      wget -q -O /opt/voice/models/ggml-tiny-q5_1.bin \
        https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny-q5_1.bin ; \
    else \
      rm -f /tmp/whisper-cli ; \
    fi \
 && wget -q -O /opt/voice/models/piper-zh.onnx \
      https://hf-mirror.com/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx \
 && wget -q -O /opt/voice/models/piper-zh.onnx.json \
      https://hf-mirror.com/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx.json \
 && python3 -c "import pjsua2; print('pjsua2 import ok')" \
 && ls -lh /opt/voice/models/

EXPOSE 18090 5070/udp 40000-40100/udp

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:18090/health || exit 1

CMD ["python3", "/opt/voice/app/sip_bot.py"]
