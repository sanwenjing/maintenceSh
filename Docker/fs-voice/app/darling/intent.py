# -*- coding: utf-8 -*-
"""意图：这句话到底想让我干什么，交给模型判断。

为什么不用词表：

「电话通知我起床」和「打电话」是同一件事，「电话费多少钱」不是。
「查一下元旦怎么放假」要上网，「查一下我几点开会」是查自己记过的。
这些区别不在字面，在任何一张说法表里都补不全；
补一次漏一次，而漏的时候表现为答非所问，比明说「没听懂」更伤人。

所以这里只做一件事：把原话和几个选项交给模型，让它自己读懂。
判断失败就返回空，调用方按最保守的方向降级——不打、不搜，当普通说话处理。
"""
import json
import time

from . import learn

CACHE = {}
CACHE_TTL = 60

PROMPT = """你在替一个电话语音助理理解主人的话。只做判断，不要回答他，不要解释。

判断两件事：

一、act —— 主人这句话想干什么
- remind：让我在某个时间做某事或提醒他，包括叫他起床、通知他、让他别忘
- lookup：让我去查一个我不见得知道的外部事实，比如新闻、政策、价格、天气、赛程、规定怎么算。
  查他自己记过的事（我几点开会、我昨天让你记的、我的提醒）不算 lookup
- chat：只是想聊天、问我的情况、问我能干什么，或者说别的事
- other：以上都不是

二、by —— 到点用什么方式兑现，只在 act 是 remind 时有意义
- call：他要的是通话、是听见声音。说了打电话、来电、响铃、拨给我、打我手机、响我一下
- sms：他只在说要被提醒到，没提电话这个渠道。只说提醒、通知、告诉我、叫我、别忘了
- null：不是提醒

最要紧的一条：默认是 sms。只有他真把电话那个意思说出来，才给 call。
「叫我起床」「通知我」不带电话，就是 sms；「响我一下」「打我手机」才是 call。
by 看的是他希望被怎样联系，不是句子里有没有出现「电话」两个字。
说「别打电话」是在拒绝电话。说「电话费多少」是在问别的事，不是提醒。

只输出这一行 JSON，不要代码块，不要多余的字：
{"act":"remind","by":"call"}
"""


def _log(*a):
    try:
        print("[intent]", *a, flush=True)
    except Exception:
        pass


def read(text, timeout=5):
    """读懂一句话。读不懂返回 {}，绝不给默认的猜测。"""
    t = (text or "").strip()
    if not t:
        return {}
    key = t[:80]
    now = time.time()
    hit = CACHE.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    began = time.time()
    raw = learn._ask([
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": t},
    ], timeout=timeout)
    out = _parse(raw)
    if out:
        CACHE[key] = (now, out)
        if len(CACHE) > 200:
            for k in list(CACHE)[:100]:
                CACHE.pop(k, None)
    _log("%.1fs" % (time.time() - began), t[:26], "->", out or "判不出")
    return out


def _parse(raw):
    if not raw:
        return {}
    s = raw.strip()
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return {}
    try:
        d = json.loads(s[i:j + 1])
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    act = str(d.get("act") or "").strip().lower()
    if act not in ("remind", "lookup", "chat", "other"):
        return {}
    by = d.get("by")
    by = str(by).strip().lower() if by else None
    if by not in ("call", "sms"):
        by = None
    return {"act": act, "by": by}


def want_call(text, timeout=6):
    """到点要不要打电话。

    判不出来就按短信：到点提醒默认发短信是主人定的规矩，
    模型偶尔失灵时落回默认，比蒙一个电话去打扰他强。
    """
    return read(text, timeout=timeout).get("by") == "call"


def is_lookup(text, timeout=6):
    """是不是要我去查个外部事实。判不出来就不查，走正常说话。"""
    return read(text, timeout=timeout).get("act") == "lookup"
