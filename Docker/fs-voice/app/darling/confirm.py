"""回执确认：电话里记下的事，挂机后发一条底稿短信。

主人不回 = 默认照办（只限低风险：记事、提醒、传话）。
要动到别人的事（通知张三、发短信、取消、付款），必须回「对」才办，不回就停在原地。
"""
import json
import os
import re
import time

# 会动到别人、或者撤不回来的事：不许沉默默认
HIGH_RISK = re.compile(
    r"转告|告诉|通知|联系|打电话|打给|发短信|发消息|删|取消|退订|退款|付款|转账|下单|买|订|预约|约好|汇款")
OBJ = re.compile(r"^(不对|错了|不是|错|改|取消|别|不要|重新)")
YES = re.compile(r"^(对|是|嗯|没错|可以|确认|就这样|正确|好|行|收到|ok|OK)")
CID_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z])[\s\-]?(\d{1,3})(?![0-9])")
REVISE = re.compile(r"^(?:改成|改为|应该是|是|不是.{0,6}是)")

DEFAULT_WAIT_MIN = 30


def _now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def load(path):
    recs = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    recs.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return recs


def save(path, recs):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def need_confirm(text):
    """记了事就发一条。不按轻重缓急挑：短信就是兜底的那张回执。

    用户原话：「不要搞什么高风险、低风险，短信就是一个保险，不就是个兜底？
    有问题我就回，没问题就不回。」
    """
    return "low" if (text or "").strip() else ""


def _looks_reply(body):
    """这句像不像在回执那条短信（对/不对/改…）。

    「上海天气」这种普通问话不算，别被回执拦走，交回短信脑子照常答。
    """
    b = (body or "").strip()
    if OBJ.match(b):
        return True
    return bool(YES.match(b)) and len(b) <= 12


def _brief(rec, n=20):
    """多条待确认时给人看的一条摘要：编号 + 时间 + 事由 + 日期。"""
    text = str(rec.get("text") or "").strip()
    if len(text) > n:
        text = text[:n] + "…"
    due = str(rec.get("due") or "").strip()
    if due:
        text = "%s %s" % (due, text)
    day = str(rec.get("created") or "")[5:10]
    return "%s「%s」%s" % (rec.get("cid"), text, ("（%s）" % day) if day else "")


def open_rec(path, person, task_id, text, risk=None, wait_min=None, voice="", due=""):
    """开一条回执。同一件事只开一次。due 是给人看的时间（如「今天11:06」），可空。"""
    recs = load(path)
    for r in recs:
        if r.get("task_id") == task_id and r.get("state") in ("draft", "sent", "awaiting", "asking"):
            return None
    risk = risk or need_confirm(text)
    if not risk:
        return None
    n = 0
    for r in recs:
        m = re.match(r"^[A-Za-z](\d+)$", str(r.get("cid") or ""))
        if m:
            n = max(n, int(m.group(1)))
    rec = {
        "cid": "A%d" % (n + 1),
        "person": str(person or ""),
        "task_id": task_id,
        "text": (text or "").strip(),
        "risk": risk,
        "state": "draft",
        "created": _now_str(),
        "sent_at": 0,
        "deadline": 0,
        "defer_until": 0,
        "wait_min": int(wait_min or DEFAULT_WAIT_MIN),
        "note": "",
        "voice": voice or "",
        "due": str(due or "").strip(),
    }
    recs.append(rec)
    save(path, recs)
    return rec


def render(rec):
    """一条短信说完，70 字以内。"""
    body = rec.get("text") or ""
    if len(body) > 40:
        body = body[:40] + "…"
    due = str(rec.get("due") or "").strip()
    if due:
        body = "%s，%s" % (due, body)
    cid = rec.get("cid")
    return "%s记下：%s。[%s] 回「不对」我改，不回就按这个办。" % (
        rec.get("voice") or "我", body, cid)


def pending_for(path, person=None):
    out = []
    for r in load(path):
        if r.get("state") not in ("draft", "sent", "awaiting", "asking"):
            continue
        if person and str(r.get("person")) != str(person):
            continue
        out.append(r)
    return out


def tick(path, send, now=None, quiet=False, quiet_until=None):
    """发底稿 / 到点默认生效。返回事件列表，交给外层去更新任务。"""
    now = now or time.time()
    recs = load(path)
    dirty = False
    events = []
    for r in recs:
        st = r.get("state")
        if st == "draft":
            if quiet:
                r["defer_until"] = quiet_until or 0
                dirty = True
                continue
            if r.get("defer_until") and now < r.get("defer_until"):
                continue
            ok = False
            try:
                ok = bool(send(r.get("person"), render(r)))
            except Exception as e:
                r["note"] = "send error: %s" % str(e)[:80]
            if ok:
                r["sent_at"] = now
                r["state"] = "sent"
                r["deadline"] = now + int(r.get("wait_min") or DEFAULT_WAIT_MIN) * 60
                events.append({"type": "sent", "rec": r})
            else:
                r["defer_until"] = now + 600          # 十分钟后再试，别每秒撞一次
                r["note"] = r.get("note") or "send failed"
            dirty = True
        elif st == "sent" and r.get("deadline") and now > r.get("deadline"):
            r["state"] = "defaulted"
            dirty = True
            events.append({"type": "defaulted", "rec": r})
        elif st == "asking" and r.get("deadline") and now > r.get("deadline"):
            # 他说了「不对」却没再说改成什么：问过、等了半小时还没下文，就收掉。
            # 不能永远挂在 asking：否则以后每来一条新回执，他名下就同时有两条「在等确认」。
            r["state"] = "expired"
            dirty = True
            events.append({"type": "expired", "rec": r})
    if dirty:
        save(path, recs)
    return events


def handle_reply(path, person, body):
    """回信是不是在回某条底稿。是就处理，返回 (kind, reply, task_update)；不是返回 None。"""
    body = (body or "").strip()
    if not body:
        return None
    recs = load(path)
    ids = {str(r.get("cid") or "").upper(): r for r in recs}
    target = None
    m = None
    for mm in CID_RE.finditer(body):
        cand = (mm.group(1) + mm.group(2)).upper()
        if cand in ids:
            target, m = ids[cand], mm
            break
    if target is None:
        live = [r for r in recs if str(r.get("person")) == str(person)
                and r.get("state") in ("sent", "awaiting", "asking")]
        if len(live) > 1:
            if not _looks_reply(body):
                return None          # 不是回执的回话（「上海天气」），交回短信脑子
            live.sort(key=lambda r: r.get("sent_at") or 0)
            tail = live[-3:]
            desc = "；".join(_brief(r) for r in tail)
            head = "你有 %d 条在等确认%s：" % (
                len(live), "（只列最近 3 条）" if len(live) > 3 else "")
            return ("which", "%s%s。回「%s 不对」告诉我是哪条。" % (
                head, desc, tail[-1].get("cid")), None)
        if live:
            target = live[-1]
        else:
            return None
    # 已经收尾的不再改
    if target.get("state") in ("confirmed", "defaulted", "objected", "expired"):
        if m:
            return ("closed", "这条已经定了：%s" % target.get("text", "")[:40], None)
        return None

    rest = body
    if m:
        rest = (body[:m.start()] + body[m.end():]).strip(" ，,。:：")
    rest = re.sub(r"(?<![A-Za-z0-9])T\d{1,4}(?![0-9])", "", rest).strip(" ，,。:：")

    if OBJ.match(rest):
        new_text = REVISE.sub("", rest).strip(" ，,。:：")
        new_text = re.sub(r"^不对[，,\s]*", "", new_text).strip(" ，,。:：")
        if len(new_text) < 2:
            target["state"] = "asking"
            target["deadline"] = time.time() + 1800
            save(path, recs)
            return ("ask", "哪儿不对？回我一句就成，比如「三点不是九点」。", None)
        old_text = str(target.get("text") or "")
        merged = old_text if new_text in old_text else (
            "%s（改：%s）" % (old_text, new_text) if old_text else new_text)
        target["state"] = "confirmed"
        target["note"] = "修改：%s" % new_text
        save(path, recs)
        return ("revised", "改了：%s。[%s]" % (new_text, target.get("cid")),
                {"task_id": target.get("task_id"), "fields": {"text": merged,
                                                             "confirm": "revised",
                                                             "confirmed_at": _now_str()}})

    if YES.match(rest):
        target["state"] = "confirmed"
        save(path, recs)
        return ("confirmed", "好，就按这个办。[%s]" % target.get("cid"),
                {"task_id": target.get("task_id"), "fields": {"confirm": "yes",
                                                             "confirmed_at": _now_str()}})
    return None
