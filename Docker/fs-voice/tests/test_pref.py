# -*- coding: utf-8 -*-
"""偏好先后顺序：两条都留着，带日期，翻得出来。"""
import os
import sys
import tempfile

sys.path.insert(0, "/root/git/maintenceSh/Docker/fs-voice/app")
from darling import memory

db = os.path.join(tempfile.mkdtemp(), "memory.db")
P = "p_wang"
fails = []


def ck(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


print(memory.learn_from_text(db, P, "我不爱吃辣", "sms:1"))
memory.log_chat(db, "1002", "sms", "in", "我不爱吃辣", person=P)
print(memory.learn_from_text(db, P, "我最近爱吃一点点辣了", "sms:2"))
memory.log_chat(db, "1002", "sms", "in", "我最近爱吃一点点辣了", person=P)

prefs = memory.facts(db, P, "preference")
ck(len(prefs) == 2, "两种说法各留一条，没有互相覆盖：%d 条" % len(prefs))

block = memory.prompt_block(db, P)
print("\n--- 已知块\n" + block)
ck("（" in block, "偏好带了日期")

hit = memory.search(db, P, "辣")
ck(len(hit) == 2, "按「辣」能翻出两条原话")
for h in hit:
    print("   ", h["at"], h["body"])

print("\nFAILS = %d %s" % (len(fails), fails))
