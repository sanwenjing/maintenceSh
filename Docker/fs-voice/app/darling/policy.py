"""时机：免打扰、频率限制、退避、待发队列。

规则来源：references/scheduling-rules.md
默认免打扰 22:00-08:00 与 12:00-14:00，按人可覆盖。

频率按滑动窗口算，不按自然日。真正要防的是"一分钟连打八通"，
不是"一天打了五通"——后者只会让正事通知不出去。
"""
import time

from . import identity, store

DEFAULT_QUIET = [("22:00", "08:00"), ("12:00", "14:00")]
BACKOFF_MIN = [5, 15, 60]
# (窗口秒数, 上限)。urgent 只放宽最短那道，日上限照样管。
LIMITS = {
    "normal": [(600, 2), (3600, 6), (86400, 30)],
    "urgent": [(600, 3), (3600, 6), (86400, 30)],
    "low":    [(600, 1), (3600, 2), (86400, 10)],
}
PENDING = "calls/pending.json"
RECENT = "calls/recent.json"
RECENT_KEEP = 200          # 只留最近 200 次拨打记录，够算任何窗口


def _to_min(s):
    try:
        h, m = str(s).split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:
        return None


def quiet_hours(pid):
    """档案里的免打扰优先，没有就用默认。支持 "22:00-08:00" 或 "22:00 到 08:00"。"""
    raw = identity.value_of(pid, "quiet_hours")
    out = []
    if raw:
        for seg in str(raw).replace("；", ";").split(";"):
            seg = seg.strip()
            if not seg:
                continue
            parts = [p.strip() for p in seg.replace("到", "-").replace("~", "-").split("-")]
            if len(parts) == 2:
                a, b = _to_min(parts[0]), _to_min(parts[1])
                if a is not None and b is not None:
                    out.append((a, b))
    return out or [(_to_min(a), _to_min(b)) for a, b in DEFAULT_QUIET]


def in_quiet(pid, ts=None):
    # 容器的 TZ 不生效，只能用 store.local_now() 算本地时间
    if ts is None:
        n = store.local_now()
        cur = n.hour * 60 + n.minute
    elif hasattr(ts, "tm_hour"):
        cur = ts.tm_hour * 60 + ts.tm_min
    else:
        cur = ts.hour * 60 + ts.minute
    for a, b in quiet_hours(pid):
        if a is None or b is None:
            continue
        if a <= b:
            if a <= cur < b:
                return True
        else:                       # 跨零点
            if cur >= a or cur < b:
                return True
    return False


# ---- 拨打记录：滑动窗口 ----

def _calls():
    rows = store.read_json(RECENT, [])
    return rows if isinstance(rows, list) else []


def record_call(pid, ts=None):
    """记一次拨打。老 counter.json 继续写，后台页面可能还在看。"""
    now_ts = int(ts or time.time())
    rows = _calls()
    rows.append({"pid": pid, "ts": now_ts})
    store.write_json(RECENT, rows[-RECENT_KEEP:])
    c = store.read_json("calls/counter.json", {})
    k = today_key()
    day = c.setdefault(k, {})
    day[pid] = int(day.get(pid, 0)) + 1
    for old in [x for x in c if x != k]:
        c.pop(old, None)
    store.write_json("calls/counter.json", c)
    return day[pid]


def bump_attempts(pid, ts=None):
    """老名字，调用点不用改。"""
    return record_call(pid, ts)


def count_in(pid, seconds, ts=None):
    now_ts = time.time() if ts is None else float(ts)
    return sum(1 for r in _calls()
               if r.get("pid") == pid and now_ts - float(r.get("ts") or 0) < seconds)


def can_call(pid, priority="normal", ts=None):
    """返回 (能不能打, 原因)。原因要能一句话说给用户听。"""
    priority = priority if priority in LIMITS else "normal"
    if in_quiet(pid, ts) and priority != "urgent":
        return False, "现在是免打扰时间，先不发"
    for win, cap in LIMITS[priority]:
        n = count_in(pid, win, ts)
        if n >= cap:
            if win <= 600:
                return False, "最近 %d 分钟已经打了 %d 通，缓一缓再打" % (win // 60, n)
            if win <= 3600:
                return False, "这一小时已经打了 %d 通，等会儿再说" % n
            return False, "今天已经打了 %d 通，明天再说" % n
    return True, "ok"


def today_key(ts=None):
    if ts is None:
        return store.local_now().strftime("%Y-%m-%d")
    return time.strftime("%Y-%m-%d", ts)


def today_attempts(pid, ts=None):
    c = store.read_json("calls/counter.json", {})
    return int((c.get(today_key(ts)) or {}).get(pid, 0))


def backoff_seconds(attempts):
    i = max(0, min(int(attempts), len(BACKOFF_MIN)) - 1)
    return BACKOFF_MIN[i] * 60


def enqueue(pid, ticket_id, when_ts, reason):
    q = store.read_json(PENDING, [])
    q.append({"person_id": pid, "ticket_id": ticket_id, "at": when_ts,
              "reason": reason, "created": store.now_iso()})
    store.write_json(PENDING, q[-200:])
    return q[-1]


def due(now_ts=None):
    now_ts = now_ts or time.time()
    q = store.read_json(PENDING, [])
    return [x for x in q if float(x.get("at") or 0) <= now_ts]


def drop(entry):
    q = store.read_json(PENDING, [])
    q = [x for x in q if not (x.get("ticket_id") == entry.get("ticket_id")
                              and x.get("at") == entry.get("at"))]
    store.write_json(PENDING, q)
