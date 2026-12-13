#!/usr/bin/env python3
"""给 imagebuilder 出的 root.ext4 补 modules.dep / modules.alias。
容器里没有 depmod，只能自己扫 .ko 的 .modinfo 段。
用法: moduledep.py <root.ext4> <版本号 例如 6.18.67>
"""
import os
import re
import subprocess
import sys
import tempfile

MODDIR = "/lib/modules/%s"


def dbg(img, cmd):
    return subprocess.run(["debugfs", "-R", cmd, img],
                          capture_output=True, text=True).stdout


def dbgw(img, cmd):
    return subprocess.run(["debugfs", "-w", "-R", cmd, img],
                          capture_output=True, text=True).stdout


def main():
    img = sys.argv[1]
    ver = sys.argv[2]
    base = MODDIR % ver
    out = dbg(img, "ls %s" % base)
    kos = sorted({m for m in re.findall(r"[\w.+-]+\.ko", out)})
    if not kos:
        print("没找到 .ko，放弃")
        return 1
    tmp = tempfile.mkdtemp()
    info = {}
    for k in kos:
        p = os.path.join(tmp, k)
        dbg(img, "dump %s/%s %s" % (base, k, p))
        if not os.path.exists(p):
            continue
        with open(p, "rb") as fh:
            raw = fh.read()
        deps = re.search(rb"depends=([^\x00]*)", raw)
        deps = deps.group(1).decode() if deps else ""
        aliases = [a.decode() for a in re.findall(rb"alias=([^\x00]+)", raw)]
        info[k] = (deps.split(), aliases)

    lines = []
    for k in sorted(info):
        deps = info[k][0]
        lines.append("%s: %s" % (k, " ".join(d + ".ko" if not d.endswith(".ko") else d for d in deps)))
    dep_txt = "\n".join(lines) + "\n"

    alias_lines = []
    for k in sorted(info):
        for a in info[k][1]:
            alias_lines.append("%s: %s" % (a, k))
    alias_txt = "\n".join(alias_lines) + ("\n" if alias_lines else "")

    for name, txt in (("modules.dep", dep_txt), ("modules.alias", alias_txt)):
        p = os.path.join(tmp, name)
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(txt)
        dbgw(img, "rm %s/%s" % (base, name))
        dbgw(img, "write %s %s/%s" % (p, base, name))

    print("modules.dep %d 行 / modules.alias %d 行（%d 个模块）"
          % (len(lines), len(alias_lines), len(info)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
