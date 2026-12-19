# fs-voice:1.9 —— 增量镜像
#
# 为什么这么做：Dockerfile 是"从零可重建"的完整版，每次都要
#   ① 从 ghproxy 拉 whisper.cpp 源码并 cmake 编译
#   ② 从 ghproxy 拉 pjproject 源码并 swig 编 Python 绑定
# 这两步依赖外网代理，网一抖就 `tar: invalid magic` 挂掉（1.9 第一次构建就死在这）。
# 但 whisper-cli 和 _pjsua2.so 在 1.8 里已经是编好的成品，重启一次移植没有意义。
#
# 所以本次以线上验证过的 1.8 为底座，只做三件事：
#   加 ffmpeg（收语音条转 wav）、删 sympy（省 42MB）、删 /usr/include（省 8MB）
#
# 长期仍以 Dockerfile 为准；这个文件是"只改运行时"时的快速通道。

FROM repo.local.com/fs-voice:1.8

RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache ffmpeg \
 && rm -rf /var/cache/apk/* \
 && rm -rf /usr/lib/python3.12/site-packages/sympy /usr/include \
 && ffmpeg -version | head -1 \
 && python3 -c "import pjsua2" \
 && ls /opt/voice/models/

COPY app/ /opt/voice/app/

CMD ["python3", "/opt/voice/app/sip_bot.py"]
