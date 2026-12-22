import os

AUTOAP_CONF = """# 由玩客云构建站生成
# SSID 基名（留空 = 用主机名），实际 SSID = 基名-<网卡MAC后6位>-2.4G / -5G
AUTOAP_SSID='{ssid}'
AUTOAP_KEY='{key}'
"""

AUTOAP_ENSURE = r"""#!/bin/sh
# 自动开 AP：插入网卡那一刻按它的 MAC 算名字
#   SSID = 基名 + "-" + 该网卡 MAC 后 6 位 + 频段后缀（-2.4G / -5G）
#   MAC 后缀算一次就记进 /etc/autoap.names（按厂商段 OUI 记），
#   驱动把 MAC 随机化时也不会让名字跟着跳。
. /etc/autoap.conf 2>/dev/null

KEY="$AUTOAP_KEY"
[ -z "$KEY" ] && KEY="12345678"
NAMES=/etc/autoap.names
touch $NAMES 2>/dev/null

ls /sys/class/ieee80211/phy* >/dev/null 2>&1 || exit 0

need=0
[ -f /etc/config/wireless ] || need=1
if [ "$need" = 0 ]; then
	for d in $(uci show wireless 2>/dev/null | sed -n "s/^wireless\.\([^=]*\)=wifi-device$/\1/p"); do
		P=$(uci -q get wireless.$d.path)
		if [ -n "$P" ] && [ ! -e "/sys/devices/$P" ] && [ ! -e "/sys/devices/platform/$P" ]; then
			need=1
		fi
	done
fi
if [ "$need" = 1 ]; then
	mv -f /etc/config/wireless /etc/config/wireless.bak.$(date +%s) 2>/dev/null
	wifi config >/dev/null 2>&1
	[ -f /etc/config/wireless ] || exit 0
fi

BASE="$AUTOAP_SSID"
[ -z "$BASE" ] && BASE="$(uci -q get system.@system[0].hostname)"
[ -z "$BASE" ] && BASE="OpenWrt"
# 去掉我们以前可能叠上去的后缀，避免 -XXXXXX-2.4G-2.4G 这种
BASE=$(printf '%s' "$BASE" | sed -e 's/-[0-9A-Fa-f]\{6\}$//' -e 's/-2\.4G$//' -e 's/-5G$//')
[ -z "$BASE" ] && BASE="OpenWrt"

# 这张网卡的 MAC：配置里有就用，没有就从 phy 反查
# （OpenWrt 自己生成的 wifi-device 里从来不写 macaddr，只看配置会永远拿到空）
dev_mac() {
	_m=$(uci -q get wireless.$1.macaddr)
	if [ -z "$_m" ]; then
		_p=$(uci -q get wireless.$1.path)
		for p in /sys/class/ieee80211/phy*; do
			[ -e "$p" ] || continue
			if [ -n "$_p" ] && [ -e "/sys/devices/$_p" -o -e "/sys/devices/platform/$_p" ]; then
				case "$(readlink -f "$p/device" 2>/dev/null)" in
					*/"$_p") _m=$(cat "$p/macaddress" 2>/dev/null); [ -n "$_m" ] && break ;;
				esac
			fi
		done
		[ -z "$_m" ] && _m=$(cat /sys/class/ieee80211/phy*/macaddress 2>/dev/null | head -1)
	fi
	printf '%s' "$_m"
}

# 这张网卡的 6 位后缀：优先用该 OUI 记过的旧值（防随机化改名）
mac6_of() {
	_m=$(dev_mac "$1")
	[ -z "$_m" ] && return 1
	_m=$(printf '%s' "$_m" | tr -d ':' | tr 'a-f' 'A-F')
	[ ${#_m} -eq 12 ] || return 1
	_oui=$(printf '%s' "$_m" | cut -c1-6)
	_t=$(printf '%s' "$_m" | cut -c7-12)
	_s=$(sed -n "s/^${_oui} //p" $NAMES 2>/dev/null | head -1)
	[ -n "$_s" ] && _t="$_s"
	grep -q "^${_oui} " $NAMES 2>/dev/null || echo "$_oui $_t" >> $NAMES
	printf '%s' "$_t"
}

supports5() {
	_mac=$(dev_mac "$1" | tr 'A-F' 'a-f')
	[ -z "$_mac" ] && return 1
	for p in /sys/class/ieee80211/phy*; do
		[ -e "$p" ] || continue
		m=$(cat "$p/macaddress" 2>/dev/null | tr 'A-F' 'a-f')
		[ "$m" = "$_mac" ] || continue
		# iw 打印的是 "5180.0 MHz"（带小数），正则必须容忍 .0，否则永远判成不支持 5G
		n=$(iw phy "$(basename $p)" info 2>/dev/null | grep -cE '[5-9][0-9]{3}\.[0-9] MHz')
		[ "$n" -gt 0 ] && return 0
		return 1
	done
	return 1
}

changed=0

# 只在值真的不一样时才 set / delete，否则每 20 秒的看门狗会一直往 eMMC 写配置
setv() {
	[ "$(uci -q get wireless.$1.$2)" = "$3" ] && return 0
	uci -q set "wireless.$1.$2=$3"
	changed=1
}

delv() {
	[ -z "$(uci -q get wireless.$1.$2)" ] && return 0
	uci -q delete "wireless.$1.$2"
	changed=1
}

# --- AP 健康检查：USB 网卡热复位后 hostapd 仍挂在旧接口上，AP 不发信标，这里自动捡回来
is_rtw88() {
	# rtw88 系列（RTL8811CU 这类 USB 网卡）在 5G 上开 AP 会让 hostapd 卡死在内核态，
	# 信标发不出来；而且网卡本身 USB 层不稳，只认"第一次 wifi up"，重来要多复位。
	# 注意：这里的小循环变量绝不能叫 d，外层循环的 d 是 radio 段名，被覆盖会写坏配置。
	for _pd in /sys/class/ieee80211/phy*/device/driver; do
		[ -e "$_pd" ] || continue
		case "$(basename "$(readlink -f "$_pd")")" in
			rtw88*) return 0;;
		esac
	done
	return 1
}
usbdev_of_radio() {
	_p=$(uci -q get wireless.$1.path)
	printf '%s' "$_p" | sed -n 's#.*/usb[0-9]*/\([^/]*\)/.*#\1#p'
}
apfix() {
	[ -f /var/run/autoap.apfix ] && return 0
	ls -d /sys/class/ieee80211/phy* >/dev/null 2>&1 || return 0
	_need=0
	# 接口名不再写死 wlan*：新版 mac80211 是 phyN-apM，用 iw dev 枚举实际无线接口
	_ap_ifaces=$(iw dev 2>/dev/null | awk '$1=="Interface" {print $2}')
	[ -n "$_ap_ifaces" ] || _need=1
	if [ "$_need" = 0 ]; then
		_bad=0
		_ap=0
		for i in $_ap_ifaces; do
			t=$(iw dev "$i" info 2>/dev/null | awk '/^[ \t]*type /{print $2}')
			[ "$t" = "AP" ] || continue
			_ap=1
			iw dev "$i" info 2>/dev/null | grep -q '^[ \t]*ssid ' || _bad=1
		done
		[ "$_ap" = 1 ] || _need=1
		[ "$_bad" = 1 ] && _need=1
	fi
	[ "$_need" = 1 ] || return 0
	touch /var/run/autoap.apfix 2>/dev/null
	logger -t autoap "AP 未就绪，重建无线"
	(
		sleep 1
		/etc/init.d/wpad stop >/dev/null 2>&1
		for _hp in $(ps | awk '/hostapd/ && !/awk/ {print $1}'); do kill -9 $_hp 2>/dev/null; done
		sleep 3
		for _i in $(iw dev 2>/dev/null | awk '/Interface/{print $2}'); do iw dev $_i del 2>/dev/null; done
		rm -f /var/run/hostapd-phy*.conf
		_bus=$(usbdev_of_radio radio0)
		[ -n "$_bus" ] || _bus=2-1
		if [ -e "/sys/bus/usb/drivers/usb/$_bus" ]; then
			logger -t autoap "AP 不可用，复位 USB 网卡 $_bus"
			echo "$_bus" > /sys/bus/usb/drivers/usb/unbind
			sleep 12
			echo "$_bus" > /sys/bus/usb/drivers/usb/bind
			sleep 10
		fi
		/etc/init.d/wpad start >/dev/null 2>&1
		sleep 3
		wifi up >/dev/null 2>&1
		sleep 2
		rm -f /var/run/autoap.apfix
	) >/dev/null 2>&1 &
	return 0
}
apfix

# 老配置保留下来的情况：rtw88 网卡上如果还是 5g 的旧设置，就地纠回 2.4G。
# 5G 在这颗网卡上开 AP 会让 hostapd 卡死、信标发不出去，等于无线全废。
if is_rtw88; then
	_fix=0
	for d in $(uci show wireless 2>/dev/null | sed -n "s/^wireless\.\([^=]*\)=wifi-device$/\1/p"); do
		[ "$(uci -q get wireless.$d.band)" = "5g" ] || continue
		setv "$d" band 2g; setv "$d" hwmode 11n
		setv "$d" channel 6; setv "$d" htmode HT20
		_fix=1
	done
	if [ "$_fix" = 1 ]; then
		for f in $(uci show wireless 2>/dev/null | sed -n "s/^wireless\.\([^.]*\)=wifi-iface$/\1/p"); do
			_s=$(uci -q get wireless.$f.ssid)
			case "$_s" in *-5G) uci -q set wireless.$f.ssid="${_s%-5G}";; esac
		done
		uci -q commit wireless
		logger -t autoap "配置是 5g 旧设置，已纠回 2.4G"
		wifi up >/dev/null 2>&1
	fi
fi

# 只做首启那一趟：打过标记就不再重配，之后 band / SSID / 密码 全听用户在 LuCI 里改的。
# （以前这里每 20 秒重写一遍，用户在页面上改完就被改回去，等于改不了。）
if [ -e /etc/autoap.provisioned ]; then
	exit 0
fi

for d in $(uci show wireless 2>/dev/null | sed -n "s/^wireless\.\([^=]*\)=wifi-device$/\1/p"); do
	if supports5 "$d" && ! is_rtw88; then
		setv "$d" band 5g;    setv "$d" hwmode 11ac; suf='-5G'
	else
		setv "$d" band 2g;    setv "$d" hwmode 11n;  suf=''
	fi
	# 频道必须跟频段对上，而且不能交给 ACS：rtw88(8821cu) 上 channel auto
	# 走 acs_survey 跑不出结果，接口拿不到信道 -> 不发信标（手机搜不到）。
	# 所以直接按频段写死：5G 用 36/VHT80，2G 用 6/HT20。5G 只给非 rtw88 的网卡用。
	if [ "$suf" = '-5G' ]; then
		setv "$d" channel 36; setv "$d" htmode VHT80
	else
		setv "$d" channel 6;  setv "$d" htmode HT20
	fi

	m6=$(mac6_of "$d" 2>/dev/null)
	if [ -n "$m6" ]; then
		ssid="$BASE-$m6$suf"
	else
		ssid="$BASE$suf"
	fi

	ifc=$(uci show wireless 2>/dev/null | sed -n "s/^wireless\.\([^=]*\)\.device='\{0,1\}$d'\{0,1\}$/\1/p" | head -1)
	if [ -z "$ifc" ]; then
		ifc=$(uci add wireless wifi-iface)
		[ -z "$ifc" ] && continue
		uci -q set wireless.$ifc.device="$d"
	fi
	[ "$(uci -q get wireless.$ifc.ssid)" = "$ssid" ] || changed=1
	setv "$d" disabled 0
	setv "$ifc" mode ap
	setv "$ifc" ssid "$ssid"
	setv "$ifc" encryption psk2
	setv "$ifc" key "$KEY"
	setv "$ifc" network lan
	setv "$ifc" disabled 0
done
# 只有真改过才落盘：这脚本每 20 秒跑一次，无条件 commit 等于天天拿 eMMC 磨
[ "$changed" = 1 ] && uci -q commit wireless
# 首启这一趟配好了就把标记落下，以后不再插手用户在 LuCI 里改的无线配置
touch /etc/autoap.provisioned 2>/dev/null

[ "$changed" = 1 ] || [ ! -e /var/run/autoap.up ] || exit 0
wifi up >/dev/null 2>&1
touch /var/run/autoap.up 2>/dev/null
logger -t autoap "无线已开：$ssid"
exit 0
"""

AUTOAP_INIT = r"""#!/bin/sh /etc/rc.common
# 自动 AP 看门狗 + USB 上网卡补挂（网卡可能插得比启动晚）
START=96
STOP=10

TETHER=/usr/sbin/tether-up

boot() {
	start
}

start() {
	mkdir -p /var/run
	[ -f /var/run/autoap.pid ] && kill "$(cat /var/run/autoap.pid)" 2>/dev/null
	(
		while true; do
			for d in /sys/class/net/*; do
				n=$(basename "$d")
				[ "$n" = "lo" ] && continue
				"$TETHER" "$n" >/dev/null 2>&1
			done
			/usr/sbin/autoap-ensure >/dev/null 2>&1
			sleep 20
		done
	) &
	echo $! > /var/run/autoap.pid
	return 0
}

stop() {
	[ -f /var/run/autoap.pid ] && kill "$(cat /var/run/autoap.pid)" 2>/dev/null
	rm -f /var/run/autoap.pid
	return 0
}
"""

TETHER_UP = r"""#!/bin/sh
# USB 上网（RNDIS / CDC-ECM / NCM / 部分 USB 网卡）自动做成上游
DEV="$1"
[ -z "$DEV" ] && exit 0
case "$DEV" in
	lo|br-*|eth0|wlan*|usb0) ;;
	usb*|eth1|eth2|eth3) ;;
	*) exit 0 ;;
esac
[ -e "/sys/class/net/$DEV/device" ] || exit 0
DRV=$(basename "$(readlink -f "/sys/class/net/$DEV/device/driver" 2>/dev/null)" 2>/dev/null)
case "$DRV" in
	rndis_host|cdc_ether|cdc_ncm|cdc_subset|r8152|ax88179_178a|asix|sr9700|rndis_wlan) ;;
	*) exit 0 ;;
esac

if [ "$(uci -q get network.tether.device)" != "$DEV" ] || [ -z "$(uci -q get network.tether)" ]; then
	uci -q set network.tether=interface
	uci -q set network.tether.proto='dhcp'
	uci -q set network.tether.metric='20'
	uci -q set network.tether.device="$DEV"
	uci -q set network.tether.peerdns='1'
	uci -q commit network

	i=0
	while [ "$i" -lt 12 ]; do
		n=$(uci -q get "firewall.@zone[$i].name")
		[ -z "$n" ] && break
		if [ "$n" = "wan" ]; then
			case " $(uci -q get firewall.@zone[$i].network) " in
				*" tether "*) ;;
				*) uci -q add_list "firewall.@zone[$i].network=tether"; uci -q commit firewall ;;
			esac
			break
		fi
		i=$((i + 1))
	done

	/etc/init.d/network reload >/dev/null 2>&1
	sleep 1
fi

ifup tether >/dev/null 2>&1
logger -t tether "上游: $DEV ($DRV)"
exit 0
"""

HOTPLUG_TETHER = """#!/bin/sh
[ "$ACTION" = "add" ] || exit 0
[ -n "$DEVICENAME" ] && /usr/sbin/tether-up "$DEVICENAME" >/dev/null 2>&1 &
exit 0
"""

HOTPLUG_AUTOAP = """#!/bin/sh
[ "$ACTION" = "add" ] || exit 0
sleep 3
/usr/sbin/autoap-ensure >/dev/null 2>&1 &
exit 0
"""


def _w(root, rel, content, mode=0o644):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.chmod(p, mode)


def _link(root, rel, target):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if not os.path.lexists(p):
        os.symlink(target, p)


def write_netstack(root, ssid="", key=""):
    """写入自动 AP 与 USB 上网自动上游。ssid 留空 = 基名用主机名；key 留空 = 12345678。"""
    _w(root, "etc/autoap.conf", AUTOAP_CONF.format(ssid=ssid, key=key))
    _w(root, "usr/sbin/autoap-ensure", AUTOAP_ENSURE, 0o755)
    _w(root, "usr/sbin/tether-up", TETHER_UP, 0o755)
    _w(root, "etc/init.d/autoap", AUTOAP_INIT, 0o755)
    _link(root, "etc/rc.d/S96autoap", "../init.d/autoap")
    _w(root, "etc/hotplug.d/net/40-usb-tether", HOTPLUG_TETHER, 0o755)
    _w(root, "etc/hotplug.d/net/41-autoap", HOTPLUG_AUTOAP, 0o755)
    return root
