"""接电话的是谁：真人、自动播报，还是语音信箱。

判断归模型。代码只负责把「这通电话长什么样」摆到它面前：
接通几秒、对方说了几段、最长一段多长、机器人说了几句、对方有没有接话、原话是什么。

为什么不做关键词：运营商的说法几十种，真人也会说「我现在没法接」——
拿词表去撞，撞漏了放过，撞错了把真人当机器，两种都难受。
"""
import json

LABELS = ("human", "announcement", "voicemail")


def _stats(turns):
    """数一数：谁说了几段、最长一段多长。这是事实，不是判断。"""
    me, other = 0, 0
    other_chars, longest = 0, 0
    asked = 0
    for role, text in turns or []:
        t = str(text or "")
        if not t.strip():
            continue
        if role == "other":
            other += 1
            other_chars += len(t)
            longest = max(longest, len(t))
        else:
            me += 1
            if "？" in t or "?" in t:
                asked += 1
    return {"me": me, "other": other, "other_chars": other_chars,
            "longest": longest, "asked": asked}


def verdict(ask, turns, seconds=0, who="", spoken=""):
    """问它：这通电话是谁接的？有没有真的通知到人？

    回 {"answered_by": "human|announcement|voicemail", "notified": true/false, "why": "…"}
    解析不出来就按 human 处理——宁可当作通知到了，也不能凭空替它判成失败。
    """
    st = _stats(turns)
    lines = []
    for role, text in (turns or [])[-12:]:
        t = " ".join(str(text or "").split())[:160]
        if t:
            lines.append("你：" + t if role != "other" else "对方：" + t)
    body = "\n".join(lines) or "（这一通对方一个字都没说）"
    sys = (
        "你刚打完一通电话。现在要你判断：这通电话是谁接的，你有没有真的把话通知到人。\n"
        "只回一行 JSON，别的都不要：\n"
        '{"answered_by":"human 或 announcement 或 voicemail","notified":true 或 false,"why":"一句话"}\n'
        "三种分别是什么：\n"
        "- human：真人接了，跟你对过话。他听明白了就算 notified=true；他明显没听、打断了、"
        "说「回头再说」也算人接了，但 notified 你自己掂量。\n"
        "- announcement：电话里是自动语音——「您拨打的电话已关机／暂时无法接通／正在通话中」"
        "「您呼叫的用户不在服务区」。特征是：一整段连着念、你问什么它都不接、念完就断。\n"
        "- voicemail：进了语音信箱／留言机，让你留言，或者你的话被录进去了。这算留言成功。\n"
        "注意：真人也可能说「我现在没法接」「开会呢」——那是人，不是自动播报。\n"
        "notified 只回答一件事：这件具体的事，传到他耳朵里、他听明白了吗。判它的时候：\n"
        "- 对方一个字都没说（接通了但全程没回应）→ notified=false，理由写「接通没回应」。\n"
        "- 对方说「回头再说」「现在没空」「等会儿」但没确认这件事本身 → notified=false。\n"
        "- 对方复述、答应、或者接了一句相关的话（「好我去关火」）→ notified=true。\n"
        "- 进了语音信箱、你的话被录进去 → notified=true（留言也算送到）。\n"
    )
    msg = "\n".join([
        "接通了 %d 秒。" % int(seconds or 0),
        "你说过 %d 段（其中 %d 段带问话），对方说过 %d 段，最长一段 %d 字。"
        % (st["me"], st["asked"], st["other"], st["longest"]),
        "当时你开口说的是：%s" % (" ".join(str(spoken or "").split())[:120] or "（没记下）"),
        "原话（前后顺序就是你听到的顺序）：",
        body,
    ])
    try:
        raw = ask(msg, sys) or ""
        d = _json_of(raw)
        kind = str(d.get("answered_by") or "").strip().lower()
        if kind not in LABELS:
            kind = "announcement" if str(d.get("answered_by") or "").strip() else ""
        if kind not in LABELS:
            kind = "human"
        notified = d.get("notified")
        if isinstance(notified, str):
            notified = notified.strip().lower() in ("true", "1", "yes", "是")
        notified = bool(notified) if notified is not None else (kind == "human")
        if kind == "announcement":
            notified = False
        return {"answered_by": kind, "notified": notified,
                "why": str(d.get("why") or "").strip()[:120]}
    except Exception as e:
        return {"answered_by": "human", "notified": True, "why": "没问成：%s" % str(e)[:60]}


def _json_of(raw):
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = s.split("```")[1] if "```" in s[3:] else s.strip("`")
        s = s.lstrip("json").strip()
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        return json.loads(s[i:j + 1])
    return {}
