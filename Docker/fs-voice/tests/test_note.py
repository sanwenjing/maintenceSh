# -*- coding: utf-8 -*-
"""来源前缀的单元验证：抽取源码函数，import identity 打桩。"""
import ast
import datetime
import types

src = open("/root/git/maintenceSh/Docker/fs-voice/app/sip_bot.py", encoding="utf-8").read()
tree = ast.parse(src)
want = {"_md_hm", "_source_note", "_reminder_text"}
ns = {"datetime": datetime}
ns["identity"] = types.SimpleNamespace(
    resolve=lambda n: ("p_" + n, "ok"),
    display_name=lambda pid: "李雷" if pid == "p_1005" else "",
)
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in want:
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<x>", "exec"), ns)

rt = ns["_reminder_text"]


def T(say, created, due, to="1005", requester="1005"):
    return {"say": say, "created_at": created, "due_at": due,
            "to": to, "requester": requester}


cases = [
    ("当天 1 小时（不该带）", T("喝水", "2026-12-04 10:00:00", "2026-12-04 11:00:00")),
    ("当天 5 小时（该带）", T("喝水", "2026-12-04 10:00:00", "2026-12-04 15:00:00")),
    ("跨天（该带）", T("喝水", "2026-12-03 23:10:00", "2026-12-04 08:00:00")),
    ("别人代约（该带名字）", T("交材料", "2026-12-03 22:00:00", "2026-12-04 08:00:00",
                        to="1002", requester="1005")),
    ("长句跨天", T("明天上午九点把材料交到行政部，别忘了带工牌。",
                "2026-12-03 23:00:00", "2026-12-04 09:00:00")),
    ("没创建时间（降级为旧文案）", {"say": "喝水", "to": "1005"}),
]

fail = 0
for name, t in cases:
    out = rt(t.get("say"), t)
    print("%-16s %s" % (name, out))

exp = [
    "到点了，提醒你：喝水。",
    "你 12-04 10:00 说的，喝水，到点了。",
    "你 12-03 23:10 说的，喝水，到点了。",
    "李雷 12-03 22:00 让我提醒你，交材料，到点了。",
    "你 12-03 23:00 说的，明天上午九点把材料交到行政部，别忘了带工牌。",
    "到点了，提醒你：喝水。",
]
for i, (name, t) in enumerate(cases):
    got = rt(t.get("say"), t)
    if got != exp[i]:
        fail += 1
        print("FAIL %s\n  期望 %s\n  实得 %s" % (name, exp[i], got))
print("fail =", fail)
