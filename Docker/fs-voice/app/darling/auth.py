"""两码制授权：查询码（宽松）+ 支付码（严格）。

照信用卡：查询码泄露是信息泄露，支付码泄露是钱和承诺，所以两者严格度不同。
- 支付码 3 次即锁，只能离线重置
- 查询码 5 次只限流，不锁
码只存哈希，日志里永远不出现明文。
"""
import hashlib
import hmac
import os
import time

from . import store

FILE = "authcodes.json"
QUERY_MAX = 5
QUERY_COOLDOWN = 600          # 查询码超限后冷静 10 分钟
EXEC_MAX = 3
EXEC_LOCK = 1800              # 支付码锁 30 分钟


def _load():
    return store.read_json(FILE, {})


def _save(d):
    store.write_json(FILE, d)


def _hash(salt, code):
    return hashlib.sha256((salt + code).encode()).hexdigest()


def set_code(pid, kind, code, source="admin"):
    if kind not in ("query", "execute"):
        raise ValueError("kind 只能是 query / execute")
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) < 4:
        raise ValueError("码太短")
    d = _load()
    rec = d.setdefault(pid, {"codes": {}, "lock": {}})
    salt = os.urandom(8).hex()
    rec["codes"][kind] = {
        "salt": salt,
        "hash": _hash(salt, code),
        "digits": len(code),
        "status": "active",
        "created": store.now_iso(),
        "source": source,
    }
    # 支付码不得与查询码相同
    q = rec["codes"].get("query")
    if kind == "execute" and q and hmac.compare_digest(q["hash"], _hash(q["salt"], code)):
        rec["codes"]["execute"]["status"] = "active"
        rec["weak"] = "same_as_query"
    rec["lock"] = {}
    _save(d)
    return True


def has_code(pid, kind):
    rec = _load().get(pid) or {}
    c = (rec.get("codes") or {}).get(kind)
    return bool(c and c.get("status") == "active")


def is_locked(pid, kind="execute"):
    rec = _load().get(pid) or {}
    until = (rec.get("lock") or {}).get(kind) or 0
    return until > time.time(), until


def verify(pid, kind, code):
    """返回 dict(ok, reason, attempts_left, locked_until)。"
    """
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    d = _load()
    rec = d.get(pid)
    if not rec:
        return {"ok": False, "reason": "no_person"}
    c = (rec.get("codes") or {}).get(kind)
    if not c or c.get("status") != "active":
        return {"ok": False, "reason": "no_code"}

    locked, until = is_locked(pid, kind)
    if locked:
        return {"ok": False, "reason": "locked", "locked_until": until}

    st = rec.setdefault("state", {}).setdefault(kind, {"tries": 0, "last": 0})
    # 查询码：只做时间窗限流
    if kind == "query" and st.get("window_start", 0) and time.time() - st["window_start"] > QUERY_COOLDOWN:
        st["tries"] = 0
        st["window_start"] = 0

    ok = bool(code) and hmac.compare_digest(c["hash"], _hash(c["salt"], code))
    if ok:
        st["tries"] = 0
        st["window_start"] = 0
        st["last_ok"] = store.now_iso()
        _save(d)
        store.append_jsonl("audit/auth.jsonl", {
            "at": store.now_iso(), "person_id": pid, "code_type": kind, "result": "pass"})
        return {"ok": True, "reason": "ok"}

    st["tries"] = int(st.get("tries", 0)) + 1
    if kind == "query":
        if not st.get("window_start"):
            st["window_start"] = time.time()
        left = max(0, QUERY_MAX - st["tries"])
        reason = "wrong" if left > 0 else "cooldown"
    else:
        left = max(0, EXEC_MAX - st["tries"])
        reason = "wrong"
        if left == 0:
            rec.setdefault("lock", {})["execute"] = time.time() + EXEC_LOCK
            reason = "locked"
    _save(d)
    store.append_jsonl("audit/auth.jsonl", {
        "at": store.now_iso(), "person_id": pid, "code_type": kind,
        "result": "fail", "attempts": st["tries"]})
    return {"ok": False, "reason": reason, "attempts_left": left}


def set_from_env(pid):
    """VOICE_QUERY_CODE / VOICE_EXECUTE_CODE 给个初始码，省得先进后台。"""
    for kind, env in (("query", "VOICE_QUERY_CODE"), ("execute", "VOICE_EXECUTE_CODE")):
        v = (os.environ.get(env, "") or "").strip()
        if v and not has_code(pid, kind):
            try:
                set_code(pid, kind, v, source="env")
            except Exception:
                pass
    return pid


class CallAuth:
    """一通电话里的授权状态：解开了哪一级、本次要办的是哪件事。"""

    def __init__(self, pid):
        self.pid = pid
        self.tier = ""          # "" / query / execute
        self.pending = ""       # 等码的动作
        self.digits = ""
        self.asked_at = 0
        self.fails = 0

    def unlocked(self, tier):
        if self.tier == "execute":
            return True
        return self.tier == "query" and tier == "query"

    def start(self, kind, action=""):
        self.pending = kind
        self.target = action
        self.digits = ""
        self.asked_at = time.time()

    def feed(self, digit):
        """返回 (状态, 提示)。状态：'collect' / 'ok' / 'fail' / 'cancel'"""
        if not self.pending:
            return "collect", ""
        self.digits += str(digit)
        need = 6
        if self.pending == "query":
            rec = _load().get(self.pid) or {}
            need = ((rec.get("codes") or {}).get("query") or {}).get("digits", 6)
        else:
            rec = _load().get(self.pid) or {}
            need = ((rec.get("codes") or {}).get("execute") or {}).get("digits", 6)
        if len(self.digits) < need:
            return "collect", ""
        r = verify(self.pid, self.pending, self.digits)
        kind = self.pending
        self.pending = ""
        self.digits = ""
        if r.get("ok"):
            self.tier = "execute" if kind == "execute" else "query"
            return "ok", kind
        self.fails += 1
        return "fail", r.get("reason")
