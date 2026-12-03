#!/usr/bin/env python3
"""从本机发一个最小 INVITE，打印对端回的 SIP 状态行。用于验证封禁是否真的拦住。"""
import socket
import sys

host = sys.argv[1] if len(sys.argv) > 1 else "172.17.0.3"
port = int(sys.argv[2]) if len(sys.argv) > 2 else 5060
lport = 5099

msg = (
    "INVITE sip:1004@{h} SIP/2.0\r\n"
    "Via: SIP/2.0/UDP 172.17.0.1:{lp};branch=z9hG4bKprobe1;rport\r\n"
    "Max-Forwards: 70\r\n"
    "From: <sip:probe@172.17.0.1>;tag=p1\r\n"
    "To: <sip:1004@{h}>\r\n"
    "Call-ID: probe1@172.17.0.1\r\n"
    "CSeq: 1 INVITE\r\n"
    "Contact: <sip:probe@172.17.0.1:{lp}>\r\n"
    "Content-Length: 0\r\n"
    "\r\n"
).format(h=host, lp=lport)

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", lport))
s.settimeout(3)
s.sendto(msg.encode(), (host, port))
try:
    data, _ = s.recvfrom(8192)
    text = data.decode("utf-8", "replace")
    print(text.split("\r\n")[0])
except socket.timeout:
    print("NO-RESPONSE")
