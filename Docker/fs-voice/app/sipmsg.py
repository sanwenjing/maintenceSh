"""SIP MESSAGE（短信）的收发小工具。

pjsua2 的 Python 绑定只给了 onInstantMessage 回调，没有 sendInstantMessage，
所以发信自己走 UDP + digest：先发一条，吃 401/407，算出 response 再发一遍。
只依赖标准库，够用就好。
"""
import hashlib
import os
import random
import re
import socket
import time

UA = "DarlingSMS/1.0"


def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


class UAC:
    def __init__(self, server, user, password, port=5060, domain=""):
        self.server = server
        self.user = user
        self.password = password
        self.port = int(port)
        self.domain = domain or server
        self.ip = socket.gethostbyname(server)
        self.last_call_id = ""
        self.last_call_id = ""

    # ---------- 组包 ----------
    def _msg(self, to_user, body, ctype="text/plain;charset=UTF-8", cseq=1,
             call_id=None, branch=None, auth="", tag=None):
        call_id = call_id or "%s@%s" % (uuid_hex(), self.ip)
        branch = branch or "z9hG4bK" + uuid_hex()[:12]
        tag = tag or uuid_hex()[:8]
        uri = "sip:%s@%s" % (to_user, self.domain)
        data = body.encode("utf-8") if isinstance(body, str) else body
        lines = [
            "MESSAGE %s SIP/2.0" % uri,
            "Via: SIP/2.0/UDP %s:%d;branch=%s;rport" % (self.ip, self.port, branch),
            "Max-Forwards: 70",
            "From: <sip:%s@%s>;tag=%s" % (self.user, self.domain, tag),
            "To: <%s>" % uri,
            "Call-ID: %s" % call_id,
            "CSeq: %d MESSAGE" % cseq,
            "Contact: <sip:%s@%s:%d>" % (self.user, self.ip, self.port),
            "User-Agent: %s" % UA,
            "Content-Type: %s" % ctype,
            "Content-Length: %d" % len(data),
        ]
        if auth:
            lines.insert(8, "Authorization: %s" % auth)
        head = "\r\n".join(lines) + "\r\n\r\n"
        return call_id, branch, tag, head.encode("utf-8") + data

    def _read(self, sock, timeout=6.0):
        """读到最后一个响应（1xx 之后继续等 2xx/4xx）。"""
        sock.settimeout(timeout)
        end = time.time() + timeout
        last = ""
        while time.time() < end:
            try:
                buf, _ = sock.recvfrom(65535)
            except socket.timeout:
                break
            text = buf.decode("utf-8", "replace")
            code = text.split(" ", 2)[1] if text.startswith("SIP/2.0 ") else ""
            last = text
            if code and not code.startswith("1"):
                return code, text
        return "", last

    def send(self, to_user, body, ctype="text/plain;charset=UTF-8", retries=1):
        """发一条 MESSAGE，返回 (状态码, 说明)。

        没应答时**不另起一条消息**重发。以前重试会生成新 Call-ID，收信的手机
        只能当成第二条短信——同一句话收到两遍就是这么来的（2026-12-13 真机）。
        现在重发是把最后一包原样再打一遍：Call-ID、CSeq、branch 全不变，
        对方按 SIP 事务去重，手机上还是一条。
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", 0))
        try:
            cid, br, tag, pkt = self._msg(to_user, body, ctype)
            sock.sendto(pkt, (self.ip, self.port))
            code, text = self._read(sock)
            # 留痕：一条短信到底发了几个包、被谁挡、最后谁收下。
            # 真机上对方收过两遍，得先分清是我们发了两次，还是服务器送了两遍。
            self.last_call_id = cid
            try:
                print("[sms] 首包 to=%s code=%s call-id=%s len=%d"
                      % (to_user, code or "无", cid, len(body or "")), flush=True)
            except Exception:
                pass
            if code not in ("401", "407"):
                return self._retry(sock, pkt, code, text, to_user, cid, retries)
            chal = re.search(r'(WWW-Authenticate|Proxy-Authenticate):\s*Digest\s*(.+)', text, re.I)
            if not chal:
                return code, text
            params = dict(re.findall(r'(\w+)="?([^",]+)"?', chal.group(2)))
            realm = params.get("realm", self.domain)
            nonce = params.get("nonce", "")
            qop = params.get("qop", "")
            alg = (params.get("algorithm", "MD5") or "MD5").upper()
            if alg != "MD5":
                return code, "只支持 MD5 digest"
            ha1 = _md5("%s:%s:%s" % (self.user, realm, self.password))
            ha2 = _md5("MESSAGE:sip:%s@%s" % (to_user, self.domain))
            nc, cnonce = "00000001", uuid_hex()[:16]
            if "auth" in qop:
                resp = _md5("%s:%s:%s:%s:auth:%s" % (ha1, nonce, nc, cnonce, ha2))
                extra = ', qop=auth, nc=%s, cnonce="%s"' % (nc, cnonce)
            else:
                resp = _md5("%s:%s:%s" % (ha1, nonce, ha2))
                extra = ""
            hdr = ('Digest username="%s", realm="%s", nonce="%s", uri="sip:%s@%s", '
                   'response="%s", algorithm=MD5%s'
                   % (self.user, realm, nonce, to_user, self.domain, resp, extra))
            _, _, _, pkt2 = self._msg(to_user, body, ctype, cseq=2, call_id=cid,
                                      branch=br + "b", auth=hdr, tag=tag)
            sock.sendto(pkt2, (self.ip, self.port))
            code2, text2 = self._read(sock)
            try:
                print("[sms] 鉴权后 to=%s code=%s call-id=%s（共 2 个包，首包被挡）"
                      % (to_user, code2 or "无", cid), flush=True)
            except Exception:
                pass
            return self._retry(sock, pkt2, code2, text2, to_user, cid, retries)
        finally:
            sock.close()

    def _retry(self, sock, pkt, code, text, to_user, cid, retries):
        """没应答就把这一包原样重传（同事务），最多 retries 次。"""
        n = 0
        while not code and n < int(retries):
            n += 1
            sock.sendto(pkt, (self.ip, self.port))
            c2, t2 = self._read(sock)
            try:
                print("[sms] 同事务重传第 %d 次 to=%s code=%s call-id=%s"
                      % (n, to_user, c2 or "无", cid), flush=True)
            except Exception:
                pass
            if c2:
                code, text = c2, t2
        return code, text


def uuid_hex():
    return "%032x" % random.getrandbits(128)


def from_env(prefix="SIP_"):
    """用机器人自己的账号发信。"""
    server = (os.environ.get(prefix + "REGISTRAR") or os.environ.get(prefix + "DOMAIN") or "").strip()
    ext = (os.environ.get(prefix + "EXT") or "").strip()
    pwd = (os.environ.get(prefix + "PASS") or "").strip()
    domain = (os.environ.get(prefix + "DOMAIN") or server).split(":")[0]
    port = 5060
    if ":" in server:
        server, port = server.rsplit(":", 1)
    return UAC(server, ext, pwd, int(port), domain)


def send_text(to_user, text):
    """快捷方式：机器人 -> 某人 发一条短信。"""
    return from_env().send(str(to_user), text)
