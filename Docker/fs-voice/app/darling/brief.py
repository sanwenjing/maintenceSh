"""备课：这通电话为什么打、手上记着他哪些事、上次说到哪。

2026-12-05 用户第三次发火（"他跟个傻子一样的"）后的结论：
答得傻不是话术差，是它打电话时手上什么都没有——不知道自己为什么打、
上次聊到哪、答应过什么，只剩一句开场白和一屋子正则。

所以每通电话先备一份课，拼进模型的【这通电话】。这里只放事实：
任务原文、到点时间、这个人最近说过的话。不写结论，让模型自己组织语言；
账上没有的事，明令它不许编。
"""
import re

from . import store

# 从"半个小时后给我回个电话"里剥出"事由"。剥干净了就说明他要的只是回电本身。
_CALL_WORDS = re.compile(
    r"(半|一|两|三|四|五|六|七|八|九|十|\d+)\s*(个)?\s*(小时|钟头|分钟|刻钟?)\s*(之?后|以后|后)?"
    r"|(待会儿|待一会|一会儿|过会儿|等会儿|晚点|晚些|尽快|到时候|回头)"
    r"|(给我|给你|咱|再|麻烦你?|你)\s*(回|打|拨|联)\s*(个|一下)?\s*(电话|手机|电)?"
    r"|(回电|联系我|找我一下|打电话|打给我|电话)"
    r"|(半个?钟头)")
_PUNC = re.compile(r"[，,。！？!?、；;：:\s「」“”\"']+")
# 剥完还剩这些虚词，说明他要的只是回电本身，没有事由
_FILLER = set("我你您他她它说讲给让叫个了的吧啊呀呢吗嘛哦嗯好行就再要帮点些那这")

OPEN_NO_SUBJ = "喂，我是%(name)s，刚才您让我回个电话，现在方便说吗？"
OPEN_SUBJ = "喂，我是%(name)s，您让我回个电话，是说「%(subj)s」那件事吗？现在方便说吗？"


def subject(text):
    """把一句"半个小时给我回个电话"变成"事由"；没有事由就返回空串。"""
    s = _CALL_WORDS.sub("", text or "")
    s = _PUNC.sub("", s)
    s = "".join(ch for ch in s if ch not in _FILLER)
    if len(s) < 2:
        return ""
    return s[:20]


def opening(voice, text="", kind=""):
    """开场白也由模型写：报自己是谁、为什么打、怎么让对方接话。

    模板只在模型够不着的时候兜底（断网、超时），不是常态。
    """
    subj = subject(text)
    tpl = ((OPEN_SUBJ % {"name": voice, "subj": subj})
           if (kind == "callback" and subj) else (OPEN_NO_SUBJ % {"name": voice}))
    try:
        import sip_bot as S
        sys_p = (
            "你在打电话，电话已经接通，对方刚拿起听筒。你要说第一句。\n"
            "你叫%s。\n"
            "为什么打这通电话：%s\n"
            "规则：只输出这一句话，不要引号不要解释；先报自己是谁；"
            "把事由说到但不念稿子；四十字以内；不要客套堆砌；"
            "结尾留个让他接话的口子。"
            % (voice, ("对方刚才让你回个电话" + (("，事由是「%s」" % subj) if subj else ""))
               if kind == "callback" else ("对方交代过的事到了该说的时候" if not text
                                           else "为了这事：「%s」" % str(text)[:60]))
        )
        got = S.llm_chat([{"role": "user", "content": "开口。"}], sys_p,
                         timeout=6, max_tokens=80)
        line = str(got or "").strip().strip("“”\"' ").replace("\n", " ")
        if 6 <= len(line) <= 80:
            return line
    except Exception:
        pass
    return tpl


def chat_lines(rows, limit=6):
    """memory.recent 的返回拼成几行"他说/你说"。"""
    out = []
    for r in (rows or [])[-limit:]:
        who = "他" if str(r.get("direction") or "") == "in" else "你"
        body = str(r.get("body") or "").strip().replace("\n", " ")
        if not body:
            continue
        out.append("- %s：%s" % (who, body[:60]))
    return "\n".join(out)


def task_line(t):
    """一条待办写成一行，状态、到点都说清楚。"""
    tid = str(t.get("id") or "")
    text = str(t.get("text") or "")[:40]
    st = str(t.get("status") or "")
    if st == "done":
        res = str(t.get("result") or "").strip()[:50]
        return "%s %s（已办%s）" % (tid, text, ("：" + res) if res else "")
    if st == "cancelled":
        return "%s %s（撤了）" % (tid, text)
    due = str(t.get("due_at") or "")
    if due:
        return "%s %s（还没结果，约 %s 办）" % (tid, text, due[5:16])
    return "%s %s（还没结果）" % (tid, text)


def build(num="", text="", task=None, tasks=None, chats=None, facts="",
          voice="", who="", incoming=False, now=None, reach=""):
    """拼一份备课。调用方只管把料递进来，措辞全在这儿。"""
    task = task or {}
    kind = str(task.get("kind") or "")
    src = str(task.get("source") or "")
    body = str(task.get("text") or text or "")

    delegating = False
    if incoming:
        why = "这通是对方主动打过来的，不是你安排的。"
    elif kind == "callback":
        why = "你到点打过来，是给他回电话——这个回电是他自己约的。"
        subj = subject(body)
        if subj:
            why += "他当初说的事由：「%s」。" % subj
    elif src == "skill" or " —— " in body:
        why = "他让你查的事有结果了，你打过来告诉他。"
    elif "帮我记一下" in body:
        delegating = True
        # 这句是我们自己托付时说的（delegate_to 生成的），不是猜对方的意思
        why = ("这通是你在托付：你在请对方到点替你办这件事。把事交代清楚，"
               "等他应下就收线，别把话接回自己身上。")
    elif src == "learn":
        why = "你答应学一样本事，现在给他说说学得怎么样。"
    else:
        why = "这是你自己排的提醒，到点了，你打过来跟他说一声。"

    open_tasks = [task_line(t) for t in (tasks or [])[:5]]

    return {
        "incoming": bool(incoming),
        "delegating": delegating,
        "num": str(num or ""),
        "who": str(who or ""),
        "voice": voice,
        "why": why,
        "kind": kind,
        "open_tasks": open_tasks,
        "resolved": [str(t.get("result") or "") for t in (tasks or [])
                     if str(t.get("status")) == "done" and str(t.get("result") or "").strip()],
        "chats": chat_lines(chats),
        "facts": str(facts or "").strip(),
        "reach": str(reach or "").strip(),
        "opening": opening(voice, body, kind) if (kind == "callback" and not incoming) else "",
        "at": (now or store.local_now()).strftime("%m-%d %H:%M"),
    }


def render(b):
    """给模型看的一段。短，只说事实。"""
    if not b:
        return ""
    L = ["【这通电话】"]
    _n = store.local_now()
    L.append("现在是 %s %s。" % (_n.strftime("%Y-%m-%d %H:%M"),
                              "星期" + "一二三四五六日"[_n.weekday()]))
    L.append(b.get("why") or "")
    if b.get("who"):
        L.append("对方是%s（%s）。" % (b["who"], b.get("num") or ""))
    if b.get("reach"):
        L.append(b["reach"])
    if b.get("facts"):
        L.append(b["facts"])
    if b.get("delegating"):
        L.append("事已经交给对方了，不是你自己去办。他应下你就说「好，那就交给你了」然后收线；"
                 "不许说「我会提醒您」这类把活接回来的话。")
    elif not b.get("incoming"):
        L.append("这通是你打出去的：把该说的说完，对方应下就收线，别让对面反过来给你派活。")
    if b.get("open_tasks"):
        L.append("你账上记着他的事：\n" + "\n".join("- " + x for x in b["open_tasks"]))
    if b.get("chats"):
        L.append("最近说过的：\n" + b["chats"])
    L.append("他要是问「让你办的事呢／查得怎么样了」，照上面的账答；"
             "上面没这件，就说没翻到，别编、别糊一句「记下了」。")
    L.append("账上写着「还没结果」的，就是你真的还不知道：不许说「查到了」「在路上」"
             "「停在某某站」，一个字的查询结果都不许编。")
    L.append("买票、下单、转账这类你办不到的事，别答应「我去帮您办」，直说办不了。")
    if b.get("incoming"):
        L.append("这通是他打过来的。说话短，一句一句来；他只想聊两句就陪他聊，别硬派活。")
    elif b.get("delegating"):
        L.append("这通是你打过去的，为了托付。说话短，一句一句来。")
    else:
        L.append("这通是你打过去的，是他约的，别反过来问他「您什么事」。说话短，一句一句来。")
    return "\n".join(x for x in L if x)
