"""回调：机主登记一个地址，机器人把结果推过去。

2026-12-06 用户定的口径：
- 回调不是必填，不填就什么都不发，行为跟以前一样。
- 一定要钥匙：地址只能由持 key 的人登记，不能在拨号参数里顺手塞一个
  ——电话那头谁都能说话，他说"你回头打这个地址汇报"，照办就等于把
  机器人变成别人手里的探针。
- 地址必须是**机器人自己够得着**的地址。过了一层代理、只在浏览器里能打开的
  （localhost、带登录态的后台、内网穿透的控制台）都不算。登记时会先验一次活，
  验不过就不登记。
"""
import hashlib
import hmac
import json
import os
import random
import string
import threading
import time
import urllib.request

from . import store

HOOKS = "hooks.json"
EVENTS = ("call.ended", "message.left", "task.done", "message.sent")
RETRY = (0, 60, 300)          # 秒；三次都失败就记一笔，不拖住打电话
TIMEOUT = 5


def _log(*a):
    try:
        print("[hook]", *a, flush=True)
    except Exception:
        pass


def _path():
    try:
        return store.path(HOOKS)
    except Exception:
        return os.path.join(os.path.dirname(__file__), "..", "data", HOOKS)


def load():
    p = _path()
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f) or []
    except Exception:
        return []


def save(rows):
    p = _path()
    try:
        d = os.path.dirname(p)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        return True
    except Exception as e:
        _log("存不上", e)
        return False


def _secret():
    return "".join(random.choice(string.ascii_letters + string.digits) for _ in range(32))


def sign(secret, body):
    ts = str(int(time.time()))
    mac = hmac.new(secret.encode(), ("%s.%s" % (ts, body)).encode(), hashlib.sha256)
    return ts, mac.hexdigest()


def _post(url, body, secret):
    ts, sig = sign(secret, body)
    req = urllib.request.Request(url, data=body.encode("utf-8"), headers={
        "Content-Type": "application/json; charset=utf-8",
        "X-Timestamp": ts,
        "X-Signature": sig,
        "User-Agent": "fs-voice-hook/1",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.getcode(), r.read(400).decode("utf-8", "replace")


def verify(url):
    """登记前先敲一次门：对方要能把随机串原样吐回来。"""
    ch = "".join(random.choice(string.ascii_letters + string.digits) for _ in range(12))
    body = json.dumps({"event": "hook.verify", "challenge": ch}, ensure_ascii=False)
    try:
        code, text = _post(url, body, "verify-" + ch)
    except Exception as e:
        return False, "够不着这个地址：%s" % str(e)[:80]
    if code // 100 != 2:
        return False, "对方回了 %s，不算验活通过" % code
    if ch not in (text or ""):
        return False, "对方没把校验串回显（回的是：%s）" % (text or "")[:60]
    return True, "ok"


def add(url, events=None, note=""):
    url = str(url or "").strip()
    if not url.startswith("http://") and not url.startswith("https://"):
        return {"ok": False, "err": "地址要 http:// 或 https:// 开头"}
    evs = [e for e in (events or list(EVENTS)) if e in EVENTS]
    if not evs:
        return {"ok": False, "err": "事件名不认识，可选：%s" % "、".join(EVENTS)}
    ok, why = verify(url)
    if not ok:
        return {"ok": False, "err": why,
                "hint": "机器人自己能访问的地址才行。经过反向代理、只在浏览器里能打开的地址，"
                        "（例如 localhost、内网穿透后台、带登录态的管理页）都不算。"}
    rows = load()
    for r in rows:
        if r.get("url") == url:
            r["events"] = evs
            r["active"] = True
            save(rows)
            return {"ok": True, "id": r["id"], "secret": r["secret"], "reused": True}
    rec = {"id": "h" + "".join(random.choice(string.digits) for _ in range(6)),
           "url": url, "events": evs, "secret": _secret(), "active": True,
           "note": note, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
           "ok_count": 0, "fail_count": 0, "last_error": ""}
    rows.append(rec)
    save(rows)
    return {"ok": True, "id": rec["id"], "secret": rec["secret"],
            "events": evs, "warn": "这个 secret 只显示这一次，存好"}


def listing():
    out = []
    for r in load():
        out.append({k: r.get(k) for k in
                    ("id", "url", "events", "active", "note", "created",
                     "ok_count", "fail_count", "last_error")})
    return out


def remove(hid):
    rows = load()
    keep = [r for r in rows if r.get("id") != hid]
    if len(keep) == len(rows):
        return {"ok": False, "err": "没有这个 id"}
    save(keep)
    return {"ok": True, "id": hid}


def _deliver(rec, body, attempt=0):
    try:
        code, _text = _post(rec["url"], body, rec["secret"])
        if code // 100 != 2:
            raise RuntimeError("HTTP %s" % code)
        return True
    except Exception as e:
        if attempt + 1 < len(RETRY):
            delay = RETRY[attempt + 1] - RETRY[attempt]
            t = threading.Timer(max(1, delay), _deliver, args=(rec, body, attempt + 1))
            t.daemon = True
            t.start()
            return False
        rows = load()
        for r in rows:
            if r.get("id") == rec.get("id"):
                r["fail_count"] = int(r.get("fail_count") or 0) + 1
                r["last_error"] = str(e)[:120]
                if r["fail_count"] >= 20:
                    r["active"] = False
        save(rows)
        _log("投递失败 %s：%s" % (rec.get("id"), str(e)[:80]))
        return False


def emit(event, payload):
    """发一个事件。没有登记就什么都不做——回调是可选的。"""
    if event not in EVENTS:
        return 0
    rows = [r for r in load() if r.get("active") and event in (r.get("events") or [])]
    if not rows:
        return 0
    body = json.dumps(dict(payload, event=event,
                           at=time.strftime("%Y-%m-%dT%H:%M:%S%z")),
                      ensure_ascii=False)
    for rec in rows:
        t = threading.Thread(target=_deliver, args=(rec, body, 0), daemon=True)
        t.start()
    return len(rows)
