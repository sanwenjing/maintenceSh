"""找主人：谁接了、谁没接，换不换号由它自己定。

2026-12-07 用户：座机 1003 搬不动，人在厨房的时候就打不通，这时候该改打 1001。
但「不通就换号」不许写成 if —— 那是替它思考。所以这一层只干两件事：

1. 记事实：每通外呼打了谁、接了没接、隔了多久。事实归代码，判断归模型。
2. 没接通时，把事实和「要不要换个号、换哪个」这个问题递到模型面前，
   它给答案，代码只负责照着拨。

代码自己只守一条护栏：同一件事最多试三个人次，别自己把自己拨成骚扰电话。
"""
import hashlib
import json
import os
import time

from . import store

FILE = "reach.jsonl"
KEEP = 400          # 只留最近几百条，文件不许无限长
WINDOW = 1800       # 同一件事的人次窗口：半小时


def _log(*a):
    try:
        print("[reach]", *a, flush=True)
    except Exception:
        pass


def _path():
    try:
        return store.path(FILE)
    except Exception:
        return os.path.join((os.environ.get("VOICE_DATA_DIR") or "/opt/voice/data"), FILE)


def _chain(text):
    """同一件事的指纹：事由文字前 80 字。换号重拨靠它串起来。"""
    t = " ".join(str(text or "").split())[:80]
    if not t:
        return ""
    return hashlib.sha1(t.encode("utf-8")).hexdigest()[:12]


def record(to="", reason="", seconds=0, job_id="", text="", who=""):
    ev = {
        "at": time.time(),
        "to": str(to or ""),
        "reason": str(reason or "no_answer"),
        "seconds": int(seconds or 0),
        "job": str(job_id or ""),
        "text": " ".join(str(text or "").split())[:160],
        "who": str(who or ""),
        "chain": _chain(text),
    }
    try:
        with open(_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception as e:
        _log("写失败：", e)
        return ev
    _trim()
    return ev


def _trim():
    try:
        p = _path()
        with open(p, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > KEEP:
            with open(p, "w", encoding="utf-8") as f:
                f.writelines(lines[-KEEP:])
    except Exception:
        pass


def all_events():
    out = []
    try:
        with open(_path(), encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    except Exception as e:
        _log("读失败：", e)
    return out


def recent(limit=20):
    return all_events()[-limit:]


def tried(text, within=WINDOW):
    """这件事窗口内已经试过的号，按先后。"""
    key = _chain(text)
    if not key:
        return []
    now = time.time()
    seen = []
    for ev in all_events():
        if ev.get("chain") != key:
            continue
        if now - float(ev.get("at") or 0) > within:
            continue
        n = str(ev.get("to") or "")
        if n and n not in seen:
            seen.append(n)
    return seen


def hint_for(num=""):
    """给备课用：刚才打这个号没接通，这次接通了得先交代一句。"""
    num = str(num or "")
    now = time.time()
    for ev in reversed(all_events()):
        if num and str(ev.get("to") or "") != num:
            continue
        if now - float(ev.get("at") or 0) > WINDOW:
            return ""
        r = str(ev.get("reason") or "")
        if r in ("no_answer", "rejected"):
            t = time.strftime("%H:%M", time.localtime(float(ev.get("at") or now)))
            what = "没人接" if r == "no_answer" else "被拒接"
            return ("刚才 %s 打 %s %s，所以这次是换了号打过来的：接通头一句就说清楚"
                    "「刚才打那个号没人接，我改打这边了」，别装作第一次打。" % (t, num or "他", what))
        return ""
    return ""


def bad_streak(num="", kinds=("no_answer", "rejected", "announcement")):
    """这个号最近连着几通没接到人。号码本身的问题，再拨也不会有别的结果。"""
    n = 0
    for ev in reversed(all_events()):
        if str(ev.get("to")) != str(num):
            continue
        if str(ev.get("reason")) in kinds:
            n += 1
        else:
            break
    return n


def verdict(ask, to="", reason="", text="", tried=None, who="", facts="", now_text=""):
    """问它：这个号没接，要不要换一个、换哪个。

    它回 {"retry_to": "1001" 或 "", "why": "一句"}。解析不出来就当它没想好，不换。
    """
    tried = list(tried or [])
    sys = (
        "你在给主人家打电话，刚才那通没接通，现在要你决定下一步怎么找人。\n"
        "只回一行 JSON，别的都不要：{\"retry_to\":\"分机号，或者空字符串\",\"why\":\"一句话\"}\n"
        "怎么想：\n"
        "- 号码只是工具。先想主人在哪儿：上班、在家、在厨房、在洗澡，能接的号不一样。\n"
        "- 座机搬不动，人不在旁边就没人接；手机随身，但可能静音。\n"
        "- 已经试过的号不要再试。同一件事最多三个人次，试完了就回空，等下一次机会。\n"
        "- 事急（约好的时间、要紧事）就换号；只是随口一句提醒、他也可能自己回过来，就回空。\n"
        "- 深夜、清早、午休，换号也可能吵到他，这时候宁可回空。\n"
        "- retry_to 只填给你的那些号码里的一个，或者空字符串。不要编号码。\n"
    )
    msg = "\n".join([
        "现在是 %s。" % (now_text or time.strftime("%Y-%m-%d %H:%M %A")),
        "这通要办的事：%s" % (" ".join(str(text or "").split())[:160] or "（没写事由）"),
        "刚才打给：%s，结果是 %s。" % (to or "他", _reason_cn(reason)),
        "这件事已经试过：%s。" % ("、".join(tried) if tried else "只试过这一个号"),
    ])
    if who:
        msg += "\n对方是%s。" % who
    if facts:
        msg += "\n关于他：\n%s" % str(facts).strip()[:800]
    try:
        raw = ask(msg, sys) or ""
        data = _json_of(raw)
        nxt = str(data.get("retry_to") or "").strip()
        why = str(data.get("why") or "").strip()[:120]
        if nxt and (not nxt.isdigit() or nxt in tried):
            _log("它给了个不合适的号：%r，不拨" % nxt)
            return {"retry_to": "", "why": why or "给的号不对"}
        return {"retry_to": nxt, "why": why}
    except Exception as e:
        _log("问它失败：", e)
        return {"retry_to": "", "why": "没问成"}


def _reason_cn(reason):
    return {"no_answer": "没人接", "rejected": "被拒接", "bad_target": "号不存在",
            "announcement": "电话里是自动播报，没接到人"}.get(
        str(reason or ""), str(reason or "没接通"))


def _json_of(raw):
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = s.split("```")[1] if "```" in s[3:] else s.strip("`")
        s = s.lstrip("json").strip()
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        return json.loads(s[i:j + 1])
    return {}
