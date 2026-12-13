# -*- coding: utf-8 -*-
"""把 sip_bot 的相关函数切出来单测，不起 pjsua：
   - sms_try_reminder 是否落库、回复是否如实
   - 追问分支是否不落库
   - 免打扰到点是否自动挪窗
"""
import datetime
import json
import os
import re
import tempfile
import time

P = "/root/git/maintenceSh/Docker/fs-voice/app/sip_bot.py"
src = open(P, encoding="utf-8").read()


def cut(a, b):
    i = src.index(a)
    j = src.index(b, i)
    return src[i:j]


helpers = cut("# ---------------- 到点兑现", 'def add_task(text, source="call", extra=None, requester=None):')
addtask = cut('def add_task(text, source="call", extra=None, requester=None):', "def done_task(")
reminder = cut("def sms_try_reminder(", "def sms_answer_text(")

TMP = tempfile.mkdtemp()


def tasks_all():
    out = []
    p = os.path.join(TMP, "tasks.jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            if line.strip():
                out.append(json.loads(line))
    return out


class _Store(object):
    @staticmethod
    def now_str():
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


ns = {
    "os": os, "re": re, "time": time, "datetime": datetime, "json": json,
    "VOICE_NAME": "小丽", "EXT": "1004", "DATA_DIR": TMP,
    "store_path": lambda n: os.path.join(TMP, n),
    "store": _Store,
    "report": lambda *a, **k: None,
    "log": lambda *a: None,
    "tasks_all": tasks_all,
}
for blk in (helpers, addtask, reminder):
    exec(blk, ns)

try_remind = ns["sms_try_reminder"]


def run(body, label):
    before = len(tasks_all())
    out = try_remind("1002", body)
    ts = tasks_all()
    new = ts[before:]
    print("\n[%s] %s" % (label, body))
    print("   回复：", out)
    if new:
        t = new[-1]
        print("   落库：id=%s due_at=%s channel=%s say=%r deferred=%s" % (
            t.get("id"), t.get("due_at"), t.get("channel"),
            t.get("say"), t.get("deferred_until")))
    else:
        print("   落库：（无）")
    return out, new


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


fails = []

o, n = run("五分钟后提醒我睡觉", "默认发短信")
check(n and n[-1]["channel"] == "sms", "channel 默认 sms")
check(n and n[-1]["say"] == "睡觉", "say 抽到「睡觉」")
check(n and n[-1]["due_at"] is not None, "due_at 有值")
check("5分钟后" in (o or "") or "分" in (o or ""), "回复说得出时间")
check("短信" in (o or ""), "回复说的是发短信，不是含糊的「记下了」")

o, n = run("明天八点打电话提醒我开会", "明确要电话")
check(n and n[-1]["channel"] == "call", "channel=call")
check(n and n[-1]["say"] == "开会", "say 抽到「开会」")
check("电话" in (o or ""), "回复说的是打电话")

o, n = run("提醒我交报告", "没说时间")
check(not n, "没时间不落库")
check("什么时候" in (o or ""), "追问什么时候")

o, n = run("今天天气怎么样", "普通闲聊")
check(o is None and not n, "闲聊不拦，交回模型")

# 免打扰：造一个落在 23:40 的说法
now = datetime.datetime.now()
late = "晚上十一点四十分提醒我吃药" if now.hour < 23 else "明天晚上十一点四十分提醒我吃药"
o, n = run(late, "落在免打扰里的点")
if n:
    check(not n[-1].get("deferred_until"), "用户自己约的点不挪窗，守时兑现")

print("\nFAILS = %d %s" % (len(fails), fails))
