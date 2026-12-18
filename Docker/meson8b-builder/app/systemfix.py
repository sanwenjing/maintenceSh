import os

ROOTFS_EXPAND = r"""#!/bin/sh
# 首启把 rootfs 扩到整个分区。
# 为什么不用在线 resize2fs：IB 生成的根文件系统在备份 GDT 布局上跟内核在线扩容
# 对不上，内核在 reserve_backup_gdb 处直接 EINVAL（dmesg: reserved block 64 not at
# offset 63），永远长不大。改成：切只读 -> 用 loop 当"未挂载文件系统"离线扩 -> 重启。
# 已经满容量就退出，不会重启循环。
ROOT=$(sed -n 's/^.*root=\([^ ]*\).*$/\1/p' /proc/cmdline)
[ -z "$ROOT" ] && ROOT=$(readlink -f /dev/root 2>/dev/null)
case "$ROOT" in
	/dev/mmcblk*|/dev/sd*) ;;
	*) logger -t openwrt "rootfs 扩容跳过：认不出根设备 ($ROOT)"; exit 0 ;;
esac
PART=$(basename "$ROOT")
[ -r "/sys/class/block/$PART/size" ] || exit 0
partkb=$(( $(cat "/sys/class/block/$PART/size") / 2 ))
fskb=$(df / 2>/dev/null | tail -1 | awk '{print $2}')
[ -n "$fskb" ] || exit 0
[ "$fskb" -ge $((partkb * 95 / 100)) ] && exit 0
RS=$(command -v resize2fs || echo /usr/sbin/resize2fs)
LS=$(command -v losetup || echo /usr/sbin/losetup)
[ -x "$RS" ] && [ -x "$LS" ] || exit 0
if ! mount -o remount,ro /; then
	logger -t openwrt "rootfs 扩容跳过：根分区切只读失败（有进程在写）"
	exit 0
fi
LOOP=$($LS -f)
if $LS "$LOOP" "$ROOT"; then
	"$RS" -f "$LOOP" >/dev/null 2>&1
	rc=$?
	$LS -d "$LOOP" 2>/dev/null
	sync
	if [ "$rc" = 0 ]; then
		logger -t openwrt "rootfs 已扩到整分区（${fskb}K -> ${partkb}K），重启生效"
		reboot -f
	fi
fi
mount -o remount,rw / 2>/dev/null
logger -t openwrt "rootfs 扩容失败，保持原样"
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

FW_NAT_HOTPLUG = r"""#!/bin/sh
# tether/wan 起来后补一次防火墙重载：开机时 fw4 可能先于 usb 网络就绪，
# 生成的规则里会漏掉 srcnat 链（没有任何 NAT），LAN 侧连上无线却上不了网。
[ "$ACTION" = ifup ] || [ "$ACTION" = ifupdate ] || exit 0
case "$INTERFACE" in
	tether|wan|wan6)
		( sleep 3; fw4 reload >/dev/null 2>&1 ) &
		;;
esac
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
    _w(root, "etc/hotplug.d/iface/99-fw-nat", FW_NAT_HOTPLUG, 0o755)
    return root
