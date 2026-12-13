import os

ROOTFS_EXPAND = r"""#!/bin/sh
# 首启把 rootfs 的文件系统扩到整个分区（只扩文件系统，不动分区表）
# 坑：这台机器上 mount 显示的是 /dev/root，但 /dev 下并没有这个节点，
# 以前按 mount 取设备名永远取不到，脚本等于空跑，7G 分区一直只有 1G 在用。
# 正确的设备名要从 /proc/cmdline 的 root= 里拿。
ROOT=$(sed -n 's/^.*root=\([^ ]*\).*$/\1/p' /proc/cmdline)
[ -z "$ROOT" ] && ROOT=$(readlink -f /dev/root 2>/dev/null)
case "$ROOT" in
	/dev/mmcblk*|/dev/sd*|/dev/ubiblock*|/dev/ubi*) ;;
	*) logger -t openwrt "rootfs 扩容跳过：认不出根设备 ($ROOT)"; exit 0 ;;
esac
[ -e "$ROOT" ] || exit 0
RS=$(command -v resize2fs || echo /usr/sbin/resize2fs)
[ -x "$RS" ] || exit 0
before=$(df / 2>/dev/null | tail -1 | awk '{print $2}')
"$RS" "$ROOT" >/dev/null 2>&1
after=$(df / 2>/dev/null | tail -1 | awk '{print $2}')
logger -t openwrt "rootfs 扩容: $ROOT ${before}K -> ${after}K"
exit 0
"""

AUTOMOUNT = r"""#!/bin/sh
# 分区/移动盘自动挂载：非根分区全部挂到 /mnt/*
uci -q set fstab.@global[0].anon_mount='1'
uci -q set fstab.@global[0].anon_swap='0'
uci -q set fstab.@global[0].auto_swap='0'
uci -q set fstab.@global[0].delay_root='0'
uci -q commit fstab
/etc/init.d/fstab enable >/dev/null 2>&1
exit 0
"""


def _w(root, rel, content, mode=0o644):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.chmod(p, mode)


def write_systemfix(root):
    _w(root, "etc/uci-defaults/96-rootfs-expand", ROOTFS_EXPAND, 0o755)
    _w(root, "etc/uci-defaults/97-automount", AUTOMOUNT, 0o755)
    return root
