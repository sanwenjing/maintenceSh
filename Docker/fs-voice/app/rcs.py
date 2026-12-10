# -*- coding: utf-8 -*-
"""RCS 文件传输：把「语音条」「图片」真正拿下来。

为什么需要这层：对方发语音/图片时，走 SIP 的只有一条几百字节的 XML，
真文件在运营商（这里是 linphone）的文件服务器上。

    <file-name>voice-recording-1796291910584.mka</file-name>
    <content-type>audio/wav;voice-recording=yes</content-type>
    <data url="https://files.linphone.org:443/.../xxx.mka" until="..."/>

安全上一句要紧的：URL 是对方给的。等于把「让机器人访问哪里」的决定权
交到外部手里，所有提权都由此开始。所以只许 https、只许公网地址、
限大小限时长，一条不满足就放弃，宁可回「收不到」。
"""
import ipaddress
import os
import re
import socket
import subprocess
import tempfile
import urllib.parse
import urllib.request

MAX_BYTES = 5 * 1024 * 1024      # 一条语音/图片超过 5MB 基本可以不要了
TIMEOUT = 20
MAX_SECONDS = 120                # 转码时长上限，防长音频把人拖死

_APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ffmpeg():
    """我自己的优先，其次系统的。容器是 Alpine，apk 装的在 /usr/bin。"""
    for p in (os.path.join(_APP, "bin", "ffmpeg"),
              "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.exists(p) and os.access(p, os.X_OK):
            return p
    return "ffmpeg"


FFMPEG = _ffmpeg()

RCS_CTYPE = "application/vnd.gsma.rcs-ft-http+xml"


def is_rcs(ctype, body=""):
    """这条消息是不是「文件在后面，请自己去取」。"""
    c = (ctype or "").lower()
    if RCS_CTYPE in c:
        return True
    return "<file-info" in (body or "")[:600]


def _tag(body, name):
    m = re.search(r"<%s[^>]*>(.*?)</%s>" % (name, name), body or "", re.S)
    return (m.group(1).strip() if m else "")


def parse(body):
    """读出文件信息。命名空间前缀一概不管，只取要用的几个。"""
    m = re.search(r"<data[^>]*\burl=\"([^\"]+)\"", body or "")
    if not m:
        return None
    url = m.group(1).replace("&amp;", "&")
    mu = re.search(r'\buntil="([^"]+)"', body or "")
    return {
        "url": url,
        "until": (mu.group(1) if mu else ""),
        "name": _tag(body, "file-name") or "file",
        "ctype": (_tag(body, "content-type") or "").split(";")[0].strip().lower(),
        "size": _tag(body, "file-size"),
        "playing": _tag(body, "playing-length"),
    }


def build(name="file", ctype="application/octet-stream", url="", size=0,
          until="", playing=0):
    """拼一条 RCS 文件消息：只写「文件叫什么、多大、在哪」。

    字节不在这条消息里——收件终端拿着 url 自己去取。

    格式是照 linphone 真正发出来的那份抄的（2026-12-07 从库里捞的原件）：
    根元素是 <file>、file-info 带 type="file"、语音还要 am:playing-length。
    早先写成 <file-transfer> 时终端根本不认，直接当未知类型丢了。
    """
    def esc(x):
        return (str(x or "").replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))

    c = str(ctype or "application/octet-stream")
    voice = c.lower().startswith("audio/")
    if voice and "voice-recording" not in c:
        c = c + ";voice-recording=yes"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<file xmlns="urn:gsma:params:xml:ns:rcs:rcs:fthttp"'
        ' xmlns:am="urn:gsma:params:xml:ns:rcs:rcs:rram">',
        '<file-info type="file">',
        "<file-size>%d</file-size>" % int(size or 0),
        "<file-name>%s</file-name>" % esc(name),
        "<content-type>%s</content-type>" % esc(c),
    ]
    if voice and int(playing or 0) > 0:
        lines.append("<am:playing-length>%d</am:playing-length>" % int(playing))
    lines.append('<data url="%s" until="%s"/>' % (esc(url), esc(until)))
    lines.append("</file-info>")
    lines.append("</file>")
    return "\n".join(lines) + "\n"


def _public_url(url):
    """只放行 https + 公网地址。内网、回环、链路本地一律拒。

    这是整条链路上唯一真正危险的地方：不校验，任何能给这个号发消息的人
    都能让服务器去打自己的管理接口。
    """
    try:
        u = urllib.parse.urlsplit(url)
    except Exception:
        return False, "地址解析不了"
    if u.scheme != "https":
        return False, "只收 https"
    host = u.hostname or ""
    if not host:
        return False, "没有主机名"
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        return False, "解析不了 %s" % str(e)[:40]
    for fam, _, _, _, sockaddr in infos:
        ip = sockaddr[0]
        try:
            a = ipaddress.ip_address(ip)
        except Exception:
            return False, "地址不合法"
        if (a.is_private or a.is_loopback or a.is_link_local
                or a.is_reserved or a.is_multicast or a.is_unspecified):
            return False, "不允许访问 %s" % ip
    return True, ""


def fetch(url, limit=MAX_BYTES):
    """下载。带大小上限，边读边数，超了就断。"""
    ok, why = _public_url(url)
    if not ok:
        return None, why
    req = urllib.request.Request(url, headers={"User-Agent": "darling/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            buf = bytearray()
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > limit:
                    return None, "文件超过 %d MB" % (limit // 1048576)
            return bytes(buf), ""
    except Exception as e:
        return None, str(e)[:80]


def to_wav(raw):
    """任意能解的音频 -> 8k 单声道 16bit wav。给 whisper 用。

    容器里没有系统 ffmpeg，带了一份静态的放在 app/bin，
    跟着 bind mount 走，重启不丢，两个实例共用。
    """
    if not os.path.exists(FFMPEG):
        return None, "没有转码工具"
    src = dst = ""
    try:
        fd, src = tempfile.mkstemp(suffix=".bin")
        os.write(fd, raw)
        os.close(fd)
        fd, dst = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        r = subprocess.run(
            [FFMPEG, "-nostdin", "-y", "-i", src,
             "-t", str(MAX_SECONDS), "-ac", "1", "-ar", "8000",
             "-f", "wav", dst],
            capture_output=True, timeout=60)
        if r.returncode != 0 or not os.path.getsize(dst):
            return None, (r.stderr or b"")[-120:].decode("utf-8", "replace")
        with open(dst, "rb") as f:
            return f.read(), ""
    except Exception as e:
        return None, str(e)[:80]
    finally:
        for p in (src, dst):
            try:
                if p:
                    os.remove(p)
            except Exception:
                pass


def kind_of(info):
    """audio / image / other。以 content-type 为主，扩展名兜底。"""
    c = (info.get("ctype") or "").lower()
    n = (info.get("name") or "").lower()
    if c.startswith("audio/") or re.search(r"\.(mka|ogg|opus|amr|mp3|m4a|wav|aac)$", n):
        return "audio"
    if c.startswith("image/") or re.search(r"\.(jpg|jpeg|png|gif|webp|heic|bmp)$", n):
        return "image"
    return "other"


def save(raw, name="", sub="inbox"):
    """落地。文件名一律自己生成，绝不用对方给的名字。

    对方给的可以是 ../../etc/passwd，照用就是路径穿越。
    """
    d = os.path.join(os.environ.get("VOICE_DATA_DIR", ""), sub)
    if not d:
        return ""
    try:
        # 目录没建过就直接返回空串，上层只能念"没看清"——2026-12-10 真机踩到：
        # 1002 发来一张图，日志里"图片存到 "后面空空，图根本没落盘。
        os.makedirs(d, exist_ok=True)
    except Exception:
        return ""
    if not os.path.isdir(d):
        return ""
    ext = os.path.splitext(name or "")[1].lower()
    if not re.match(r"^\.[a-z0-9]{1,5}$", ext):
        ext = ".bin"
    import time as _t
    fn = "rcs-%s%s" % (_t.strftime("%Y%m%d-%H%M%S"), ext)
    p = os.path.join(d, fn)
    try:
        with open(p, "wb") as f:
            f.write(raw)
        return p
    except Exception:
        return ""
