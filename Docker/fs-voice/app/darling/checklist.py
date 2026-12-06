"""问题清单与工单。

订餐厅不是任务，是一张"缺几个槽"的问题清单；补齐才允许落成任务。
工单带 cursor，电话断了能接着问。
"""
import re
import time

from . import store

TEMPLATES = {
    "restaurant_booking": {
        "name": "订餐厅",
        "slots": [
            {"key": "people", "label": "人数", "required": True, "ask": "这次几位一起？"},
            {"key": "when", "label": "时间", "required": True, "ask": "定在哪天几点？"},
            {"key": "place", "label": "地点", "required": True, "ask": "想在哪个区域，还是去常去的那家？"},
            {"key": "budget", "label": "人均预算", "required": False, "ask": "人均预算大概多少？"},
            {"key": "diet", "label": "忌口", "required": False, "ask": "有没有忌口的？"},
        ],
    },
    "meeting": {
        "name": "约人见面",
        "slots": [
            {"key": "who", "label": "见谁", "required": True, "ask": "要见哪位？"},
            {"key": "when", "label": "时间", "required": True, "ask": "定在哪天几点？"},
            {"key": "where", "label": "地点", "required": False, "ask": "在哪儿见？"},
        ],
    },
}

CN_NUM = {"零": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn2int(s):
    s = s.strip()
    if s.isdigit():
        return int(s)
    if not s:
        return None
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + CN_NUM.get(s[1:], 0)
    if "十" in s:
        a, _, b = s.partition("十")
        return CN_NUM.get(a, 0) * 10 + (CN_NUM.get(b, 0) if b else 0)
    v = 0
    for ch in s:
        v = v * 10 + CN_NUM.get(ch, 0)
    return v or None


def parse_slot(key, text):
    """把一句口语抽成槽值。抽不出来返回 None，由对话换个问法再问一次。"""
    t = (text or "").strip()
    if not t:
        return None
    if key == "people":
        m = re.search(r"([0-9一二两三四五六七八九十]{1,3})\s*(位|个|人|口)", t)
        if m:
            n = _cn2int(m.group(1))
            return ("%d 位" % n) if n else None
        n = _cn2int(t)
        return ("%d 位" % n) if n else None
    if key == "when":
        m = re.search(r"(今天|明天|后天|大后天|周[一二三四五六日天]|星期[一二三四五六日天]|下?周[一二三四五六日天])", t)
        d = m.group(1) if m else ""
        hm = re.search(r"([0-9一二两三四五六七八九十]{1,3})\s*[点:：]\s*([0-9一二两三四五六七八九十]{0,3})", t)
        h = _cn2int(hm.group(1)) if hm else None
        mi = _cn2int(hm.group(2)) if hm and hm.group(2) else 0
        noon = ""
        if re.search(r"晚|夜", t):
            noon = "晚"
        elif re.search(r"中午", t):
            noon = "中午"
        elif re.search(r"早|上午", t):
            noon = "上午"
        elif re.search(r"下午", t):
            noon = "下午"
        if h is not None:
            if noon in ("晚", "下午") and h < 12:
                h += 12
        if d or h is not None:
            parts = []
            if d:
                parts.append(d)
            if h is not None:
                # 18 点已经说明是晚上了，别念成"晚上 18 点"
                pre = noon if (h < 12 and noon in ("上午", "中午", "下午")) else ""
                parts.append("%s%d点%s" % (pre, h, ("%02d" % mi) if mi else ""))
            elif noon:
                parts.append(noon)
            return "".join(parts) or None
        if re.search(r"中午|晚上|早上|下午|上午", t):
            return re.search(r"中午|晚上|早上|下午|上午", t).group(0)
        return None
    if key in ("budget",):
        m = re.search(r"([0-9０-９一二两三四五六七八九十百千]{1,6})\s*(元|块|左右|以内)?", t)
        if m:
            raw = m.group(1)
            n = None
            if raw.isdigit():
                n = int(raw)
            else:
                try:
                    n = int(str(raw).translate(str.maketrans("一二三四五六七八九", "123456789")))
                except Exception:
                    n = None
            if n:
                return "人均 %d" % n
        return t if len(t) <= 20 else None
    if key in ("place", "where", "who"):
        return t[:40] if len(t) >= 1 else None
    if key == "diet":
        if re.search(r"没有|都行|随便|不用", t):
            return "无"
        return t[:30]
    return t[:40]


def template(tid):
    return TEMPLATES.get(tid)


def build_ticket(ttype, intent, requester=None, target=None, slots=None):
    tpl = TEMPLATES.get(ttype) or {}
    items = []
    if slots:
        for i, s in enumerate(slots, 1):
            items.append({"seq": i, "key": s.get("key"), "q": s.get("label") or s.get("q"),
                          "ask": s.get("ask") or "", "required": s.get("required", True),
                          "answer": s.get("answer"), "state": "pending" if not s.get("answer") else "done"})
    elif tpl:
        for i, s in enumerate(tpl["slots"], 1):
            items.append({"seq": i, "key": s["key"], "q": s["label"], "ask": s.get("ask", ""),
                          "required": s.get("required", True), "answer": None, "state": "pending"})
    tk = {
        "id": next_id(),
        "type": ttype,
        "intent": intent,
        "created_at": store.now_iso(),
        "requester": requester or {},
        "target": target or {},
        "items": items,
        "cursor": {"last_asked_seq": 0, "attempts": 0, "last_attempt_at": ""},
        "state": "open",
        "chain": [],
    }
    return tk


def next_id():
    """扫一遍工单目录取最大号：index.jsonl 只是流水，不能当计数器。"""
    import os
    mx = 0
    try:
        for n in os.listdir(store.path("tickets")):
            m = re.match(r"T(\d+)\.json$", n)
            if m:
                mx = max(mx, int(m.group(1)))
    except Exception:
        pass
    return "T%03d" % (mx + 1)


def save(tk):
    store.write_json("tickets/%s.json" % tk["id"], tk)
    return tk


def load(tid):
    return store.read_json("tickets/%s.json" % tid, {}) or None


def open_for(pid):
    """这个人名下还没办完的工单，按时间取最早的一单。"""
    d = store.path("tickets")
    try:
        import os
        names = sorted(os.listdir(d))
    except Exception:
        return None
    for n in names:
        if not n.endswith(".json"):
            continue
        tk = store.read_json("tickets/%s" % n, {})
        if not tk or tk.get("state") in ("done", "cancelled"):
            continue
        if (tk.get("target") or {}).get("id") == pid:
            return tk
    return None


def pending_items(tk):
    return [i for i in tk.get("items", []) if i.get("state") == "pending"]


def next_item(tk):
    for i in tk.get("items", []):
        if i.get("state") == "pending":
            return i
    return None


def answer(tk, seq, value):
    for i in tk.get("items", []):
        if i.get("seq") == seq:
            i["answer"] = value
            i["state"] = "done" if value not in (None, "", "unknown") else "unknown"
            tk["cursor"]["last_asked_seq"] = seq
            tk["cursor"]["attempts"] = 0
            tk["cursor"]["last_attempt_at"] = store.now_iso()
            save(tk)
            return i
    return None


def mark_unknown(tk, seq):
    return answer(tk, seq, None)


def is_complete(tk):
    for i in tk.get("items", []):
        if i.get("required", True) and i.get("state") == "pending":
            return False
    return True


def summary(tk):
    """念给人听的版本：只念必填且已有答案的。"""
    parts = []
    for i in tk.get("items", []):
        if i.get("state") == "done" and i.get("answer"):
            parts.append("%s %s" % (i.get("q"), i.get("answer")))
    return "，".join(parts)


def close(tk, state="done"):
    tk["state"] = state
    tk["closed_at"] = store.now_iso()
    save(tk)
    store.append_jsonl("tickets/index.jsonl", {"id": tk["id"], "at": tk.get("closed_at"),
                                               "state": state, "intent": tk.get("intent")})
    return tk
