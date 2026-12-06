#!/bin/sh
# 面板活着 **且** broker 认证通道活着才算健康。
# 只看 8080 会漏掉 dynsec 配置读不了、broker 挂掉这类情况。
out=$(wget -qO- --timeout=5 http://127.0.0.1:8080/healthz.php 2>/dev/null) || exit 1
echo "$out" | grep -q '"broker":"ok"' || exit 1
echo "$out" | grep -q '"panel":"ok"' || exit 1
exit 0
