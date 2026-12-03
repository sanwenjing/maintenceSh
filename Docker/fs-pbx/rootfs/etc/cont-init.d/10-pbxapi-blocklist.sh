#!/bin/sh
# s6 cont-init：把封禁链准备好。
#
# 在 00-fs-pbx-init.sh 之后、FreeSWITCH 启动之前执行，此时容器是 root，
# 有 NET_ADMIN，可以建链。之后 API 以 nginx 用户运行，靠 xtables 上的
# cap_net_admin 文件能力继续增删规则（Dockerfile 里 setcap）。
#
# 没有 NET_ADMIN 时不做任何事，也不让启动失败：封禁是附加能力，
# 不该因为它拖垮整个 PBX。
set -e

# 1) 建链并挂到 INPUT 首位。容器每次启动都重建，规则不跨重启保留。
if iptables -n -L AIP_BLOCK >/dev/null 2>&1 || iptables -N AIP_BLOCK >/dev/null 2>&1; then
  iptables -C INPUT -j AIP_BLOCK >/dev/null 2>&1 || iptables -I INPUT 1 -j AIP_BLOCK >/dev/null 2>&1
  if iptables -n -L AIP_BLOCK >/dev/null 2>&1; then
    echo "[cont-init] AIP_BLOCK 就绪"
  else
    echo "[cont-init] 警告：建链失败，封禁不可用（容器缺 NET_ADMIN？）"
  fi
else
  echo "[cont-init] 警告：iptables 不可用（容器缺 NET_ADMIN？），封禁功能关闭，其余照常"
fi

# 2) 清理脚本要能被 crond 以 php 调用
[ -f /var/www/pbxapi/bin/blocklist-gc.php ] && chmod +x /var/www/pbxapi/bin/blocklist-gc.php

# 3) 启动时对账一遍：blocklist.json 里的记录对应的规则已经随重启消失，
#    这一步会把过时记录清掉，避免页面显示封着、实际放行。
php /var/www/pbxapi/bin/blocklist-gc.php 2>/dev/null || true
