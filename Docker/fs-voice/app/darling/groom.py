"""记忆自净：闲下来的时候，机器人自己翻一遍记过的东西，决定哪些不可信、哪些该丢。

2026-12-07 用户定的方向：垃圾由它自己判断，不写规则去筛。
代码只管三件事：把条目摊给它看、把它的话落成数据库里的状态、留痕可回溯。
判断"这句像不像人话、跟别的矛盾不矛盾"全归模型——不许用正则判。

v1 只做两件事：
- demote（降级）：这条八成是听岔的，标低置信，以后备课里带提醒，不当真话用
- discard（丢掉）：不是人话/跟本人说法冲突，标废弃，写一句理由，随时能翻回来
合并（merge）先不做：把两件事并成一件，比垃圾更糟。

v2（2026-12-24）加一条兜底：降级过的 low 规矩超过 STALE_LOW_RULE_DAYS 天没人再提，
直接自动 discard——降级只是"别当真"，9B 还是会把它拿去乱说。
"""
import json
import os
import time

from . import memory, store

MAX_ACTIONS = 10          # 一轮最多动十条，防它反复无常
COOLDOWN_DAYS = 7         # 动过的条目，七天内不再自动动
STALE_LOW_RULE_DAYS = 7   # 低置信规矩放多久没人再提就自动废弃
LOG = "groom.jsonl"


def _log(*a):
    try:
        print("[groom]", *a, flush=True)
    except Exception:
        pass


def _log_path():
    try:
        return store.path(LOG)
    except Exception:
        return os.path.join(os.path.dirname(__file__), "..", "data", LOG)


def _record(row):
    try:
        with open(_log_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        _log("记账失败", e)


def recent_touched(db, person, days=COOLDOWN_DAYS):
    """最近被动过的条目，短期别再来回折腾。"""
    cut = time.time() - days * 86400
    touched = set()
    p = _log_path()
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line or "{}")
                if str(r.get("person")) != str(person):
                    continue
                if float(r.get("ts") or 0) < cut:
                    continue
                touched.add(str(r.get("key") or ""))
    except Exception:
        pass
    return touched


def candidates(db, person):
    rows = memory.facts(db, person)
    skip = recent_touched(db, person)
    out = []
    for r in rows:
        if str(r.get("key")) in skip:
            continue
        out.append({"kind": r.get("kind"), "key": r.get("key"),
                    "value": str(r.get("value"))[:200],
                    "source": str(r.get("source"))[:40],
                    "confidence": r.get("confidence")})
    return out


def _parse_ts(s):
    try:
        return time.mktime(time.strptime(str(s or "")[:19], "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def stale_low_rules(db, person, days=STALE_LOW_RULE_DAYS):
    """低置信的规矩，太久没人再提，自动废弃。

    2026-12-24：小明库里一条 12-07 被降级的「以后通知我洗袜子」一直 active，
    9B 在吃药提醒电话里念了好几天。降级只是"别当真"，不等于"别再说"，得有个头。"""
    cut = time.time() - days * 86400
    out = []
    for r in memory.facts(db, person, kind="rule"):
        if str(r.get("confidence") or "") != "low":
            continue
        if _parse_ts(r.get("updated_at")) >= cut:
            continue
        out.append({"kind": r.get("kind"), "key": r.get("key"),
                    "value": str(r.get("value"))[:200],
                    "confidence": r.get("confidence")})
    return out


def _ask_for_verdicts(rows, ask):
    now = time.strftime("%Y-%m-%d %H:%M")
    body = "\n".join(
        "- [%s] %s：%s（来源 %s，%s）" % (r["kind"], r["key"], r["value"],
                                        r["source"], r["confidence"])
        for r in rows)
    system = (
        "你是电话机器人，现在是 %s。下面是你在跟主人通话时记下来的条目。"
        "电话转写会听错，有些条目根本不是人话（比如把半句话拼成一条规矩、"
        "把问句当成命令）。你要自己判断哪些留、哪些不可信、哪些该丢。\n"
        "判断标准（宁可留着，别手快）：\n"
        "- 像人话、能执行、跟他本人说法一致的：留（什么都不用写）。\n"
        "- 意思大概对但八成听岔了、或来源不可靠：降级。\n"
        "- 丢掉只认三种：（一）不是人话——半句、问句被当成命令、"
        "词和词拼在一起读不通；（二）跟本人别的说法直接冲突；"
        "（三）两件事搅成一句，照着办会办错。\n"
        "- **琐碎、重复、不常发生的，都是正常的记忆，不许因为这个丢。**"
        "「提醒我喝水」这种就是好规矩，留着。\n"
        "只输出一行 JSON，不要别的字：\n"
        '{"demote":[{"key":"条目名","why":"一句为什么"}],'
        '"discard":[{"key":"条目名","why":"一句为什么"}]}\n'
        "拿不准的不要动，宁可留着。一次最多动 %d 条。\n\n条目：\n%s"
        % (now, MAX_ACTIONS, body))
    got = ask([{"role": "user", "content": "看一遍，说哪些该降级、哪些该丢。"}], system)
    if not got:
        return {}
    s = str(got)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j < i:
        return {}
    try:
        return json.loads(s[i:j + 1])
    except Exception:
        return {}


def run(db, person, ask, dry=False):
    """跑一轮。返回摘要；dry=True 只看不动。"""
    rows = candidates(db, person)
    stale = stale_low_rules(db, person)
    stale_keys = {r["key"] for r in stale}
    rows = [r for r in rows if r["key"] not in stale_keys]   # 要自动废弃的别再交给模型判
    if not rows and not stale:
        return {"ok": True, "checked": 0, "demote": [], "discard": []}
    verdict = _ask_for_verdicts(rows, ask) if rows else {}
    by_key = {r["key"]: r for r in rows}
    acts = []
    for row in stale[:MAX_ACTIONS]:
        acts.append(("discard", row,
                     "低置信规矩超过 %d 天没人再提，自动废弃" % STALE_LOW_RULE_DAYS))
    for act in ("demote", "discard"):
        for item in (verdict.get(act) or [])[:MAX_ACTIONS]:
            key = str((item or {}).get("key") or "").strip()
            if key not in by_key:
                continue
            acts.append((act, by_key[key], str(item.get("why") or "")[:120]))
            if len(acts) >= MAX_ACTIONS:
                break
    done = {"demote": [], "discard": []}
    for act, row, why in acts:
        if not dry:
            if act == "demote":
                ok = memory.set_confidence(db, person, row["kind"], row["key"], "low")
            else:
                ok = memory.discard(db, person, row["kind"], row["key"], why)
            if not ok:
                continue
            _record({"ts": time.time(), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "person": person, "key": row["key"], "value": row["value"],
                     "act": act, "why": why})
        done[act].append({"key": row["key"], "value": row["value"], "why": why})
    if done["demote"] or done["discard"]:
        _log("清了一遍：降级 %d，丢弃 %d" % (len(done["demote"]), len(done["discard"])))
    return {"ok": True, "checked": len(rows) + len(stale), "dry": bool(dry), **done}
