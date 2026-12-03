#!/usr/bin/env python3
# 把 iptables 依赖从主 apk 行挪成独立 RUN 层：避免改主行导致整层缓存失效
import re

p = "/root/git/maintenceSh/Docker/fs-pbx/Dockerfile"
s = open(p).read()

# 1) 回退主 apk 行
s = s.replace("      sox \\\n      iptables libcap \\\n", "      sox \\\n")

# 2) 回退 setcap 两行
s = s.replace(
    "&& ln -sf /usr/bin/php83 /usr/bin/php \\\n"
    " && touch /run/xtables.lock && chmod 666 /run/xtables.lock \\\n"
    " && setcap cap_net_admin+ep /usr/sbin/xtables-nft-multi \\\n",
    "&& ln -sf /usr/bin/php83 /usr/bin/php \\\n")

# 3) 插入独立层
block = (
    "# ---- 封禁能力：iptables + 文件能力 ----\n"
    "# 单独一层，不动上面那条大的 apk 行，否则每次改这里都要重下 FreeSWITCH 全家桶。\n"
    "# xtables 上的 cap_net_admin 让以 nginx 用户运行的 API 也能增删规则；\n"
    "# /run/xtables.lock 必须可写，否则非 root 调用会失败。\n"
    "RUN apk add --no-cache iptables libcap \\\n"
    " && touch /run/xtables.lock && chmod 666 /run/xtables.lock \\\n"
    " && setcap cap_net_admin+ep /usr/sbin/xtables-nft-multi \\\n"
    " && rm -rf /var/cache/apk/*\n"
    "\n"
)
anchor = "# ---- 运行时文件（s6 服务定义、nginx 站点、PHP 配置、初始化脚本）----\n"
if "封禁能力：iptables + 文件能力" not in s:
    s = s.replace(anchor, block + anchor, 1)

open(p, "w").write(s)
print("ok")
