"""发出去的消息：留一份台账，能查、能去重。

只管记录，不管发送——发送在 sip_bot 里（SIP MESSAGE 走机器人自己的账号）。
为什么要台账：调用方传了 ref 就得能去重（同一件事别发两遍），
出问题要能查「这条到底发出去了没有、状态码多少」。
"""
import json
import os
import time
import uuid

from . import store

FILE = "messages.jsonl"
KEEP = 500


def _path():
    try:
        return store.path(FILE)
    except Exception:
        return os.path.join(os.environ.get("VOICE_DATA", "/opt/voice/data"), FILE)


def new_id():
    return "m_" + uuid.uuid4().hex[:8]


def save(rec):
    try:
        with open(_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[outbox] 写失败：", e, flush=True)
    _trim()
    return rec


def _trim():
    try:
        p = _path()
        with open(p, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > KEEP:
            with open(p, "w", encoding="utf-8") as f:
                f.writelines(lines[-KEEP:])
    except Exception:
        pass


def all_rows():
    out = []
    try:
        with open(_path(), encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        out.append(json.loads(ln))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return out


def get(mid):
    mid = str(mid or "")
    for r in reversed(all_rows()):
        if r.get("message_id") == mid:
            return r
    return None


def by_ref(ref, within=86400):
    ref = str(ref or "")
    if not ref:
        return None
    now = time.time()
    for r in reversed(all_rows()):
        if r.get("ref") == ref:
            if now - float(r.get("ts") or 0) <= within:
                return r
            return None
    return None


def count_recent(peer="", within=3600):
    now = time.time()
    peer = str(peer or "")
    n = 0
    for r in all_rows():
        if peer and str(r.get("to")) != peer:
            continue
        if now - float(r.get("ts") or 0) < within:
            n += 1
    return n


def count_same(peer="", key="", within=60):
    """同一人、同一段内容、短时间内发了几次。用来抓机械循环，不是限流。"""
    now = time.time()
    key = str(key or "")
    if not key:
        return 0
    n = 0
    for r in all_rows():
        if peer and str(r.get("to")) != peer:
            continue
        if now - float(r.get("ts") or 0) > within:
            continue
        if key in (str(r.get("text") or ""), str(r.get("url") or "")):
            n += 1
    return n


def count_total(within=3600):
    now = time.time()
    return sum(1 for r in all_rows() if now - float(r.get("ts") or 0) < within)


def recent(limit=50):
    return all_rows()[-int(limit):]
