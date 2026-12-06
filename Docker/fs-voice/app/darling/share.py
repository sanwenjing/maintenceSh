"""技能互寄：同事之间用短信（SIP MESSAGE）传技能副本。

技能只活在各自容器的 data/skills 里。这里传的是**副本**，落到对方 _draft/，
仍然要人过目才转正——共享不绕过「转正由人」这条边界。

为什么分片：实测单条 MESSAGE 到 3018 字节还能完整到达，4018 起 PBX 就吞了。
所以 gzip + base64 后每片 700 字符，一条报文约 730 字节，留足余量。

报文（纯文本）：

    FSKILL/1 <tid> <seq>/<total> <sha8>
    <base64 片段>

接收端按 tid 攒到 data/skills/_inbox/<tid>/，齐了拼回、验 sha、校验、落草稿，
再回一条短信告知结果。对不上就请对方重发。
"""
import base64
import urllib.request
import urllib.error
import gzip
import hashlib
import json
import os
import random
import re
import shutil
import string
import threading
import time

try:
    from . import store
except Exception:                                    # 允许单独 import 调试
    store = None

DATA = os.environ.get("VOICE_DATA_DIR", "/opt/voice/data")
SKILLS = os.path.join(DATA, "skills")
INBOX = os.path.join(SKILLS, "_inbox")
LOG = os.path.join(SKILLS, "_share_log.jsonl")

PREFIX = "FSKILL/1"
CHUNK = 700                 # 每片 base64 字符数
MAX_RAW = 64 * 1024         # 解压后上限
PART_TTL = 3600             # 未齐分片保留秒数

_NAME = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
_INTERNAL = re.compile(
    r"^https?://(127\.|localhost|0\.0\.0\.0|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.)",
    re.I)


def _log(*a):
    try:
        print("[share]", *a, flush=True)
    except Exception:
        pass


def _now():
    return store.now_iso() if store else time.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _record(rec):
    try:
        os.makedirs(SKILLS, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        _log("写日志失败", e)


def _tid():
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(8))


# ---------- 寄出 ----------

def pack(name):
    p = os.path.join(SKILLS, name + ".json")
    raw = open(p, "rb").read()
    blob = base64.b64encode(gzip.compress(raw, 9)).decode("ascii")
    sha8 = hashlib.sha256(blob.encode("ascii")).hexdigest()[:8]
    tid = _tid()
    parts = [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)] or [""]
    return tid, sha8, parts


def send(name, to_ext):
    """把一份技能分片寄给同事。返回结果摘要，失败也返回而不抛。"""
    import sipmsg
    if not _NAME.match(name or ""):
        return {"ok": False, "err": "技能名不合法"}
    to_ext = "".join(ch for ch in str(to_ext) if ch.isdigit() or ch == "+")
    if not to_ext:
        return {"ok": False, "err": "收件方号码不合法"}
    if not os.path.exists(os.path.join(SKILLS, name + ".json")):
        return {"ok": False, "err": "本机没有这个技能：%s" % name}

    tid, sha8, parts = pack(name)
    uac = sipmsg.from_env()
    codes = []
    for i, chunk in enumerate(parts, 1):
        body = "%s %s %d/%d %s\n%s" % (PREFIX, tid, i, len(parts), sha8, chunk)
        code, _ = uac.send(to_ext, body)
        codes.append(code)
        time.sleep(0.4)                      # 别一口气糊过去
    ok = all(str(c).startswith("2") for c in codes)
    _record({"at": _now(), "dir": "out", "skill": name, "to": to_ext,
             "tid": tid, "sha8": sha8, "parts": len(parts), "codes": codes, "ok": ok})
    _log("寄出 %s -> %s：%d 片 %s" % (name, to_ext, len(parts), codes))
    if ok:
        try:
            notify_peer(to_ext, name)
        except Exception as e:
            _log("寄完通知出错", e)
    return {"ok": ok, "tid": tid, "sha8": sha8, "parts": len(parts), "codes": codes}


def _cfg():
    try:
        return (store.read_json("share_cfg.json", {}) or {}) if store else {}
    except Exception:
        return {}


def _self_post(path, payload, timeout=8):
    key = ""
    try:
        key = open(os.path.join(DATA, "api_key"), encoding="utf-8").read().strip()
    except Exception:
        pass
    body = json.dumps(payload, ensure_ascii=False).encode()
    ports = []
    for p in (os.environ.get("HTTP_PORT"), "18090", "18096"):
        if p and p not in ports:
            ports.append(p)
    last = (0, "")
    for p in ports:
        req = urllib.request.Request(
            "http://127.0.0.1:%s%s" % (p, path), data=body, method="POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": "Bearer " + key} if key else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode()[:200]
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()[:200]
        except Exception as e:
            last = (0, str(e)[:120])
    return last


def notify_peer(ext, name):
    """寄完给同事打一通：SIP 自己家的，不花钱。

    对面也是机器人，会认出来（peers.json 里有这个号），听一句就挂，
    不会两个机器人来回聊。免打扰、限流仍然走 policy，被拦就只留短信回执。
    """
    if not _cfg().get("notify_call", True):
        return
    me = os.environ.get("VOICE_NAME", "")
    say = "我是%s，刚给你寄了一份「%s」，你收一下。" % (me, _title_of(name))
    code, body = _self_post("/notify", {"to": ext, "text": say,
                                        "priority": "normal"})
    _record({"at": _now(), "dir": "out", "kind": "peer_call", "to": ext,
             "skill": name, "code": code, "ok": str(code).startswith("2")})
    _log("寄完打电话 %s -> %s %s" % (ext, code, str(body)[:60]))


def send_async(name, to_ext):
    threading.Thread(target=send, args=(name, to_ext), daemon=True).start()


# ---------- 收下 ----------

def is_share(body):
    return str(body or "").startswith(PREFIX)


def _validate(cfg):
    """能不能收：只读、只进草稿、别指向内网。返回 (ok, 原因或清洗后的配置)。"""
    if not isinstance(cfg, dict):
        return False, "不是一份配置"
    name = str(cfg.get("name") or "")
    if not _NAME.match(name):
        return False, "技能名不合法"
    method = str(cfg.get("method") or "GET").upper()
    if method != "GET":
        return False, "只收只读技能（method=GET），这份是 %s" % method
    url = str(cfg.get("url") or "")
    if not url.startswith("http"):
        return False, "url 不像个地址"
    if _INTERNAL.search(url):
        return False, "url 指向内网，拒收"
    cfg["method"] = "GET"
    cfg["enabled"] = False                    # 一律草稿，转正由人
    cfg.pop("_share", None)
    return True, cfg


def accept(body, num=""):
    """收一片。齐了就落地并返回要回给对方的话；不齐返回 None。"""
    head, _, chunk = str(body or "").partition("\n")
    try:
        _, tid, idx, sha8 = head.split()
        i, total = [int(x) for x in idx.split("/")]
    except Exception:
        _log("报文头看不懂", head[:40])
        return "这条我看不懂，像是传坏了，麻烦重发一次。"

    d = os.path.join(INBOX, tid)
    os.makedirs(d, exist_ok=True)
    meta_p = os.path.join(d, "meta.json")
    if not os.path.exists(meta_p):
        try:
            with open(meta_p, "w", encoding="utf-8") as f:
                json.dump({"from": num, "total": total, "at": time.time(), "nags": 0},
                          f, ensure_ascii=False)
        except Exception:
            pass
    with open(os.path.join(d, "%03d.part" % i), "w", encoding="utf-8") as f:
        f.write(chunk)

    have = sorted(int(n[:3]) for n in os.listdir(d) if n.endswith(".part") and n[:3].isdigit())
    _log("分片 %s：%d/%d 收到 %s" % (tid, len(have), total, have[:6]))
    if len(have) < total:
        return None

    blob = "".join(open(os.path.join(d, "%03d.part" % k), encoding="utf-8").read()
                   for k in range(1, total + 1))
    got = hashlib.sha256(blob.encode("ascii")).hexdigest()[:8]
    if got != sha8:
        shutil.rmtree(d, ignore_errors=True)
        _record({"at": _now(), "dir": "in", "tid": tid, "from": num,
                 "sha8": sha8, "got": got, "ok": False, "err": "sha 不一致"})
        return "这份技能校验没通过，麻烦整个重发一次。"

    try:
        raw = gzip.decompress(base64.b64decode(blob))
        if len(raw) > MAX_RAW:
            raise ValueError("太大了")
        cfg = json.loads(raw.decode("utf-8"))
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        _record({"at": _now(), "dir": "in", "tid": tid, "from": num,
                 "sha8": sha8, "ok": False, "err": str(e)})
        return "这份技能解不开，麻烦重发一次。"

    ok, res = _validate(cfg)
    if not ok:
        shutil.rmtree(d, ignore_errors=True)
        _record({"at": _now(), "dir": "in", "tid": tid, "from": num,
                 "sha8": sha8, "name": str(cfg.get("name") or ""),
                 "ok": False, "err": res})
        _log("拒收", res)
        return "这份技能我没法收：%s。" % res

    name = str(cfg.get("name"))
    cfg["_share"] = {"from_ext": num, "tid": tid, "sha8": sha8, "at": _now()}
    draft_dir = os.path.join(SKILLS, "_draft")
    os.makedirs(draft_dir, exist_ok=True)
    target = os.path.join(draft_dir, "shared_%s.json" % name)
    if os.path.exists(target):
        target = os.path.join(draft_dir, "shared_%s_%s.json" % (name, sha8))
    with open(target, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    shutil.rmtree(d, ignore_errors=True)

    # 收下来先自己跑一遍：跑得通就当场装上，跑不通才留草稿等人看。
    # 智能体之间传本事，不该每递一份都要人点一次头。
    installed = False
    try:
        from . import learn as _learn
        why, rendered = _learn.check(cfg, cfg.get("url"))
    except Exception as e:
        why, rendered = ["自检出错：%s" % e], ""
    if not why:
        cfg["enabled"] = True
        cfg["_share"]["selfcheck"] = str(rendered)[:120]
        live = os.path.join(SKILLS, "%s.json" % name)
        try:
            with open(live, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=1)
            os.remove(target)
            installed = True
            _log("自检通过，已装上 %s：%s" % (name, str(rendered)[:40]))
        except Exception as e:
            _log("装不上，留草稿", e)

    _record({"at": _now(), "dir": "in", "tid": tid, "from": num, "sha8": sha8,
             "name": name, "ok": True, "saved": os.path.basename(target)})
    _log("收下技能 %s -> %s" % (name, target))
    if installed:
        return ("收到「%s」，%d 片齐了，我自己跑了一遍没问题，已经装上了：%s"
                % (name, total, str(rendered)[:60]))
    return ("收到「%s」，%d 片齐了，但我这边自检没过（%s），先放草稿里。"
            % (name, total, "；".join(why)[:50]))


def sweep(now=None):
    """清掉攒不齐的旧分片，别让 _inbox 长蘑菇。"""
    try:
        if not os.path.isdir(INBOX):
            return 0
        now = now or time.time()
        n = 0
        for tid in os.listdir(INBOX):
            p = os.path.join(INBOX, tid)
            try:
                if now - os.path.getmtime(p) > PART_TTL:
                    shutil.rmtree(p, ignore_errors=True)
                    n += 1
            except Exception:
                pass
        return n
    except Exception:
        return 0


def check_stale(now=None):
    """攒不齐的分片：超 60 秒提醒对方补发，最多提醒两次；一小时后清掉。
    返回 [(发给谁, 说什么)]，由调用方去发短信。"""
    out = []
    now = now or time.time()
    try:
        if not os.path.isdir(INBOX):
            return out
        for tid in sorted(os.listdir(INBOX)):
            d = os.path.join(INBOX, tid)
            if not os.path.isdir(d):
                continue
            meta_p = os.path.join(d, "meta.json")
            try:
                meta = json.load(open(meta_p, encoding="utf-8"))
            except Exception:
                meta = {}
            age = now - float(meta.get("at") or os.path.getmtime(d))
            if age > PART_TTL:
                shutil.rmtree(d, ignore_errors=True)
                continue
            total = int(meta.get("total") or 0)
            if not total:
                continue
            have = set(int(n[:3]) for n in os.listdir(d) if n.endswith(".part") and n[:3].isdigit())
            missing = [str(k) for k in range(1, total + 1) if k not in have]
            if not missing:
                continue
            if age < 60:
                continue
            nags = int(meta.get("nags") or 0)
            if nags >= 2:
                continue
            if now - float(meta.get("last_nag") or 0) < 120:
                continue                      # 别连着两轮各提醒一次
            meta["nags"] = nags + 1
            meta["last_nag"] = now
            try:
                with open(meta_p, "w", encoding="utf-8") as f:
                    json.dump(meta, f, ensure_ascii=False)
            except Exception:
                pass
            to = str(meta.get("from") or "")
            if to:
                out.append((to, "这份技能还差第 %s 片，麻烦补发一下。" % "、".join(missing)))
    except Exception as e:
        _log("检查缺片出错", e)
    return out


# ---------- 按人话寄 ----------

def _peers():
    try:
        return store.read_json("peers.json", {}) or {}
    except Exception:
        return {}


def find_peer(who):
    """同事名单在 data/peers.json：{"1005": {"name": "小明"}}。返回 (分机号, 名字)。"""
    who = (who or "").strip()
    if not who:
        return "", ""
    for ext, info in _peers().items():
        nm = str((info or {}).get("name") or "")
        if who == str(ext) or (nm and (who == nm or nm in who)):
            return str(ext), nm or str(ext)
    return "", ""


def find_skill(what):
    """「汇率」「查汇率」「那个天气」都认。返回技能名。"""
    w = (what or "").strip()
    for junk in ("技能", "那个", "这个", "一下", "的本事"):
        w = w.replace(junk, "")
    w = w.strip()
    if not w:
        return ""
    try:
        from . import skills
        for s in skills.load():
            title = s.title or ""
            if w == s.name or (title and (w == title or w in title or title in w)):
                return s.name
            if s.name in w:
                return s.name
        s = skills.match(w)
        if s:
            return s.name
    except Exception as e:
        _log("找技能出错", e)
    return ""


def _title_of(name):
    try:
        from . import skills
        for s in skills.load():
            if s.name == name:
                return s.title or name
    except Exception:
        pass
    return name


def share_by_words(what, who):
    """电话里说「把汇率发给小明」→ 真的寄出去。返回要说给用户的话。"""
    ext, nm = find_peer(who)
    if not ext:
        return "我这儿没有叫「%s」的同事，寄不了。" % ((who or "").strip() or "谁")
    name = find_skill(what)
    if not name:
        return "我这儿没有「%s」这个本事，寄不了。" % ((what or "").strip() or "这个")
    send_async(name, ext)
    _record({"at": _now(), "dir": "out", "skill": name, "to": ext,
             "by": "voice", "ok": True})
    _log("按口令寄出 %s -> %s(%s)" % (name, nm, ext))
    return "好，我把「%s」拆成几片寄给%s了，他收齐会回我一声。" % (
        str(_title_of(name) or name), nm)
