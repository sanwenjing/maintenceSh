"""TTS 兜底提示音：提前用当前 TTS 服务合好、落盘，合成不出来时改放这几句。

背景（2026-12-16）：远端 TTS 一挂或超时，say() 只能把这一句跳过，对方听到的是
干等。这里存几段固定话术的音频——不是人工录音，是运行时用同一路 TTS、同一把
嗓音合成出来的，所以镜像里不带音频文件：
  * 启动时（后台线程）合成一遍，存 <data>/tts_fallback/<key>.wav；
  * 之后每次正常合成成功，顺手看一眼齐不齐，缺了就后台补做；
  * 文案 / TTS 地址 / 音色一换（指纹对不上），自动重新合成；
  * 合成失败就留着上一版文件，不抛异常；从来没有过的才空着。
"""
import hashlib
import json
import os
import threading
import time

import voice_core as vc

RATE = 8000
_lock = threading.Lock()
_busy = False
_ready = set()          # (name, data_dir)：已确认齐了的，别每次都翻磁盘


def _texts(name):
    name = (name or "小丽").strip()
    return {
        "open": "您好，我是%s。您说。" % name,
        "busy": "我这边有点卡，您稍等一下。",
        "bye": "我这边出了点小状况，先挂啦，回头再说。",
    }


def _dir(data_dir):
    return os.path.join(data_dir, "tts_fallback")


def _fp(text):
    """文案 + TTS 地址 + 音色 的指纹：任一项变了就重合成。"""
    raw = "|".join([text, vc.TTS_URL or "",
                    getattr(vc, "TTS_REMOTE_MODEL", "") or "",
                    getattr(vc, "TTS_REMOTE_VOICE", "") or "",
                    str(RATE)])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _meta(d):
    try:
        with open(os.path.join(d, "meta.json"), "r") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_meta(d, meta):
    p = os.path.join(d, "meta.json")
    tmp = p + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        pass


def missing(name, data_dir):
    """还差哪些 key（文件不在，或指纹对不上）。"""
    texts = _texts(name)
    d = _dir(data_dir)
    meta = _meta(d)
    out = []
    for k, t in texts.items():
        if meta.get(k, {}).get("fp") != _fp(t) or not os.path.exists(os.path.join(d, k + ".wav")):
            out.append(k)
    return out


def ensure(name, data_dir):
    """把缺的合成出来。失败就留旧文件，不抛异常。返回还缺的 key 列表。"""
    global _busy
    with _lock:
        if _busy:
            return []
        _busy = True
    try:
        texts = _texts(name)
        d = _dir(data_dir)
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        meta = _meta(d)
        for k, t in texts.items():
            fp = _fp(t)
            p = os.path.join(d, k + ".wav")
            if meta.get(k, {}).get("fp") == fp and os.path.exists(p):
                continue
            try:
                wav = vc.synthesize(t, rate=RATE)
                pcm, _ = vc.pcm_of_wav(wav) if wav else (b"", None)
                if not pcm:
                    raise RuntimeError("合成结果为空")
                tmp = p + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(wav)
                os.replace(tmp, p)
                meta[k] = {"fp": fp, "text": t, "at": int(time.time()), "bytes": len(pcm)}
                _save_meta(d, meta)
                print("[voice] TTS 兜底音已生成：%s（%d 字节）「%s」" % (k, len(pcm), t), flush=True)
            except Exception as e:
                print("[voice] TTS 兜底音生成失败：%s（%s）" % (k, str(e)[:60]), flush=True)
        left = missing(name, data_dir)
        if not left:
            _ready.add((name, data_dir))
        return left
    finally:
        with _lock:
            _busy = False


def heal_async(name, data_dir):
    """每次正常合成成功后顺手调一下：齐了直接返回，缺了后台补做。"""
    try:
        if (name, data_dir) in _ready:
            return
        if not missing(name, data_dir):
            _ready.add((name, data_dir))
            return
        if _busy:
            return
        threading.Thread(target=ensure, args=(name, data_dir), daemon=True).start()
    except Exception:
        pass


def get(data_dir, key):
    """取一段兜底音的 pcm（16bit 单声道 8k）；没有就返回 b""。"""
    try:
        with open(os.path.join(_dir(data_dir), key + ".wav"), "rb") as f:
            wav = f.read()
        pcm, _ = vc.pcm_of_wav(wav)
        return pcm or b""
    except Exception:
        return b""