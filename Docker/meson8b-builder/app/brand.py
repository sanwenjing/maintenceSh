import os

# 官方 OpenWrt 标识（单色版，形状取自项目官方 mark，未改动）
SYMBOL = ('m12 0c-3.906 0-7.4465 1.5949-10.006 4.1543l1.6953 1.6953c2.1278-2.1278 '
          '5.069-3.4395 8.3105-3.4395 3.2416 0 6.1833 1.3122 8.3105 3.4395l1.6953-1.6953'
          'c-2.56-2.5594-6.0999-4.1543-10.006-4.1543zm0 4.3203c-2.7091 0-5.1685 1.1138-6.9473 '
          '2.8926l1.6953 1.6953c1.346-1.346 3.2079-2.1777 5.252-2.1777 2.0435 0 3.9053 0.83172 '
          '5.252 2.1777l1.6953-1.6953c-1.7782-1.7782-4.2381-2.8926-6.9473-2.8926zm-7.7285 '
          '3.7559c-1.3295 1.6792-2.1113 3.7906-2.1113 6.084 0 5.4189 4.4216 9.8398 9.8398 '
          '9.8398 5.4183 0 9.8398-4.4209 9.8398-9.8398 0-2.2934-0.79833-4.4048-2.1113-6.084'
          'l-1.7129 1.7129c0.8974 1.2298 1.4297 2.7427 1.4297 4.3711 0 4.1053-3.34 '
          '7.4473-7.4453 7.4473-4.1052 0-7.4473-3.342-7.4473-7.4473 0-1.6284 '
          '0.53174-3.1413 1.4297-4.3711l-1.7109-1.7129zm7.7285 0.56641c-1.5128 0-2.8928 '
          '0.61633-3.9062 1.6133l1.6953 1.6953c1.2219-1.2195 3.2006-1.2195 4.4219 0'
          'l1.6953-1.6953c-1.0354-1.0361-2.4416-1.6176-3.9062-1.6133zm0 3.8887c-0.8997 '
          '0-1.6289 0.72911-1.6289 1.6289 0 0.8992 0.72921 1.6289 1.6289 1.6289 0.8998 0 '
          '1.6289-0.72971 1.6289-1.6289-0.0019-0.8992-0.72971-1.6277-1.6289-1.6289z')

BLUE = "#0057A8"

# 登录页 / 顶栏用的方标（官方 mark 原样缩放，不重画）
LOGO = ("""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 140 140" role="img" aria-label="OpenWrt">
  <g transform="translate(6,6) scale(5.34)" fill="%s"><path d="%s"/></g>
</svg>
""" % (BLUE, SYMBOL))

# 横向字标：官方 mark + 纯文字项目名（不模仿官方那套定制字形）
WORDMARK = ("""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 460 120" role="img" aria-label="OpenWrt">
  <g transform="translate(4,14) scale(3.8)" fill="%s"><path d="%s"/></g>
  <text x="120" y="80" font-family="Helvetica, Arial, sans-serif" font-size="52"
        font-weight="600" fill="%s">OpenWrt</text>
</svg>
""" % (BLUE, SYMBOL, BLUE))

BANNER = r"""
   ___                    __        __  ___
  / _ \ _ __   ___ _ __   \ \      / / | _ \
 | | | | '_ \ / _ \ '_ \   \ \ /\ / /  | | | |
 | |_| | |_) |  __/ | | |   \ V  V /   | |_| |
  \___/| .__/ \___|_| |_|    \_/\_/    |___/
       |_|

   OpenWrt · Thunder OneCloud (amlogic-meson8b)
   LuCI: http://<本机IP>/   用户 root
"""

UCI_DEFAULTS = r"""#!/bin/sh
# 首启：主机名（前缀-网卡MAC后6位）、时区、默认主题、发行版标识
_pfx='{brand}'
_mac=$(cat /sys/class/net/eth0/address 2>/dev/null | tr -d ':')
[ -z "$_mac" ] && _mac=$(cat /sys/class/net/br-lan/address 2>/dev/null | tr -d ':')
[ -n "$_mac" ] && _mac=$(printf '%s' "$_mac" | cut -c7-12 | tr 'a-f' 'A-F')
if [ -n "$_mac" ]; then _host="$_pfx-$_mac"; else _host="$_pfx"; fi
uci -q set system.@system[0].hostname="$_host"
uci -q set system.@system[0].description='OpenWrt'
uci -q set system.@system[0].timezone='CST-8'
uci -q set system.@system[0].zonename='Asia/Shanghai'
uci -q commit system
[ -x /etc/init.d/system ] && /etc/init.d/system reload >/dev/null 2>&1 || true

uci -q set luci.main.mediaurlbase='/luci-static/argon'
uci -q commit luci

if [ -f /etc/openwrt_release ]; then
	sed -i "s/^DISTRIB_DESCRIPTION=.*/DISTRIB_DESCRIPTION='OpenWrt 24.10.5'/" /etc/openwrt_release
fi
exit 0
"""


def _w(root, rel, content, mode=0o644):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.chmod(p, mode)


def write_brand(root, brand="OpenWrt"):
    brand = (brand or "OpenWrt").strip() or "OpenWrt"
    host_prefix = brand.replace(" ", "-")
    # 注意：不能往 /www/luci-static/argon 里写东西。luci-theme-argon 自带这些文件，
    # 覆盖会让 opkg 安装时报文件冲突（IB 不带 --force-overwrite），整个构建失败。
    # 想换主题图标请改主题自带的 branding，或另写 etc/uci-defaults 里抄。
    # 控制台 banner
    _w(root, "etc/banner", BANNER)
    # 首启改主机名 / 主题 / 发行版标识
    _w(root, "etc/uci-defaults/98-brand-defaults",
       UCI_DEFAULTS.replace("{brand}", host_prefix), 0o755)
    return root
