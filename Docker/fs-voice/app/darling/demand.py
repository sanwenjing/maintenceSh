"""它自己知道自己不会什么。

技能是装进去的，自学得先知道"哪块空着"。这里就干一件事：
把**没被任何技能接住的问句**记下来，按频次排队；攒够了，自学线程自己去学。

为什么不让模型判断"这个该学"：判断"该不该学"很便宜，判断"学什么、去哪学"
才是它该干的。把问句记下来是记账，不是替它思考。
"""
import json
import re
import time

from . import skills, store

FILE = "skills/_miss.jsonl"
DONE = "skills/_learned.jsonl"

# 剥掉口水词，剩下的才是"缺的那块能力"
FILLER = ("帮我", "帮忙", "查一下", "查查", "查一查", "看一下", "请问", "麻烦",
          "能不能", "可不可以", "可以", "多少", "怎么样", "怎么", "什么", "现在",
          "今天", "明天", "我想", "我要", "我想知道", "一下", "给我", "我的", "你的")


def _clean(text):
    t = str(text or "").strip()
    t = re.sub(r"[。！？，、,.!?~～\s]+", "", t)
    for f in FILLER:
        t = t.replace(f, "")
    return t


def note(text, peer="", channel="call"):
    """记一条"没接住"的问句。同一句 10 分钟内只记一次。"""
    t = str(text or "").strip()
    if len(t) < 4:
        return
    try:
        rows = store.read_jsonl(FILE, limit=50) or []
    except Exception:
        rows = []
    now = time.time()
    for r in rows[-30:]:
        if r.get("text") == t and now - float(r.get("ts") or 0) < 45:
            return
    try:
        store.append_jsonl(FILE, {"at": store.now_str(), "ts": now, "text": t[:120],
                                  "peer": str(peer or ""), "channel": channel})
    except Exception as e:
        print("[demand] 记不进去：", e, flush=True)


def covered(need):
    """已经有技能能接就不缺。"""
    try:
        return bool(skills.match(need))
    except Exception:
        return False


def top(n=5, days=14):
    """按主题归并，算次数。"""
    cut = time.time() - days * 86400
    rows = []
    try:
        rows = store.read_jsonl(FILE, limit=4000) or []
    except Exception:
        pass
    bag = {}
    for r in rows:
        if float(r.get("ts") or 0) < cut:
            continue
        k = _clean(r.get("text"))
        if len(k) < 2:
            continue
        b = bag.setdefault(k, {"key": k, "n": 0, "last": "", "sample": ""})
        b["n"] += 1
        b["last"] = r.get("at") or b["last"]
        b["sample"] = b["sample"] or str(r.get("text") or "")
    out = sorted(bag.values(), key=lambda x: (-x["n"], x["last"]), reverse=False)
    return out[:n]


def learned():
    """真学会了的才算学会。判草稿、判失败的都不算，下次还得再试。"""
    ok = ("learned", "promoted")
    try:
        rows = store.read_jsonl(DONE, limit=500) or []
    except Exception:
        return set()
    return {str(r.get("key") or "") for r in rows
            if str(r.get("status") or "learned") in ok}


def pending(min_n=2, n=3, days=14):
    """够格去学的：出现够多次、没技能接、也没学过。"""
    did = learned()
    out = []
    for b in top(50, days):
        if b["n"] < min_n:
            continue
        if b["key"] in did:
            continue
        if covered(b["sample"]) or covered(b["key"]):
            continue
        out.append(b)
    return out[:n]


def mark(key, status="learned", why=""):
    try:
        store.append_jsonl(DONE, {"at": store.now_str(), "key": str(key or ""),
                                  "status": status, "why": str(why or "")[:200]})
    except Exception:
        pass
