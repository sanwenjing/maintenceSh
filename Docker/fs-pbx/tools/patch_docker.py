#!/usr/bin/env python3
# 幂等：给 Dockerfile 加 iptables/libcap 依赖与文件能力
import sys

p = "/root/git/maintenceSh/Docker/fs-pbx/Dockerfile"
s = open(p).read()
orig = s

if "iptables libcap" not in s:
    s = s.replace("      sox \\\n", "      sox \\\n      iptables libcap \\\n", 1)

if "setcap cap_net_admin" not in s:
    anchor = "&& ln -sf /usr/bin/php83 /usr/bin/php \\\n"
    add = ("&& touch /run/xtables.lock && chmod 666 /run/xtables.lock \\\n"
           " && setcap cap_net_admin+ep /usr/sbin/xtables-nft-multi \\\n")
    s = s.replace(anchor, anchor + add, 1)

if s != orig:
    open(p, "w").write(s)
    print("Dockerfile patched")
else:
    print("Dockerfile unchanged")

print("iptables libcap:", "iptables libcap" in s)
print("setcap:", "setcap cap_net_admin" in s)
