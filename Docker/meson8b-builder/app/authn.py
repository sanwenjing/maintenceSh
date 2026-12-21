#!/usr/bin/env python3
"""构建站的身份层：管理员口令、会话、一次性恢复码、外部 Key、审计、限速。

只依赖标准库。所有落盘都是「临时文件 + os.replace」，断电不留半截 JSON。
本文件不碰业务逻辑：谁该建、谁能建，由 server.py 判，这里只回答「你是谁」。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

DATA_DIR = os.environ.get("DATA_DIR", "/data")
AUTH_FILE = os.path.join(DATA_DIR, "auth.json")
KEYS_FILE = os.path.join(DATA_DIR, "apikeys.json")
AUDIT_FILE = os.path.join(DATA_DIR, "api_audit.jsonl")
AUDIT_MAX_BYTES = 1024 * 1024     # 审计日志上限 1MB；超过原地截断保留尾部约 512KB
RECOVERY_FILE = os.path.join(DATA_DIR, "recovery.sha256")
RECOVERY_CODE_FILE = "/dev/shm/meson8b-recovery-code.txt"  # 明文恢复码只放内存盘，5 分钟后删除

SESSION_TTL = 12 * 3600          # 会话滑动过期
PBKDF2_ITERS = 200000
RECOVERY_WINDOW = 300            # 恢复码：启动后 5 分钟内有效
KEY_PREFIX = "mbk_"
KEY_DEFAULT_DAYS = 90
KEY_MAX_DAYS_TOTAL = 730         # 从创建日起最多 2 年
KEY_HOURLY_BUILD_DEFAULT = 4

MUTEX = threading.Lock()
_RECOVERY = {"hash": None, "deadline": 0.0, "used": False}
_FAILS = {}                      # ip -> {"n": int, "until": ts}
_USAGE = {}                      # key_id -> [ts, ...]
_DIRTY = {"sessions": False}

# 无歧义字符集（去掉 0 O 1 I L），手抄、念给人听都不容易错
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


# ---------------------------------------------------------------- 基础工具

def _atomic_write(path, text, mode=0o600):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _sha256(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def now():
    return int(time.time())


def ts_str(t=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t or now()))


# ---------------------------------------------------------------- 口令

def hash_password(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, PBKDF2_ITERS)
    return "pbkdf2$%d$%s$%s" % (PBKDF2_ITERS, salt.hex(), dk.hex())


def check_password(stored, pw):
    try:
        tag, iters, salt_hex, hash_hex = stored.split("$")
    except (AttributeError, ValueError):
        return False
    if tag != "pbkdf2":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"),
                             bytes.fromhex(salt_hex), int(iters))
    return hmac.compare_digest(dk.hex(), hash_hex)


def _load_auth():
    return _read_json(AUTH_FILE, {})


def _save_auth(a):
    _atomic_write(AUTH_FILE, json.dumps(a, ensure_ascii=False, indent=1))


def setup_needed():
    return not os.path.isfile(AUTH_FILE)


USER_RE = re.compile(r"^[A-Za-z0-9._-]{2,32}$")


def valid_user(name):
    return bool(USER_RE.match((name or "").strip()))


def current_user():
    """当前管理员用户名。老数据没有 user 字段时按 admin。"""
    a = _load_auth()
    return (a or {}).get("user") or "admin"


def create_admin(pw, user="admin"):
    """首启设密码。先到者赢，后到者返回 (None, 'exists')。"""
    user = (user or "").strip() or "admin"
    with MUTEX:
        if os.path.isfile(AUTH_FILE):
            return None, "exists"
        token = secrets.token_hex(32)
        a = {"user": user, "pw": hash_password(pw), "created": now(),
             "sessions": {_sha256(token): now() + SESSION_TTL}}
        _save_auth(a)
        return token, None


def login(pw, user=""):
    a = _load_auth()
    if not a or not a.get("pw"):
        return None, "nosecret"
    if user and (a.get("user") or "admin") != user:
        return None, "bad"
    if not check_password(a["pw"], pw):
        return None, "bad"
    token = secrets.token_hex(32)
    with MUTEX:
        a = _load_auth()
        a.setdefault("sessions", {})[_sha256(token)] = now() + SESSION_TTL
        # 顺手清掉过期会话，别让 auth.json 无限长
        a["sessions"] = {k: v for k, v in a["sessions"].items() if v > now()}
        _save_auth(a)
    return token, None


def session_ok(token):
    if not token:
        return False
    a = _load_auth()
    exp = (a.get("sessions") or {}).get(_sha256(token))
    if not exp:
        return False
    if exp <= now():
        return False
    # 滑动续期：剩余不足 12 小时就先记一笔，最多每分钟落一次盘
    if exp - now() < SESSION_TTL - 60:
        with MUTEX:
            a = _load_auth()
            a.setdefault("sessions", {})[_sha256(token)] = now() + SESSION_TTL
            if not _DIRTY["sessions"]:
                _DIRTY["sessions"] = True
                _save_auth(a)
                threading.Timer(60, _flush_sessions).start()
    return True


def _flush_sessions():
    _DIRTY["sessions"] = False


def logout(token):
    with MUTEX:
        a = _load_auth()
        a.get("sessions", {}).pop(_sha256(token), None)
        _save_auth(a)


def change_password(old, new, keep_token):
    a = _load_auth()
    if not check_password(a.get("pw", ""), old):
        return "旧密码不对"
    with MUTEX:
        a = _load_auth()
        a["pw"] = hash_password(new)
        # 只留当前会话，其余全部作废
        keep = _sha256(keep_token) if keep_token else None
        a["sessions"] = ({keep: now() + SESSION_TTL} if keep else {})
        _save_auth(a)
    return None


def change_user(new, pw):
    """改登录名。要么验过当前密码，要么不给改。"""
    new = (new or "").strip()
    if not valid_user(new):
        return "用户名 2–32 位，只能用字母、数字、点、下划线、横线"
    a = _load_auth()
    if not a or not a.get("pw"):
        return "还没设过密码"
    if not check_password(a["pw"], pw or ""):
        return "密码不对"
    with MUTEX:
        a = _load_auth()
        a["user"] = new
        _save_auth(a)
    return None


# ---------------------------------------------------------------- 恢复码

def _gen_code():
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(16))
    return "-".join(raw[i:i + 4] for i in range(0, 16, 4))


def _remove_recovery_code():
    try:
        os.remove(RECOVERY_CODE_FILE)
    except OSError:
        pass


def rotate_recovery():
    """每次进程启动调用一次：生成新码、覆盖旧码；明文只写 /dev/shm，不进容器日志。"""
    code = _gen_code()
    h = _sha256(code)
    deadline = time.monotonic() + RECOVERY_WINDOW
    _RECOVERY["hash"] = h
    _RECOVERY["deadline"] = deadline
    _RECOVERY["used"] = False
    try:
        _atomic_write(RECOVERY_FILE, h + "\n")
    except OSError:
        pass
    wrote = True
    try:
        _atomic_write(RECOVERY_CODE_FILE, code + "\n")
    except OSError:
        wrote = False

    def _expire():
        if _RECOVERY.get("deadline") == deadline and _RECOVERY.get("hash") == h:
            _remove_recovery_code()

    timer = threading.Timer(RECOVERY_WINDOW, _expire)
    timer.daemon = True
    timer.start()
    bar = "=" * 58
    print(bar, flush=True)
    print("  管理员恢复码（本次启动 5 分钟内有效，用过即废）", flush=True)
    if wrote:
        print("    读取：docker exec meson8b-builder cat %s" % RECOVERY_CODE_FILE, flush=True)
    else:
        print("    内存盘写入失败，本次恢复码：%s" % code, flush=True)
    print("  用法：先打开 浏览器 /recover 页面，再粘贴此码重设密码。", flush=True)
    print("  下次重启容器会自动换新码，旧码作废。", flush=True)
    print(bar, flush=True)
    return code


def recovery_state():
    """(能不能用, 说明文案)。给页面用的。"""
    if _RECOVERY["used"]:
        return False, "本次启动的恢复码已经用过了，重启容器可获得新码。"
    left = _RECOVERY["deadline"] - time.monotonic()
    if left <= 0:
        when = ts_str(time.time() - (RECOVERY_WINDOW + left))
        return False, ("本次启动的恢复码已于 %s 过期（窗口 5 分钟）。"
                       "重启容器会生成新码，旧码永不恢复。" % when)
    return True, "恢复码还有约 %d 秒有效。" % int(left)


def use_recovery(code):
    ok, why = recovery_state()
    if not ok:
        return why
    if not code:
        return "请填恢复码"
    if not hmac.compare_digest(_sha256(code.strip().upper()), _RECOVERY["hash"] or ""):
        return "恢复码不对（注意大小写不敏感，中间的横线可以保留）"
    _RECOVERY["used"] = True
    _RECOVERY["hash"] = None
    try:
        os.remove(RECOVERY_FILE)
    except OSError:
        pass
    _remove_recovery_code()
    return None


def reset_password_via_recovery(code, new):
    err = use_recovery(code)
    if err:
        return err
    with MUTEX:
        a = _load_auth()
        a["pw"] = hash_password(new)
        a["sessions"] = {}
        _save_auth(a)
    return None


# ---------------------------------------------------------------- 外部 Key

def _load_keys():
    return _read_json(KEYS_FILE, {"keys": []})


def _save_keys(d):
    _atomic_write(KEYS_FILE, json.dumps(d, ensure_ascii=False, indent=1))


def create_key(name, scopes, days=KEY_DEFAULT_DAYS, per_hour=KEY_HOURLY_BUILD_DEFAULT):
    plain = KEY_PREFIX + secrets.token_hex(16)
    meta = {
        "id": "k_" + secrets.token_hex(2),
        "name": name,
        "prefix": plain[:12],
        "hash": _sha256(plain),
        "scopes": scopes,
        "created_at": now(),
        "expires_at": now() + days * 86400,
        "revoked_at": 0,
        "last_used_at": 0,
        "builds_total": 0,
        "per_hour": per_hour,
    }
    with MUTEX:
        d = _load_keys()
        d["keys"].append(meta)
        _save_keys(d)
    return plain, meta


def key_state(k):
    """到期/作废状态是算出来的，不读字段。"""
    if k.get("revoked_at"):
        return "revoked"
    if (k.get("expires_at") or 0) <= now():
        return "expired"
    return "active"


def list_keys():
    return _load_keys()["keys"]


def find_key(kid):
    for k in list_keys():
        if k["id"] == kid:
            return k
    return None


def revoke_key(kid):
    with MUTEX:
        d = _load_keys()
        for k in d["keys"]:
            if k["id"] == kid and not k.get("revoked_at"):
                k["revoked_at"] = now()
                _save_keys(d)
                return True
    return False


def delete_key(kid):
    """只允许删已作废的：多一道冷静期。"""
    with MUTEX:
        d = _load_keys()
        keep = [k for k in d["keys"] if not (k["id"] == kid and k.get("revoked_at"))]
        if len(keep) == len(d["keys"]):
            return False
        d["keys"] = keep
        _save_keys(d)
    return True


def extend_key(kid, days=KEY_DEFAULT_DAYS):
    with MUTEX:
        d = _load_keys()
        for k in d["keys"]:
            if k["id"] == kid:
                if k.get("revoked_at"):
                    return None, "已作废的 Key 不能延期，只能新建"
                cap = k["created_at"] + KEY_MAX_DAYS_TOTAL * 86400
                new_exp = min(now() + days * 86400, cap)
                if new_exp <= now():
                    return None, "已到 2 年上限（从创建日算），只能新建一个再轮换"
                k["expires_at"] = new_exp
                _save_keys(d)
                return new_exp, None
    return None, "没有这个 Key"


def check_key(token):
    """返回 (meta, err)。err 用契约里的码。"""
    if not token or not token.startswith(KEY_PREFIX):
        return None, "invalid_key"
    h = _sha256(token)
    for k in list_keys():
        if hmac.compare_digest(k["hash"], h):
            st = key_state(k)
            if st == "revoked":
                return None, "invalid_key"
            if st == "expired":
                return None, "expired_key"
            _touch_key(k["id"])
            return k, None
    return None, "invalid_key"


_TOUCH = {}


def _touch_key(kid):
    """记最后使用时间，但限制落盘频率：每分钟最多写一次，别每个请求都刷盘。"""
    t = time.time()
    if t - _TOUCH.get(kid, 0) < 60:
        return
    _TOUCH[kid] = t
    with MUTEX:
        d = _load_keys()
        for k in d["keys"]:
            if k["id"] == kid:
                k["last_used_at"] = now()
        _save_keys(d)


def key_quota(k, need_build=False):
    """每 key 每小时构建次数。返回剩余次数（need_build=False 时返回 None）。"""
    if not need_build:
        return None
    win = now() - 3600
    with MUTEX:
        arr = [t for t in _USAGE.get(k["id"], []) if t > win]
        _USAGE[k["id"]] = arr
        limit = int(k.get("per_hour") or KEY_HOURLY_BUILD_DEFAULT)
        if len(arr) >= limit:
            return 0
        arr.append(now())
        return limit - len(arr)


def bump_build_total(kid):
    with MUTEX:
        d = _load_keys()
        for k in d["keys"]:
            if k["id"] == kid:
                k["builds_total"] = int(k.get("builds_total") or 0) + 1
        _save_keys(d)


# ---------------------------------------------------------------- 限速

def blocked(ip):
    """返回剩余锁定秒数，0 表示放行。"""
    with MUTEX:
        st = _FAILS.get(ip)
        if not st:
            return 0
        left = int(st["until"] - time.time())
        return left if left > 0 else 0


def fail(ip):
    with MUTEX:
        st = _FAILS.setdefault(ip, {"n": 0, "until": 0})
        st["n"] += 1
        if st["n"] >= 5:
            lock = min(60 * (2 ** (st["n"] - 5)), 1800)
            st["until"] = time.time() + lock
        return st["n"]


def clear(ip):
    with MUTEX:
        _FAILS.pop(ip, None)


# ---------------------------------------------------------------- 审计

def _trim_audit_locked():
    """审计文件超过上限时原地截断，只留后半段完整 JSONL 行（调用方需持有 MUTEX）。"""
    try:
        size = os.path.getsize(AUDIT_FILE)
    except OSError:
        return
    if size <= AUDIT_MAX_BYTES:
        return
    keep = AUDIT_MAX_BYTES // 2
    try:
        with open(AUDIT_FILE, "r+b") as fh:
            fh.seek(size - keep)
            tail = fh.read(keep)
            nl = tail.find(b"\n")
            if nl >= 0:
                tail = tail[nl + 1:]
            fh.seek(0)
            fh.write(tail)
            fh.truncate(len(tail))
            fh.flush()
    except OSError:
        pass


def audit(actor_type, actor_id, ip, action, code="ok", note=""):
    rec = json.dumps({"ts": ts_str(), "actor_type": actor_type,
                      "actor_id": actor_id, "ip": ip, "action": action,
                      "code": code, "note": note}, ensure_ascii=False)
    with MUTEX:
        try:
            fd = os.open(AUDIT_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (rec + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            _trim_audit_locked()
        except OSError:
            pass


def audit_tail(n=5):
    with MUTEX:
        try:
            with open(AUDIT_FILE, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-n:]
        except OSError:
            return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out
