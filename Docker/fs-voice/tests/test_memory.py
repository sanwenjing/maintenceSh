# -*- coding: utf-8 -*-
"""单测 memory：抽事实、覆盖、拼提示、流水、唯一索引。"""
import os
import sqlite3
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


print("自我介绍：", memory.learn_from_text(db, P, "我叫王辉", "sms:1002"))
ck(memory.facts(db, P, "fact")[0]["value"] == "王辉", "名字写进去了")

print("重复一遍：", memory.learn_from_text(db, P, "我叫王辉", "sms:1002"))
ck(len(memory.facts(db, P, "fact")) == 1, "重复不新增")

print("问句：", memory.learn_from_text(db, P, "我叫什么来着", "sms:1002"))
ck(len(memory.facts(db, P, "fact")) == 1, "「我叫什么」没被当名字")

print("改名：", memory.learn_from_text(db, P, "我叫王晖", "sms:1002"))
vals = [f["value"] for f in memory.facts(db, P, "fact")]
ck(vals == ["王晖"], "改名是覆盖，不是并列：%s" % vals)

print("规则：", memory.learn_from_text(db, P, "以后打电话先发短信", "sms:1002"))
print("闲聊：", memory.learn_from_text(db, P, "今天天气怎么样", "sms:1002"))
ck(len(memory.facts(db, P, "rule")) == 1, "规则落了一条")

print("\n--- 已知块")
print(memory.prompt_block(db, P))

memory.log_chat(db, "1002", "sms", "in", "我叫王辉", person=P)
memory.log_chat(db, "1002", "sms", "out", "王辉，记下了。", person=P)
memory.log_chat(db, "1001", "call", "in", "明天提醒我交报告", person=P)
rows = memory.recent(db, peer="1002", limit=5)
ck(len(rows) == 2 and rows[0]["body"] == "我叫王辉", "流水按人取对了")
allrows = memory.recent(db, person=P, limit=5)
ck(len(allrows) == 3, "跨渠道能串起来（2 条短信 + 1 条电话）")

c = memory.connect(db)
try:
    c.execute("INSERT INTO fact (person,kind,key,value,source,confidence,status,created_at,updated_at)"
              " VALUES (?,?,?,?,?,?,?,?,?)",
              (P, "fact", "name", "张三", "x", "stated", "active", "2026-01-01", "2026-01-01"))
    c.commit()
    ck(False, "唯一索引没拦住第二条 active")
except sqlite3.IntegrityError:
    ck(True, "唯一索引拦住了第二条 active")

print("\nFAILS = %d %s" % (len(fails), fails))
