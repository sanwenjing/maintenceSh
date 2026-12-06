"""让出网优先走 IPv4。

这台机器（宿主机和容器都一样）IPv6 是"有一条 unreachable 路由"的状态，
而不少国内站点（eastmoney、sina）的 AAAA 记录排在最前面，于是连接直接
"Remote end closed connection"——看起来像被墙，其实是拿到了一个走不通的 IPv6。
装上这个补丁后 getaddrinfo 把 IPv4 排到前面，同样的地址就能通了。
"""
import socket

_orig = socket.getaddrinfo


def _ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
    res = _orig(host, port, family, type, proto, flags)
    if family in (0, socket.AF_UNSPEC):
        try:
            res = sorted(res, key=lambda r: 0 if r[0] == socket.AF_INET else 1)
        except Exception:
            pass
    return res


def install():
    if getattr(socket, "_darling_v4first", False):
        return False
    socket.getaddrinfo = _ipv4_first
    socket._darling_v4first = True
    return True
