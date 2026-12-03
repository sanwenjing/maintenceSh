# fs-voice —— 中文语音能力（ASR + TTS）＋ 作为一个 SIP 分机接进 FreeSWITCH
#
# 【体积说明】这是 AI 语音镜像，体积天生大（模型 90MB + onnxruntime 60MB + whisper 二进制）：
#   whisper tiny 模型 31MB、piper 中文音色 60MB、onnxruntime/numpy ~60MB、pjproject ~8MB。
#   破例理由：模型和推理运行时是业务本身，不是构建残留；构建工具链全部隔离在 builder 阶段。
#
# 和 fs-pbx 的关系：完全不碰，fs-pbx 保持最小形态；这里用 SIP 注册成 8100 分机。
#
# 对外：
#   8100（SIP 分机，双向通话）
#   HTTP 18090：/health /status /tts /asr /call

# ---- 阶段 1：编 whisper.cpp（静态二进制）----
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

# ---- 阶段 3：运行时 ----
FROM repo.local.com/alpine:v3.23

ENV TZ=Asia/Shanghai \
    FPBX_TTS_MODEL=/opt/voice/models/piper-zh.onnx \
    HTTP_PORT=18090 \
    SIP_DOMAIN=192.168.31.150 \
    SIP_EXT=8100 \
    SIP_PASS=fs8100pass \
    SIP_PORT=5070 \
    SIP_RTP_START=40000 \
    SIP_RTP_COUNT=100 \
    VOICE_TMP=/opt/voice/tmp

# 两个关于体积的决定：
#   ffmpeg —— 为了把对方发来的语音条（mka/opus）转成 wav。约 74MB，里面带整套视频编解码，
#             只要音频其实用不上 x265/x264/aom，但 apk 包是整体的拆不开，自己编译不值当。
#   sympy   —— onnxruntime 在包元数据里声明的依赖（导出模型才用），推理路径根本不 import。
#             apk del 用不了（硬依赖），只能绕过包管理直接删。实测 TTS/ASR 全正常。
#   /usr/include —— 编译期头文件，运行时不需要。
# tzdata 装完别删：musl 解 TZ 要读 /usr/share/zoneinfo，删了会静默回落 UTC。
# 只留 /etc/localtime 不够——TZ 环境变量优先，解析失败就当 UTC 用。
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache tzdata \
 && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
 && echo Asia/Shanghai > /etc/timezone \
 && apk add --no-cache python3 py3-numpy py3-onnxruntime sox espeak-ng wget \
      pjproject pjproject-dev \
      ffmpeg \
 && rm -rf /var/cache/apk/* \
 && rm -rf /usr/lib/python3.12/site-packages/sympy /usr/include

COPY --from=whisperbuild /w/build/bin/whisper-cli /opt/voice/bin/whisper-cli
COPY --from=pjsipbuild /src/pjsip-apps/src/swig/_pjsua2.so /usr/lib/python3.12/site-packages/_pjsua2.so
COPY --from=pjsipbuild /src/pjsip-apps/src/swig/pjsua2.py /usr/lib/python3.12/site-packages/pjsua2.py
COPY app/ /opt/voice/app/

RUN chmod +x /opt/voice/bin/whisper-cli \
 && mkdir -p /opt/voice/models /opt/voice/tmp \
 && wget -q -O /opt/voice/models/ggml-tiny-q5_1.bin \
      https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny-q5_1.bin \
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
