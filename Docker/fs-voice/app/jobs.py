"""外呼任务台账：状态机 + 落盘。

只为 HTTP 接口服务，不碰 SIP。任务的生命周期由 sip_bot.py 在通话回调里推进：
    queued -> running(dialing) -> running(talking) -> waiting -> done
    任一步都可能岔到 failed(reason)
终态是 done / failed，不再变化。
"""
import secrets
import threading
import time

from darling import store

FILE = "jobs.json"
LOCK = threading.Lock()
KEEP = 300                      # 最多留 300 条，老的先丢
IDEMPOTENT_WINDOW = 24 * 3600   # 同一个 ref 24 小时内只建一次


def now():
    return int(time.time())


def _load():
    d = store.read_json(FILE, {"jobs": []})
    if not isinstance(d, dict):
        d = {"jobs": []}
    if not isinstance(d.get("jobs"), list):
        d["jobs"] = []
    return d


def _save(d):
    return store.write_json(FILE, d)


def new_id():
    return "j_" + secrets.token_hex(4)


def create(to, text, collect=False, ref="", priority="normal", robot="", truncated=False):
    """建一条任务。ref 命中窗口内的旧任务时直接返回旧的，不新建（幂等）。"""
    with LOCK:
        d = _load()
        if ref:
            for j in d["jobs"]:
                if j.get("ref") == ref and now() - int(j.get("created_at") or 0) < IDEMPOTENT_WINDOW:
                    return dict(j)
        j = {
            "job_id": new_id(),
            "state": "queued",
            "detail": "queued",
            "to": to,
            "ref": ref,
            "robot": robot,
            "collect": bool(collect),
            "priority": priority,
            "text": text,
            "truncated": bool(truncated),
            "created_at": now(),
            "started_at": 0,
            "ended_at": 0,
            "duration": 0,
            "transcript": "",
            "audio_url": "",
            "reason": "",
            # 2026-12-21 调用方要"这一通收到了哪些按键"：机器人只报事实（键 + 收到时间），
            # 解释归站里。dtmf 与 dtmf_at 一一对应，dtmf_at 是 unix 秒。
            "dtmf": [],
            "dtmf_at": [],
        }
        d["jobs"].append(j)
        d["jobs"] = d["jobs"][-KEEP:]
        _save(d)
        return dict(j)


def _patch(job_id, **kw):
    if not job_id:
        return None
    with LOCK:
        d = _load()
        for j in d["jobs"]:
            if j.get("job_id") == job_id:
                if j.get("state") in ("done", "failed") and "state" in kw and kw["state"] != j["state"]:
                    pass  # 终态不许被改写，但允许补字段
                else:
                    j.update(kw)
                    _save(d)
                return dict(j)
    return None


def mark_running(job_id):
    return _patch(job_id, state="running", detail="dialing", started_at=now())


def mark_spoken(job_id, spoken):
    """记住接通后真正念出来的第一句。"""
    return _patch(job_id, spoken=str(spoken or "")[:400])


def mark_talking(job_id):
    return _patch(job_id, state="running", detail="talking")


def mark_waiting(job_id, detail="recording"):
    return _patch(job_id, state="waiting", detail=detail)


def mark_done(job_id, transcript="", audio_url="", duration=0):
    return _patch(job_id, state="done", detail="done", transcript=transcript,
                  audio_url=audio_url, duration=int(duration or 0),
                  ended_at=now(), reason="")


def mark_answered(job_id, kind="", notified=None):
    """记下「谁接的」。状态不动：接通这件事是真的，不能因为对面是机器就改成失败。"""
    kw = {"answered_by": str(kind or "")}
    if notified is not None:
        kw["notified"] = bool(notified)
    return _patch(job_id, **kw)


def mark_failed(job_id, reason):
    return _patch(job_id, state="failed", detail="", reason=reason, ended_at=now())


def add_dtmf(job_id, digit, at=None):
    """记一笔这一通收到的按键（事实）：键 + 收到时间（unix 秒，缺省现在）。

    只追加，不碰状态；job 不存在或没 job_id 就什么都不做。
    """
    if not job_id:
        return None
    d = str(digit or "").strip()[:2]
    if not d:
        return None
    try:
        ts = int(at) if at is not None else now()
    except Exception:
        ts = now()
    with LOCK:
        data = _load()
        for j in data["jobs"]:
            if j.get("job_id") == job_id:
                if not isinstance(j.get("dtmf"), list):
                    j["dtmf"] = []
                if not isinstance(j.get("dtmf_at"), list):
                    j["dtmf_at"] = []
                j["dtmf"].append(d)
                j["dtmf_at"].append(ts)
                _save(data)
                return dict(j)
    return None


def get(job_id):
    for j in _load()["jobs"]:
        if j.get("job_id") == job_id:
            return dict(j)
    return None


def find_by_ref(ref):
    """按幂等键找还活着的任务。找到就不该再建新的，也不该再走一遍时机检查。"""
    if not ref:
        return None
    for j in _load()["jobs"][::-1]:
        if j.get("ref") == ref and now() - int(j.get("created_at") or 0) < IDEMPOTENT_WINDOW:
            return dict(j)
    return None


def list_jobs(state=None, limit=20, offset=0):
    rows = _load()["jobs"]
    if state:
        rows = [r for r in rows if r.get("state") == state]
    rows = rows[::-1]           # 新的排前面
    total = len(rows)
    try:
        limit = max(1, min(100, int(limit)))
    except Exception:
        limit = 20
    try:
        offset = max(0, int(offset))
    except Exception:
        offset = 0
    return {"items": [public(r) for r in rows[offset:offset + limit]],
            "total": total, "limit": limit, "offset": offset}


def fail_stale():
    """启动时把还在半路的任务标成失败：重启之后不会再有人认领它们。"""
    n = 0
    with LOCK:
        d = _load()
        for j in d["jobs"]:
            if j.get("state") in ("queued", "running", "waiting"):
                j.update({"state": "failed", "detail": "", "reason": "restarted",
                          "ended_at": now()})
                n += 1
        if n:
            _save(d)
    return n


PUBLIC_FIELDS = ("job_id", "state", "detail", "to", "ref", "robot", "collect",
                 "priority", "truncated", "created_at", "started_at", "ended_at",
                 "duration", "transcript", "audio_url", "reason",
                 # 2026-12-06 调用方要"当时播了什么"：
                 # text 是请求里让说的事，spoken 是接通后真正念出来的第一句
                 # （外呼开场由模型现写，两者常常不一样）。
                 "text", "spoken",
                 # 2026-12-07：接通不等于通知到。谁接的（人／自动播报／语音信箱），
                 # 以及到底有没有通知到人，由模型看材料判，这里只记它的结论。
                 "answered_by", "notified",
                 # 2026-12-21 调用方要的"任一按键 + 按下时间"（机器人报事实，站里做解释）：
                 # 两个列表一一对应，dtmf 是键（0-9、*、#），dtmf_at 是 unix 秒。
                 "dtmf", "dtmf_at")


def public(j):
    """对外的样子：不带发给机器人的原文，别人不需要知道播了什么。"""
    if not j:
        return None
    out = {k: j.get(k) for k in PUBLIC_FIELDS}
    # 老记录没有按键字段：给空列表，别让调用方拿到 null
    if not isinstance(out.get("dtmf"), list):
        out["dtmf"] = []
    if not isinstance(out.get("dtmf_at"), list):
        out["dtmf_at"] = []
    return out
