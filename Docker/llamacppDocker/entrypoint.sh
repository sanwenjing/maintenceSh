#!/bin/sh
# 启动时先把版本信息打到日志，再交给 llama-server。
# 目的：docker logs 里永远能一眼看出这个容器是哪一版、哪个提交、什么编译参数。
set -e

if [ -f /etc/llama-build.json ]; then
    echo "[llama-server] build: $(cat /etc/llama-build.json)"
fi

exec /usr/local/bin/llama-server "$@"
