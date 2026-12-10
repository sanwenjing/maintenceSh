# -*- coding: utf-8 -*-
"""看图 —— 接一个 OpenAI 兼容的多模态接口（可选能力）。

设计上就是"配了就开，不配等于没有"：
  * 配置在 `data/vision_cfg.json`（可用 VOICE_VISION_CFG 指到别处），
    形如 {"url": "http://192.168.31.33:9200/v1", "model": "qwen2.5-vl-7b", "prompt": "...", "timeout": 20}
  * url 或 model 任一为空 → available() 返回 False，describe() 返回空串，
    调用方走原来那句「图我收到了，看图这本事还没接上」，功能一点不受影响。
  * 只看、不进对话上下文，返回一句干净的中文描述给上层去念。

放在这个文件里的理由：视觉模型是可插拔的外部服务，跟语音链路没有耦合，
哪天机器带得动了，改一个 json 就能开，不用重做镜像。
"""
import base64
import io
import json
import os
import urllib.request

CFG = os.environ.get("VOICE_VISION_CFG", "/opt/voice/data/vision_cfg.json")

_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".heic": "image/heic", ".tif": "image/tiff", ".tiff": "image/tiff",
}

# 别让模型自由发挥："说图里没有的东西"比"没看懂"更糟
_DEFAULT_ASK = ("用一句话客观描述这张图片的主要内容，不超过四十个字。"
                "只说你确实看到的，看不清就说看不清，不要猜。")


def cfg():
    """配置优先，没配就跟主模型走：它现在自己能看图，不用再单开一个视觉服务。"""
    c = {}
    try:
        with open(CFG, encoding="utf-8") as f:
            c = json.load(f) or {}
    except Exception:
        c = {}
    if not str(c.get("url") or "").strip():
        u = str(os.environ.get("VOICE_LLM_URL") or "").strip()
        if u.endswith("/chat/completions"):
            u = u[:-len("/chat/completions")]
        c["url"] = u
    if not str(c.get("model") or "").strip():
        c["model"] = str(os.environ.get("VOICE_LLM_MODEL") or "").strip()
    if not str(c.get("key") or "").strip():
        c["key"] = str(os.environ.get("VOICE_LLM_KEY") or "").strip()
    return c


_PNG = None
_PROBED = [None, 0.0]      # 结论, 什么时候探的


def _tiny_png():
    """手搓一张 32x32 纯红图，不用任何图像库：探活只要它认得出颜色就够了。"""
    import struct
    import zlib
    w = h = 32
    raw = b"".join(b"\x00" + bytes((220, 20, 20)) * w for _ in range(h))

    def chunk(t, d):
        c = t + d
        return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def probe(force=False):
    """这个模型到底收不收图。探过就记住，失败两分钟内不重复探。"""
    import time as _t
    ok, at = _PROBED
    if ok is not None and not force and (_t.time() - at) < 120:
        return ok
    global _PNG
    c = cfg()
    url = str(c.get("url") or "").strip().rstrip("/")
    model = str(c.get("model") or "").strip()
    if not (url and model):
        _PROBED[:] = [False, _t.time()]
        return False
    if _PNG is None:
        _PNG = _tiny_png()
    b64 = base64.b64encode(_PNG).decode()
    body = {"model": model, "max_tokens": 16, "temperature": 0,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "这张图是什么颜色？只答一个词。"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}]}]}
    headers = {"Content-Type": "application/json"}
    if c.get("key"):
        headers["Authorization"] = "Bearer " + str(c["key"])
    endpoint = url if url.endswith("/chat/completions") else url + "/chat/completions"
    good = False
    try:
        req = urllib.request.Request(endpoint, data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=25) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        txt = (d.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        good = bool(str(txt).strip())
        print("[voice] [vision] 自检：%s" % ("能看图（%s）" % str(txt)[:20] if good else "回了空"),
              flush=True)
    except Exception as e:
        print("[voice] [vision] 自检失败：%s" % e, flush=True)
    _PROBED[:] = [good, _t.time()]
    return good


def available():
    """配置齐、而且自检过收图——两样都真，才算能看。"""
    c = cfg()
    if not (str(c.get("url") or "").strip() and str(c.get("model") or "").strip()):
        return False
    return probe()


def data_url(path):
    """把一张图变成模型能直接收的 data URL。"""
    try:
        raw = io.open(path, "rb").read()
    except Exception:
        return ""
    mime = "image/png"
    try:
        if raw[:3] == b"\xff\xd8\xff":
            mime = "image/jpeg"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            mime = "image/webp"
        elif raw[:4] == b"GIF8":
            mime = "image/gif"
    except Exception:
        pass
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())


def describe(path, question="", max_tokens=0):
    """图片 -> 一句中文描述。没配、读不到、调不通都返回空串，绝不抛异常给上层。"""
    c = cfg()
    url = str(c.get("url") or "").strip().rstrip("/")
    model = str(c.get("model") or "").strip()
    if not (url and model):
        return ""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception as e:
        print("[voice] [vision] 读图失败：", e, flush=True)
        return ""
    limit = int(c.get("max_bytes") or 8 * 1024 * 1024)
    if len(raw) > limit:
        print("[voice] [vision] 图太大，跳过：%d 字节" % len(raw), flush=True)
        return ""

    mime = _MIME.get(os.path.splitext(path)[1].lower(), "image/jpeg")
    b64 = base64.b64encode(raw).decode()
    body = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": question or c.get("prompt") or _DEFAULT_ASK},
                {"type": "image_url",
                 "image_url": {"url": "data:%s;base64,%s" % (mime, b64)}},
            ],
        }],
        "max_tokens": int(max_tokens or c.get("max_tokens") or 120),
        "temperature": 0,
    }
    headers = {"Content-Type": "application/json"}
    key = str(c.get("key") or "").strip()
    if key:
        headers["Authorization"] = "Bearer " + key
    endpoint = url if url.endswith("/chat/completions") else url + "/chat/completions"

    try:
        req = urllib.request.Request(endpoint, data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=float(c.get("timeout") or 20)) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        txt = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        if isinstance(txt, list):  # 有些实现会回分段内容
            txt = "".join(p.get("text", "") for p in txt if isinstance(p, dict))
        return (txt or "").strip()
    except Exception as e:
        print("[voice] [vision] 调用失败：%s" % e, flush=True)
        return ""
