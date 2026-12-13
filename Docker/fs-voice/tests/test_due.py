# -*- coding: utf-8 -*-
"""单独验 parse_due / in_quiet / want_call，不启动 pjsua。"""
import datetime
import os
import re
import time

P = "/root/git/maintenceSh/Docker/fs-voice/app/sip_bot.py"
src = open(P, encoding="utf-8").read()
i = src.index("# ---------------- 到点兑现")
j = src.index("def add_task(text, source=\"call\", extra=None, requester=None):")
block = src[i:j]

ns = {"os": os, "re": re, "datetime": datetime, "time": time, "VOICE_NAME": "小丽"}
exec(block, ns)
parse_due = ns["parse_due"]
in_quiet = ns["in_quiet"]
quiet_end = ns["quiet_end"]
want_call = ns["want_call"]
due_speak = ns["due_speak"]

NOW = datetime.datetime(2026, 12, 4, 15, 0, 0)   # 周五下午三点

cases = [
    ("五分钟后提醒我睡觉", "2026-12-04 15:05"),
    ("半小时后叫我", "2026-12-04 15:30"),
    ("两个小时后提醒我", "2026-12-04 17:00"),
    ("明天八点提醒我开会", "2026-12-05 08:00"),
    ("明早八点提醒我吃药", "2026-12-05 08:00"),
    ("下午五点提醒我收快递", "2026-12-04 17:00"),
    ("晚上九点提醒我", "2026-12-04 21:00"),
    ("三天后提醒我续费", "2026-12-07 08:00"),
    ("十五分钟后提醒我", "2026-12-04 15:15"),
    ("十五点提醒我", "2026-12-04 15:00"),
    ("十分钟后提醒我关火", "2026-12-04 15:10"),
    ("15点30分提醒我", "2026-12-04 15:30"),
    ("三点半提醒我", "2026-12-04 15:30"),
    ("六点提醒我下班", "2026-12-04 18:00"),
    ("提醒我交报告", None),
    ("今天天气怎么样", None),
    ("帮我查一下上海到北京的航班", None),
    ("我叫王辉", None),
]

bad = []
for txt, want in cases:
    d, hit = parse_due(txt, NOW)
    got = d.strftime("%Y-%m-%d %H:%M") if d else None
    ok = got == want
    print(("OK  " if ok else "FAIL") + " %-26s -> %-18s (命中 %r)" % (txt, got, hit))
    if not ok:
        bad.append((txt, want, got))

print("---")
print("五点说，早上八点说'三点半' ->", parse_due("三点半提醒我", datetime.datetime(2026, 12, 4, 8, 0))[0])
print("晚上八点说'三点'      ->", parse_due("三点提醒我", datetime.datetime(2026, 12, 4, 20, 0))[0])
print("quiet 22:30 =", in_quiet(datetime.datetime(2026, 12, 4, 22, 30).timestamp()))
print("quiet 07:00 =", in_quiet(datetime.datetime(2026, 12, 4, 7, 0).timestamp()))
print("quiet 12:30 =", in_quiet(datetime.datetime(2026, 12, 4, 12, 30).timestamp()))
print("quiet 15:00 =", in_quiet(datetime.datetime(2026, 12, 4, 15, 0).timestamp()))
print("22:30 的窗口结束 =", quiet_end(datetime.datetime(2026, 12, 4, 22, 30).timestamp()))
print("want_call 打电话提醒我 =", want_call("五分钟后打电话提醒我"))
print("want_call 提醒我睡觉   =", want_call("五分钟后提醒我睡觉"))
print("FAILS =", len(bad), bad)
