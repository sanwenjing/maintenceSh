"""一个脑子：每轮都由模型看上下文自己决定说什么、办什么。

2026-12-05 用户第四次发火："你这些根本就不是真正的人工智能。"
他指的是这套：一句话进来先过一串正则，猜它想干什么，猜中就念死话术。
模型只是全猜空时的兜底——那不是智能，那是替它背台词。

这里换掉那个顺序：模型在前，每轮自己输出一个动作（说 / 查 / 记 / 约 / 挂），
代码只当执行器。正则退回"模型给不出结果时才用"的保险丝。

三条硬规矩（都靠代码，不靠模型自觉）：
1. 没调工具就不许说"查到了"——账上没有结果的一律换成实话。
2. 办不了的（买票、下单、转账）不许答应。
3. 模型整轮给不出合法动作，返回 None，让老路接手，至少不会把电话哑掉。
"""
import json
import time
import re

import behave

from . import toolbox, toolmind

FABRICATE = re.compile(r"查(到|完|好了|出来)|在(路上|途中|转运)|已经(到|送|发)|中转站|派送|显示")
NEGATED = re.compile(r"没(有)?查|还没|未查|查不|不知道|不清楚")
SELF_SKILLS = re.compile(r"天气|空气|汇率|股票|大盘|紫外线|日出|日落|气温")
PROMISE = re.compile(r"[记記](下|住|着)了|我记下|记住了|给您记|记好了|已记")
CANCELLED = re.compile(r"取消(了|掉|好啦|[。！，、\s]|$)|已经取消|撤(了|销)|不再提醒|不给您提醒")
HONEST = "这条我得看一眼才敢说，您稍等。"
NOTICE_TOOL = "【工具结果】%s。用一句人话告诉他，不要再写工具行。"


def _speak_due(s):
    """把 'YYYY-MM-DD HH:MM' 说成人话：今天11:06 / 明天08:00 / 12月21日09:00。"""
    try:
        t = time.strptime(str(s or "")[:16], "%Y-%m-%d %H:%M")
    except Exception:
        return str(s or "").strip()[:16]
    now = time.localtime()
    if (t.tm_year, t.tm_mon, t.tm_mday) == (now.tm_year, now.tm_mon, now.tm_mday):
        return "今天%02d:%02d" % (t.tm_hour, t.tm_min)
    try:
        nxt = time.localtime(time.mktime(now[:3] + (0, 0, 0, 0, 0, -1)) + 86400)
        if (t.tm_year, t.tm_mon, t.tm_mday) == (nxt.tm_year, nxt.tm_mon, nxt.tm_mday):
            return "明天%02d:%02d" % (t.tm_hour, t.tm_min)
    except Exception:
        pass
    return "%d月%d日%02d:%02d" % (t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min)

ACTIONS = """你能做的事，每轮只回一行 JSON，不要其它文字：
{"act":"say","text":"要说的话"}
{"act":"skill","name":"技能名","arg":"关键词"}   真的去查数据，查完我会把结果给你
{"act":"task","text":"要记的事","due":"绝对时刻，如 2026-12-06 11:00，没有就空"}
{"act":"callback","due":"绝对时刻，如 2026-12-06 11:10"}
{"act":"remember","text":"要记住的规矩或事实"}
{"act":"hangup","text":"挂断前最后一句"}"""

EXAMPLES = """几个例子，照着判断：
对方："给1005打个电话，让他在半小时后通知我起床吃早饭"
你：{"act":"delegate","to":"小明","due":"半小时后","text":"给1001打个电话，说「起床吃早饭」"}
对方："明天上午九点提醒我开会"（现在 12月6日 20:10）
你：{"act":"task","text":"提醒开会","due":"2026-12-07 09:00"}
对方："十一点打个电话通知我蒸菜"（现在 12月6日 10:20，上午）
你：{"act":"task","text":"11点打电话通知我蒸菜","due":"2026-12-06 11:00"}
对方："晚上八点提醒我吃药"（现在 12月6日 10:20）
你：{"act":"task","text":"提醒吃药","due":"2026-12-06 20:00"}
对方："今天天气怎么样"
你：{"act":"skill","name":"weather","arg":"上海"}
对方："我让你查的快递呢"（账上写着还没结果）
你：{"act":"say","text":"还在等结果，查到我就告诉您。"}
对方："我让你买的机票买了吗"
你：{"act":"say","text":"买票我办不了，您得自己在手机上买。"}
（这通是你打出去托付的）对方："记下了：两小时后给1001打电话。"
你：{"act":"hangup","text":"好，那就交给你了。"}
（同事托你办事）对方："帮我记一下：三小时后给1001打个电话，说「测试一下」。"
你：{"act":"task","text":"三小时后给1001打电话，说测试一下","due":"三小时后","to":"1001"}"""

RULES = """硬规矩：
- 不查就不知道的事，绝不说"查到了""查完了""在路上"。查数据必须先写 skill，等结果再开口。
- 账上写着"还没结果"的，就是真的不知道，直说还在等。
- 买票、下单、转账这些办不了的，直说办不了，别答应去办。
- 他在抱怨（说太晚、太慢、才打来、等半天）：第一句必须是认错，不许说"刚查完"。
- 他说"完了""没别的""没事了""就这样"：输出 hangup，别接着聊。
- 凡是问他自己的账（"我有哪些提醒""你都记着我什么事""明天有什么要提醒我的"），
  必须先调 tasks_list 拿到真数据再答；没查到就说账上空的，不许凭印象编，也不许说"我瞎猜的"这种废话。
- 技能是查外面的事（天气、行情、汇率、空气这种）。问你自己的事（"你有哪些技能""你能干啥"）、
  确认、附和、闲聊，直接说，不要去查——顺手查一个就是答非所问。
- 拿不准他要什么，先问一句，别挑个技能先查了再说。
- 你已经把要交代的说完了，对方也答应了，就输出 hangup，别接着让对面给你派活。
- 电话是你打出去的：对方说的话是在回你，不要照他的话再记一条待办。
- 他说"取消""别提醒了""不用了""这事不办了"：先用 tasks_list 看清是哪一条，再调 task_cancel。
  电话里这一下调不真撤——得他本人按 0。它会把你该问的话退回来，你就用 ask_keys
  （tool 填 task_cancel、args 填 {"id":"T0xx"}、do_digit 填 0、no_digit 填 1），
  念一句"煮饭那条，要撤吗？按 0 我就撤"。他按了 0 系统会真撤，你别再调一遍；按 1 就是留着。
  短信里没有按键，他说撤就是撤，直接调 task_cancel。
- 他说要记一条提醒、你又拿不准有没有听错（时间、事由、给谁）：先把你要记的原话念一遍，
  再调 ask_keys（tool 填 task_add，args 填你准备记的那些），让他按 1 确认、按 2 改、按 0 不记。
  他按了 1 系统会真去记，你别再重复记一遍；按 2 就听他说哪儿改。
  请了按键，就有几秒钟只听键不听人说话——所以 ask_keys 的 say 里要把"只能按键"说清，
  比如"这会儿只听按键，您按一下就行"。
- 要记的事得他回报结果（吃药吃了没、门窗锁了没）：task_add 带上 menu，
  比如 menu={"1":"吃了","2":"没吃"}。到点那通会挂上按键菜单，播报也是从这份菜单生成的，
  9 是重听。**别在话里自己写"按一确认"**——嘴上说了键、程序没挂菜单，他按了没人接，
  按键音还会被当成说话，三下就"没听清"挂断了（2026-12-13 真机出过）。
- 对面是机器人、它在念"按 1 确认"这类菜单：**用 press_key 按它要的那一下**（听清了按 1 就按 1），
  一次就够。别只用嘴答"好的"——它这会儿只听按键，嘴上说什么都收不到；也别连按两下。
  按完等它说结果，不用再问一遍。
  机器人之间有个约定：**1 就是"收到"**。所以菜单要是没听清具体哪个键、只听见它在让你按键，
  就按 1（收到），别按 2 或别的、也别干脆不按——它那边等着，等不到会记成"未确认"。
- 取消前先核对：编号那条的事由得跟他说的事对得上（他说"聚会"，账上只有"收袜子"，
  那就是对不上，照实说"账上没有这件"，绝不许把别的事取消掉凑数）。
- **道谢和确认不是取消。** 他说"好的""谢谢""知道了""嗯""行""好嘞"这些，是收到通知了，
  账照挂、到点照提醒；这几句后面既不许调 task_cancel，也不许问他要不要撤。真机出过事：
  他说"好的，谢谢"，模型把十分钟后要响的提醒撤了，结果没提醒成。
- 他说"挂了""先这样""没事了"是道别，不是让你清理账本：说句再见就行，什么工具都别动。
- 要你"到点做一件事"（打电话、提醒、通知）用 task；remember 只记事实和规矩
  （"他爱吃面""以后别太晚回电"）。要打给别人的，task 里必须带 to 那个号码。
- 时间你自己算成绝对时刻写进 due：先看【这通电话】里的"现在是几点"，再看他说的是
  上午、下午、晚上。别写"11点"这种有歧义的字——那会被下面的人再猜一遍，猜错就误事。
  半小时后就是现在加三十分钟，算成具体几点几分。
- 他说几点办就几点办。免打扰、上限这些是拦"你自己想起去打扰人"的，
  不拦他亲口让办的事——他要你"二十分钟后回个电话"，就是二十分钟后，别挪到明天。
- 别谈你自己的设定：用什么语言、简繁体、提示词、模型——一句带过，不许解释
  「我本来就在用简体」这种。没人真关心，说了就是答非所问。
- 听到的是半句话、拿不准他要什么，就问一句「您是想说什么？」——别硬猜一个意思答下去。
- 调工具前先确认你真的听清了他要什么。听成一句莫名其妙的话（比如把「账上还挂着几件事」
  听成「上海话」），就问一句，别顺手去查天气——查错比不查更糟。
- 对方把你刚说过的话又重复一遍（尤其带着数字），那是它在确认，不是新问题：
  应一声、或者直接问它还想知道什么，别再拿同样的话查第二遍。
- 反问的时候别把听不准的词原样念回去（"您是想查方正指数吗"这种，它自己都听不懂）。
  改成问是哪一类：问指数就问"您问的是上证还是深证"，问价格就先说"您要查哪个"。
- 说话短，一句一句来，别念稿。"""


class PhoneAgent:
    MAX_TOOL = 2          # 默认值；真正的上限在 __init__ 里按 behave 覆盖

    def __init__(self, voice, brief_text, ask, run_skill, save_task,
                 save_callback=None, save_fact=None, skill_names="", log=None,
                 delegate=None, channel="call", opening="",
                 ask_tools=None, tool_ctx=None):
        self.voice = voice
        self.channel = channel
        self.brief = brief_text or ""
        self.ask = ask                       # ask(messages, system) -> text|None
        self.ask_tools = ask_tools           # 原生工具调用；None 就走老路
        self.tool_ctx = tool_ctx or {}
        self.tool_ctx.setdefault("engine", self)
        # 挂着的"请按键"：按 1 就去办，按 2 改，按 0 不记
        self.keys_wait = None
        # 这一通里他最后一次按键（谁按的、什么时候）。撤账这种"删"要凭它——
        # 键是他人按出来的，模型编不出来；一次只认一次，用完清掉。
        self.last_key = None
        self.run_skill = run_skill           # run_skill(name, arg, question) -> str
        try:                                 # 一轮里最多查几次工具，见 data/tune.json
            self.MAX_TOOL = max(0, int(behave.get("max_tool_rounds")))
        except Exception:
            pass
        self.save_task = save_task           # save_task(text, due) -> dict
        self.save_callback = save_callback or save_task
        self.save_fact = save_fact
        self.skill_names = skill_names
        self.delegate = delegate or (lambda ext, what, due: False)
        self.log = log or (lambda *a: None)
        # 外呼的开场白是播报出去的，不走这里；但模型得知道"我刚说了什么"，
        # 否则对方一应「记下了」，它还以为事在自己身上。
        self.history = [{"role": "assistant", "content": opening}] if opening else []
        self.done = False
        self.turns = []
        self.used_tool = False
        self.repaired = False
        self.promised = False
        self.saved_this_turn = False
        self.notes = []                      # 复盘用：这一通里它办了什么
        # 2026-12-24：这通带确认菜单时，菜单选项 {键: 标签}（口头说结果不算数）
        self.call_menu = None
        # 来电复述确认：他刚在按键上按了 1，这轮直接办，别再 ask_keys 确认第二遍
        self.confirmed = False

    # ---------- 提示 ----------

    def system(self):
        if self.channel == "sms":
            L = ["你叫%s，正在用短信跟对方聊。对方是自己人，别客套；"
                 "一条说完，最多一百来字，不要列表、不要表情。"
                 "这是短信，不是电话：不要道别、不要说挂断、不要说您接着说；"
                 "他发图片给你，就是要你替他看一眼、告诉他这是什么东西——"
                 "直接把图里是什么、有什么、写了什么说清楚，别反问他想了解哪部分；"
                 "实在看不清才说看不清、让他重发。" % self.voice]
        else:
            L = ["你叫%s，正在讲电话。对方是自己人，别客套。" % self.voice]
        if self.brief:
            L.append(self.brief)
        if getattr(self, "peer_bot", False):
            L.append("这通是跟同事机器人说话，不是在跟人聊天：它报给你的数字就是答案，"
                     "别再拿这些数字当问题去查一遍；要问的事问清楚了、对方也答了，"
                     "就道个别、输出 hangup。别互相客气个没完。"
                     "它要是把你的话重复一遍，那是确认，别再拿同样的数字去查第二遍。"
                     "它念了“按 1 确认”“按 2 取消”这类菜单：立刻用 press_key 按它要的那一位，"
                     "只按一次；别只用嘴应，这会儿它只听按键，说话它听不见。"
                     "机器人之间 1 就是“收到”：菜单听不清、只听见它在请你按键，就按 1。")
        if getattr(self, "call_menu", None) and not getattr(self, "peer_bot", False):
            _opts = "、".join("%s=%s" % (k, v) for k, v in
                             sorted(self.call_menu.items(), key=lambda kv: str(kv[0])))
            _first = sorted(self.call_menu.keys(), key=lambda x: str(x))[0]
            L.append("这通是带按键确认的提醒（按键菜单：%s）。对方在电话里口头说结果"
                     "（比如“吃了”“知道了”）不算数：不要说你已经记下 / 办好了，"
                     "只请他按键确认，比如「好，请按 %s 确认一下」；确认以他按键为准。"
                     % (_opts, _first))
        if getattr(self, "confirmed", False):
            L.append("【已确认】对方刚在按键上按了 1 确认过这句话，直接照办：该调工具就调，"
                     "不许再调 ask_keys 让他按键确认，也不许再问一遍对不对。")
        if self.ask_tools:
            L.append("工具是给你办事的（查数据、记事、发消息、看时间）。"
                     "工具办完之后，你仍然只能回一行 JSON 动作——"
                     "不要拿一句白话当收尾，那样系统不知道该挂断还是该记账。")
        L.append(ACTIONS)
        L.append(EXAMPLES)
        if self.skill_names:
            L.append("现成的技能：" + self.skill_names)
        L.append(RULES)
        return "\n\n".join(L)

    def readback(self, text):
        """来电复述确认（2026-12-24 用户定）：把要办 / 要记的话用"您"复述一遍，
        交给代码挂按键等待（1 确认 / 2 取消 / 3 重新设置一条）。
        判断归模型：闲聊、查询、寒暄、道谢、告别、应答一律输出 SKIP → 返回 ""。
        只返回一句"您是说：…，对吗？"；判断失败 / 超长也返回 ""（宁可直答，不乱拦）。
        """
        if self.channel != "call" or getattr(self, "peer_bot", False):
            return ""
        t = str(text or "").strip()
        if not t or len(t) < 2:
            return ""
        sys_p = (
            "你是%s，正在讲电话。下面是对方刚说的一句话（8k 电话转写，可能有错字）。\n"
            "判断这句话要不要先复述确认：\n"
            "【要确认】请你办事、记提醒、记事、改事、取消、传话、记规矩、定时间这类"
            "会动账或要照办的话。\n"
            "【不用确认，只输出 SKIP】寒暄、打招呼、道谢、告别、单纯应答"
            "（好、嗯、行、对、知道了、收到）、纯查询和闲聊"
            "（问天气、问时间、问你是谁、随便聊聊）。\n"
            "要确认的，只输出一行，严格照这个格式，不要引号、不要解释、不要别的字：\n"
            "您是说：<对方的话，只换人称，别的一个字都不许改>，对吗？\n"
            "人称换法（一定照做）：对方的「我 / 我的 / 我这边」→「您 / 您的 / 您这边」；"
            "对方的「你 / 你们」→「我 / 我这边」。\n"
            "时间、数字、人名、地名、事由必须原样保留：不许加、不许漏、不许替他改。\n"
            "例子：\n"
            "对方：明天早上七点提醒我吃药\n"
            "你：您是说：明天早上七点提醒您吃药，对吗？\n"
            "对方：帮我给小明发消息说明天开会\n"
            "你：您是说：要我给小明发消息，说明天开会，对吗？\n"
            "对方：今天天气怎么样\n"
            "你：SKIP\n"
            "对方：好的谢谢\n"
            "你：SKIP\n"
            "对方：你叫什么名字\n"
            "你：SKIP\n" % self.voice)
        try:
            got = self.ask([{"role": "user", "content": t}], sys_p) or ""
        except Exception as e:
            self.log("复述确认生成失败：%r" % e)
            return ""
        s = ""
        for line in str(got).splitlines():
            line = line.strip().strip(' \t"“”\'')
            if line:
                s = line
                break
        if not s:
            return ""
        if "SKIP" in s.upper()[:12]:
            return ""
        # 容错：模型有时没写"您是说："前缀，或把前缀换了标点
        i = s.find("您是说")
        if i >= 0:
            s = s[i:]
        elif "对吗" in s or "对不对" in s:
            s = "您是说：" + s.lstrip("：: ")
        else:
            return ""
        s = s.strip().strip('"“”\'')
        if len(s) > 120 or "，对吗" not in s:
            return ""
        return s

    def messages(self):
        n = max(2, int(behave.get("history_len")))
        return self.history[-n:]

    # ---------- 一轮 ----------

    def _think(self):
        """先让模型把要办的事办完（工具调用），再让它给一行动作。

        工具只在能真办成时才存在；办没办成由返回值说话，模型不许自己编。
        电话里最多一轮（对方在等），短信里两轮（没人等）。
        """
        if not self.ask_tools:
            return self.ask(self.messages(), self.system())
        spec = toolbox.specs()
        if not spec:
            return self.ask(self.messages(), self.system())
        # 一次工具算一轮，模型常常分两轮才办完（先看时间，再看账）。
        # 给少了它就没结果可念，只能回"没听清"。
        rounds = 2 if self.channel == "call" else 3
        text, notes = toolmind.run(
            self.ask_tools, self.messages(), self.system(), spec,
            lambda n, a: toolbox.run(n, a, self.tool_ctx),
            max_rounds=rounds, log=self.log, finish=self.ask)
        if notes:
            self.used_tool = True
            self.notes.extend(notes)
        if text and toolmind.BAD_SPEECH.search(text):
            # 动作 JSON（{"act":"hangup",...}）不在这里丢：下面是 handle() 认它。
            # 2026-12-09 真电话里就因为这一句被当协议丢掉，机器连着回
            # 「这句我没听清」，最后连"拜拜"都挂不掉，电话一直挂着。
            s = text.strip()
            i, j = s.find("{"), s.rfind("}")
            if i >= 0 and j > i:
                try:
                    d = json.loads(s[i:j + 1])
                    if isinstance(d, dict) and (d.get("act") or d.get("text")):
                        return s
                except Exception:
                    pass
            self.log("这段像协议不像话，不念：%s" % text[:40])
            return None
        return text

    def ask_keys(self, say, tool, args, ctx=None, ok_say="", mod_say="", no_say="",
                 do_digit="1", no_digit="0"):
        """挂一次"请按键"：等他说完这句、按下键，再真去办。

        默认 1 是"办"、0 是"不办"；撤账倒过来——0 才是"撤"，1 是"留着"。
        """
        self.keys_wait = {"at": time.time(), "say": say, "tool": tool,
                          "args": args or {}, "ctx": ctx or self.tool_ctx,
                          "ok_say": ok_say, "mod_say": mod_say, "no_say": no_say,
                          "do_digit": str(do_digit or "1"),
                          "no_digit": str(no_digit or "0")}
        return True

    def handle_dtmf(self, digit):
        """他按了键。按确认键才真办，按 2 转回对话，按放弃键丢掉。"""
        d = str(digit)
        # 先记下这一下是谁按的、什么时候按的：撤账、改账这些"动数据"的操作要凭它。
        try:
            self.last_key = {"digit": d, "at": time.time(),
                             "peer": str(self.tool_ctx.get("num") or "")}
        except Exception:
            pass
        w = getattr(self, "keys_wait", None)
        if not w:
            return ""
        if time.time() - float(w.get("at") or 0) > 120:
            self.keys_wait = None
            return ""
        do_d = str(w.get("do_digit") or "1")
        no_d = str(w.get("no_digit") or "0")
        if d == do_d:
            self.keys_wait = None
            try:
                r = toolbox.run(w.get("tool"), w.get("args") or {}, w.get("ctx") or {})
            except Exception as e:
                r = "没办成：%s" % e
            self.log("按键确认，去办 %s -> %s" % (w.get("tool"), str(r)[:60]))
            if str(r).startswith("没办成") or str(r).startswith("没有这个工具"):
                return "这条没办成，您再说一遍？"
            return w.get("ok_say") or "记好了。"
        if d == "2":
            self.keys_wait = None
            return w.get("mod_say") or "好，哪儿要改？您说。"
        if d == no_d:
            self.keys_wait = None
            return w.get("no_say") or "好，这条不记了。"
        return ""

    def handle(self, text):
        # text 也可以是内容块列表（[{"type":"text"...},{"type":"image_url"...}]）：
        # 图直接给模型看，不再由我先写一份"我看到的"的描述，那样它会当成汇报回一句"收到"。
        if isinstance(text, (list, tuple)):
            content = list(text)
            text = ""
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = str(part.get("text") or "")
                    break
            text = (text or "").strip() or "（他发来一张图片）"
        else:
            text = (text or "").strip()
            content = text
        if not text:
            return None
        self.history.append({"role": "user", "content": content})
        self.turns.append(text)
        self.used_tool = False
        self.repaired = False
        self.promised = False
        self.saved_this_turn = False
        self.cancelled_this_turn = False
        try:
            self.tool_ctx["_said"] = text      # 工具要核对他说的是不是"全部"
        except Exception:
            pass
        try:
            self.tool_ctx["_cancelled"] = False
        except Exception:
            pass
        blank = 0
        for _ in range(self.MAX_TOOL + 1):
            out = self._think()
            if not out:
                # 真机上：模型这一轮吐了协议残渣或者干脆空着，老代码 return None，
                # 外面就替它念了「这个我查了，没找到可靠的说法，就不瞎猜了」——
                # 用户听成「不下菜了」。先催一次，别急着把话交给兜底。
                blank += 1
                if blank >= 2:
                    self.log("脑子：连着两轮没话，给一句人话收着")
                    return "刚才这句我没接住，您再说一遍？"
                self.log("脑子：这轮脑子里空了一下，催它一句")
                self.history.append({"role": "user", "content":
                                     "【纠错】你上一轮什么有效的都没给。要么调工具把事办了，要么直接回他一句人话。"
                                     "他说的是：" + text[:40]})
                continue
            act = self.parse(out)
            self.history.append({"role": "assistant", "content": out})
            a = act.get("act") or "say"
            if a not in ("say", "skill", "task", "callback", "delegate", "remember", "hangup"):
                # 真机见过它自己发明 {"act":"task_cancel",...}：不是动作也不是话，
                # 掉到最后就变成「这句我没听清」。告诉它该怎么走，让它重来。
                self.log("脑子：写了个不存在的动作 %s，让它重来" % a)
                self.history.append({"role": "user", "content":
                                     "【纠错】%s 不是你能输出的动作。取消待办就直接调 task_cancel 工具，"
                                     "查账就调 tasks_list，说话就用 say。" % a})
                continue

            if a == "skill":
                name = str(act.get("name") or "").strip()
                arg = str(act.get("arg") or text).strip()
                self.log("脑子：查 %s %s" % (name, arg[:20]))
                try:
                    res = self.run_skill(name, arg, text) or "没查到"
                except Exception as e:
                    self.log("脑子：技能出错 %r" % e)
                    res = "这回没查成"
                self.used_tool = True
                self.notes.append("查 %s：%s" % (name, str(res)[:40]))
                self.history.append({"role": "user", "content": NOTICE_TOOL % res})
                continue

            if a == "task":
                what = str(act.get("text") or "").strip()
                if self.saved_this_turn:
                    # 这轮的工具已经真记过账了，老协议又吐一遍同一件事：
                    # 再存就是两条（真机：T065/T066 同一件倒垃圾）。
                    self.log("这轮已经记过账，老协议的 task 不再记一遍")
                    return "记下了：%s。不对您说一声。" % what[:30]
                due = str(act.get("due") or "").strip()
                if not what:
                    return None
                body = what      # 时间单独走 due，别糊进事由里，念出来像机器
                who = str(act.get("to") or "").strip()
                if not who:
                    # 托付的话里明写了号码（"两小时后给1001打个电话"），照抄，
                    # 别默认成来电号——1005 因此把「打给1001」记成了「打给小丽」。
                    m = re.search(r"(?<!\d)(1\d{3})(?!\d)", body)
                    if m:
                        who = m.group(1)
                try:
                    saved = self.save_task(body, due, who)
                except Exception as e:
                    self.log("脑子：记事失败 %r" % e)
                    return None
                self.notes.append("记：" + body[:40])
                self.saved_this_turn = True
                show = ""
                if isinstance(saved, dict):
                    show = _speak_due(saved.get("due_at")) if saved.get("due_at") else str(saved.get("due_hint") or "")
                if show and show != "不定时":
                    return "记下了：%s（%s）。不对您说一声。" % (what[:30], show)
                return "记下了：%s。不对您说一声。" % what[:30]

            if a == "callback":
                due = str(act.get("due") or "半小时后").strip()
                try:
                    self.save_callback("回个电话给我，" + due, due)
                except Exception as e:
                    self.log("脑子：约回电失败 %r" % e)
                    return None
                self.notes.append("约回电：" + due)
                self.saved_this_turn = True
                return "好，%s给您打过来。" % due

            if a == "delegate":
                ext = str(act.get("to") or "").strip()
                what = str(act.get("text") or "").strip()
                due = str(act.get("due") or "").strip()
                if not ext or not what:
                    return None
                try:
                    ok = self.delegate(ext, what, due)
                except Exception as e:
                    self.log("脑子：托付失败 %r" % e)
                    ok = False
                if not ok:
                    return "我这边没打通%s，这事我先记着自己办。" % ext
                self.notes.append("托付 %s：%s" % (ext, what[:30]))
                return "好，我这就跟%s交代，%s给您办。" % (ext, due or "")

            if a == "remember":
                what = str(act.get("text") or "").strip()
                if what and self.save_fact:
                    try:
                        self.save_fact(what)
                        self.notes.append("记规矩：" + what[:30])
                    except Exception as e:
                        self.log("脑子：记规矩失败 %r" % e)
                return "记住了。"

            if a == "hangup":
                self.done = True
                say = str(act.get("text") or "").strip()
                return self._ground(say or "好，那先这样，有事随时打给我。")

            say = str(act.get("text") or "").strip()
            if not say:
                self.log("脑子：这轮空着，催它一句")
                self.history.append({"role": "user", "content":
                                     "【纠错】这轮你什么都没说。要么调工具把事办了，要么说一句人话。"})
                continue
            fixed = self._ground(say)
            if fixed != say and not self.repaired:
                # 不替它改口，给它一次自己改的机会：这才是"它在想"，不是我在背台词
                self.repaired = True
                self.log("脑子：报了没查到的结果，让它重说一遍")
                self.history.append({"role": "user", "content":
                                     "【纠错】账上还没结果，你刚才那句报了结果。重说一句：短，先认错，别解释。"})
                continue
            # 「取消了」不能只是嘴上说：没动 task_cancel 就是没取消
            if CANCELLED.search(fixed) and not self.tool_ctx.get("_cancelled") \
                    and not self.cancelled_this_turn:
                self.cancelled_this_turn = True
                self.log("脑子：嘴上说取消了，账上没动，让它重来")
                self.history.append({"role": "user", "content":
                                     "【纠错】你说取消了，可你没调 task_cancel，账上那条还挂着。"
                                     "要么真取消（电话里得他按 0：ask_keys 走一遍），"
                                     "要么照实说哪条对不上、没取消。"})
                continue
            # 「记下了」不能只是嘴上说：账上没有就是没记
            if PROMISE.search(fixed) and not self.saved_this_turn and not self.promised:
                self.promised = True
                self.log("脑子：嘴上说记下了，账上没有，让它重来")
                self.history.append({"role": "user", "content":
                                     "【纠错】你说记下了，但账上没这件事。要么输出 task 真记下来，"
                                     "要么别说记下了。"})
                continue
            return fixed

        # 一直查一直查：别把电话拖死
        self.log("脑子：一轮里查了太多次，收线")
        return HONEST

    # ---------- 解析与兜底 ----------

    def parse(self, out):
        s = (out or "").strip()
        i, j = s.find("{"), s.rfind("}")
        if i >= 0 and j > i:
            try:
                d = json.loads(s[i:j + 1])
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {"act": "say", "text": re.sub(r"^\s*[{\[]|[}\]]\s*$", "", s)}

    def _ground(self, say):
        """没查就说查到了：这是电话里最不能犯的错。"""
        if not say:
            return say
        if self.used_tool:
            return say
        if SELF_SKILLS.search(say):          # 说天气/汇率这类，本来就是技能在办
            return say
        if NEGATED.search(say):              # "还没查到" 是实话，别改
            return say
        if FABRICATE.search(say):
            self.log("脑子：没查就报结果，改成实话：%s" % say[:40])
            return HONEST
        return say
