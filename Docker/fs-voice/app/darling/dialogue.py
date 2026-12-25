"""一通电话里的对话状态机。

顺序：认人 -> 首通建档 / 打招呼 -> 判意图 -> 补槽 -> 验码 -> 落单 -> 回执。
所有状态都落在工单和档案里，电话断了能接着来。
"""
import re
import time

from . import demand
from . import auth, checklist, identity, policy, receipts, skills, store

YES = re.compile(r"^(对|是|好的|好|可以|行|没错|嗯|是的|没问题|就这样|确认)")
NO = re.compile(r"^(不对|不是|不|别|不用|改一下|算了|等等)")

BOOK = re.compile(r"订(个|一下|一)?(餐|位|桌)|餐厅|吃饭|饭店|定(个|一下)?(位|桌)")
TASK = re.compile(r"帮我|帮个|记一?下|记下|记住|记录|提醒我|安排|待办|任务|跟进|处理一下|交给你")
ASK_STATUS = re.compile(r"什么进度|办得怎么样|我的任务|有哪些事|还有什么没办|进度")
ASK_WHO = re.compile(r"你是谁|你叫什么|哪位|干什么的|什么用")
AUTH_HINT = re.compile(r"授权|验证码|支付码|查询码|密码|按码")
BYE = re.compile(r"再见|拜拜|挂了|没事了|就这样吧|完了|没别的|没啥事|没有了")
# 「回电话回的太晚了」不是让你再约一次，是在抱怨。先赔不是，别再排一遍。
COMPLAIN = re.compile(r"太晚|太慢|这么晚|这么慢|这么久|等半天|等这么|怎么回事|怎么才|现在才|才回")
# 「我让你查的快递呢」「那个事办了吗」：问进度，不是新派活，也不是闲聊
STATUSQ = re.compile(
    r"(让你|叫你|托你|让您|我让).{0,10}(呢|怎么样|办了吗|办了没|查了吗|查了没|好了吗|回话)"
    r"|办了吗|办了没|办好了吗|查了吗|查了没|有结果了吗|怎么样了|进度")
# 「半小时后打给我」「回个电话」「几点联系我」：这是要办的事，不是闲聊。
# 实测踩过：它答「收到，我记下了，半小时后给您打电话」，然后什么也没记。
CALLBACK = re.compile(
    r"(?:给我|给你|咱)\s*.{0,6}(?:打|回|拨|联系)\s*.{0,4}(?:电话|手机)"
    r"|回电|回个?电话|联系我|找我一下|打电话给我")
# 出现这些词，就是在派活，不该被「能查的」抢走
DELEGATE = re.compile(r"记一?下|记下|记住|提醒|安排|待办|跟进|交给你|帮我办|给.{0,6}说")
# 明确要求「学」：这不是查一次，是要它长出这个本事
LEARN = re.compile(r"学一?下|学会|学习|研究一下怎么|你得会|能不能学|自己去学")
# 想「知道点什么」，不是想「让世上变点什么」。这些先给技能试，试不动就说查完回电。
SHARE = re.compile(
    r"(?:把|将)?(?P<what>.{1,12}?)(?:那个)?(?:技能)?(?:发给|寄给|传给|发到|寄到|丢给)"
    r"(?P<who>.{2,8})")

INQUIRY = re.compile(
    r"查一?下|查查|帮我查|帮我搜|搜一下|搜搜|问一下|看看|"
    r"几点|多少钱|什么价|价格|几号|多远|多久能到|怎么走|"
    r"航班|飞机|机票|高铁|动车|火车|车次|票还有|余票|"
    r"天气|气温|温度|下雨|冷不冷|热不热|穿什么|"
    r"汇率|股价|金价|油价|快递|单号|物流|"
    r"新闻|路况|限行|营业时间|开门了|附近|地址|电话多少"
)

# 常见姓氏（百家姓全表 + 常见复姓）。识别出来的"名字"首字不沾姓氏，基本就是幻觉
SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章"
    "云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常"
    "乐于时傅皮卞齐康伍余元卜顾孟平黄和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅"
    "庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡"
    "凌霍虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚程嵇邢滑裴"
    "陆荣翁荀羊惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓牧隗山谷车侯宓蓬全郗班仰秋"
    "仲伊宫宁仇栾暴甘厉戎祖武符刘景詹束龙叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓"
    "蔺屠蒙池乔阴胥能苍双闻莘党翟谭贡劳逄姬申扶堵冉宰郦雍桑桂濮牛寿通边扈燕冀郏浦尚"
    "农温别庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘匡国文寇广禄"
    "阙欧沃利蔚越夔隆师巩聂晁勾敖融冷訾辛阚那简饶空曾毋沙乜养鞠须丰巢关蒯相查后荆红"
    "游竺权逯盖益桓公"
)
SURNAMES_COMPOUND = ("欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "尉迟", "公孙",
                     "慕容", "长孙", "令狐", "宇文", "司徒", "夏侯", "端木", "独孤",
                     "南宫", "西门", "百里", "呼延", "梁丘", "左丘", "东郭", "申屠")
GARBAGE_NAME = re.compile(r"按赞|点赞|订阅|转发|打赏|字幕|栏目|观看|频道|欢迎|谢谢")


def _looks_like_name(name):
    """名字要过三关：像人叫的、带姓、不是模型幻觉词。"""
    if not name or len(name) > 4:
        return False
    if GARBAGE_NAME.search(name):
        return False
    if len(name) >= 2 and (len(set(name)) == 1 or name[0] == name[1]):
        return False
    if name[:2] in SURNAMES_COMPOUND:
        return True
    return name[0] in SURNAMES


def _is_yes(t):
    return bool(YES.search((t or "").strip()))


def _is_no(t):
    return bool(NO.search((t or "").strip()))


class Engine:
    def __init__(self, number, voice_name="达令", llm=None, on_event=None,
                 outbound=None, on_async=None, on_learn=None, on_lookup=None,
                 on_share=None, on_callback=None, on_status=None):
        self.number = number
        self.voice = voice_name
        self.llm = llm
        self.on_event = on_event or (lambda kind, payload: None)
        self.outbound = outbound or {}
        self.on_async = on_async
        self.on_learn = on_learn
        self.on_lookup = on_lookup
        self.on_share = on_share
        self.on_callback = on_callback
        self.on_status = on_status
        self.pid, self.why = identity.resolve(number)
        # 陌生号当场建档绑号：这样即便这次没聊成，下次也不会再从"你是谁"开始
        self.fresh = False
        if not self.pid and number and self.why == "unknown":
            try:
                self.pid = identity.provision(number)
                self.fresh = True
            except Exception:
                self.pid = None
        self.auth = auth.CallAuth(self.pid) if self.pid else None
        self.ticket = checklist.open_for(self.pid) if self.pid else None
        self.state = "idle"
        self.history = []
        self.guest = {"name": "", "window": "", "title": ""}
        self.retry = 0
        self.turns = 0
        self.notes = []
        self.agent = None        # 开了新脑子就挂在这儿，它先接话

    # ---------- 开场 ----------

    def opening(self):
        if self.outbound.get("text"):
            self.state = "idle"
            return self.outbound["text"]
        if not self.pid:
            self.state = "idle"
            return "您好，我是%s。有什么可以帮您？" % self.voice
        if not identity.get_person(self.pid).get("onboarded"):
            name = identity.get_person(self.pid).get("name") or ""
            if not name:
                # 只问这一句。姓名以外的（作息、自称）后面顺手记，别一上来就查户口
                self.state = "guest_name"
                if self.fresh:
                    return "您好，我是%s。第一次跟您通话，怎么称呼您？" % self.voice
                return "您好，我是%s。上回没记全，怎么称呼您？" % self.voice
        identity.touch(self.pid)
        name = identity.greeting_name(self.pid)
        hello = "%s您好，我是%s。" % (name, self.voice) if name else "您好，我是%s。" % self.voice
        if self.ticket:
            left = checklist.pending_items(self.ticket)
            if left:
                self.state = "slot"
                return hello + "上次还有%s没确认，现在补一下好吗？%s" % (
                    "、".join(i.get("q", "") for i in left[:3]),
                    left[0].get("ask") or "先说说%s？" % left[0].get("q"))
            # 槽位齐了但还差最后确认（上次没验码或没说完），接着确认，不重头问
            self.state = "confirm"
            return hello + self._readback()
        self.state = "idle"
        return hello + "有什么可以帮您？"

    # ---------- 收到一句话 ----------

    def preface(self, text):
        """开口前那句垫场话。只有空闲时才算随口问一句能查的。"""
        if self.state != "idle":
            return ""
        if DELEGATE.search(text):
            return ""
        s = skills.match(text)
        return s.say_wait if s else ""

    def _try_skill(self, text):
        if DELEGATE.search(text):
            return None
        s = skills.match(text)
        if not s:
            # 没本事接住就记账：攒多了自学线程自己去学这块
            demand.note(text, peer=getattr(self, "peer", ""), channel="call")
            return None
        try:
            out = s.run(text, on_async=self.on_async, pid=self.pid)
        except Exception as e:
            self.on_event("skill_error", {"skill": s.name, "err": str(e)[:200]})
            return None
        self.on_event("skill_run", {"skill": s.name, "mode": out.get("mode"),
                                     "ms": out.get("ms"), "text": text[:60]})
        return out.get("text") or None

    def _want_share(self, what, who):
        """把技能寄给同事：找我这个实例的同事名单，找不到就直说。"""
        who = re.sub(r"[。！!，,、]+$", "", (who or "").strip())
        what = (what or "").strip()
        if not self.on_share:
            return "我这儿没接寄东西的地方，先算了吧。"
        try:
            say = self.on_share(what, who)
        except Exception as e:
            self.on_event("share_error", {"err": str(e)[:200]})
            return "没寄出去，等我回头再看看。"
        self.on_event("share_request", {"what": what, "who": who,
                                        "say": (say or "")[:60]})
        return say or "没寄出去，等我回头再看看。"

    def _want_learn(self, text):
        """不装懂：没这本事就说没这本事，然后真去学。"""
        if not self.on_learn:
            return "我倒是想学，可这会儿没有学的地方。"
        try:
            self.on_learn(text)
        except Exception as e:
            self.on_event("learn_error", {"err": str(e)[:200]})
            return "记下了，回头我试试。"
        self.on_event("learn_request", {"text": text[:60]})
        return "行，我去学一下，学会了跟您说。"

    def _defer_inquiry(self, text):
        """打听一件事：先当场查，查得到就回；查不到再认下来，说回头回电。"""
        if self.on_lookup:
            try:
                got = self.on_lookup(text)
                if got:
                    self.on_event("lookup_hit", {"text": text[:60], "answer": got[:60]})
                    return got
            except Exception as e:
                self.on_event("lookup_error", {"err": str(e)[:200]})
        if self.on_async:
            try:
                self.on_async(None, text, "")
            except Exception as e:
                self.on_event("skill_defer_error", {"err": str(e)[:200]})
        self.on_event("skill_defer", {"text": text[:60]})
        return "这个我得查一下，查完给您回电话。"

    def handle(self, text):
        text = (text or "").strip()
        self.turns += 1
        if not text:
            return "我没听清，请再说一遍。"
        if self.state.startswith("guest_"):
            return self._guest(text)
        if self.state == "slot":
            return self._slot(text)
        if self.state == "confirm":
            return self._confirm(text)
        if self.state == "await_code":
            return "麻烦您在拨号键上按一下支付码，六位，按完我就办。"
        # 判断只归模型：有脑子就只走脑子。它这一轮答不出来，就如实说没听清，
        # 再往下走就是"关键词→死话术"——那是在替它思考，用户明确不要（2026-12-06）。
        if self.agent is not None and self.state == "idle":
            got = None
            try:
                got = self.agent.handle(text)
            except Exception as e:
                self.on_event("agent_error", {"err": str(e)[:160]})
            if not got:
                return "这句我没听清，您再说一遍？"
            if getattr(self.agent, "done", False):
                self.state = "ending"
            return got
        if AUTH_HINT.search(text):
            return self._ask_code("execute")
        if BYE.search(text):
            self.state = "ending"
            return "好，那先这样，有事随时打给我。"
        if ASK_WHO.search(text):
            return "我是%s，能记事、到点提醒、传话，也能上网帮您查点东西。" % self.voice
        if ASK_STATUS.search(text):
            return self._status()
        # 问上次让办的事：去翻账本，别糊一句「我记下了」
        if self.state == "idle" and self.on_status and STATUSQ.search(text):
            try:
                got = self.on_status(text)
            except Exception as e:
                self.on_event("status_error", {"err": str(e)[:120]})
                got = ""
            if got:
                return got
        # 抱怨晚、抱怨慢：先认下来，别把它当成又约一次回电
        if self.state == "idle" and COMPLAIN.search(text):
            return "对不住，回晚了。您说，我听着。"
        # 约回电：这是唯一"说了必须真办"的闲聊陷阱，先拦下来落成待办
        if self.state == "idle" and self.on_callback and CALLBACK.search(text):
            try:
                said = self.on_callback(text)
            except Exception as e:
                self.on_event("callback_error", {"err": str(e)[:120]})
                said = ""
            if said:
                return said

        # 「把这个技能发给小明」是同事之间的事，先办，别当成查询或派活
        if self.state == "idle":
            m = SHARE.search(text)
            if m:
                return self._want_share(m.group("what"), m.group("who"))
        # 「你学一下」是让它长本事，不是查一次，得排在查询前面
        if self.state == "idle" and LEARN.search(text):
            return self._want_learn(text)
        # 能当场查的就当场查，别把「今天天气」也记成一条待办
        if self.state == "idle":
            hit = self._try_skill(text)
            if hit:
                return hit
            # 技能接不住，但这是一句打听，不是派活：别反问你「要办什么」
            if not DELEGATE.search(text) and INQUIRY.search(text):
                return self._defer_inquiry(text)
        # 对面是机器人同事（peer_agent）时，不把它的每句话都当成派活来建单。
        # 实测：它回一句「我记下了明天九点开会」，这边就开了个餐厅订座的单子，
        # 接着两边你一句我一句问「草稿？」——那是流程在自转，不是对话。
        if BOOK.search(text) and not getattr(self, "peer_agent", False):
            return self._start("restaurant_booking", text)
        if TASK.search(text) and not getattr(self, "peer_agent", False):
            return self._start_task(text)
        return self._chat(text)

    # ---------- 首通建档 ----------

    def _guest(self, text):
        """首通只问一句称呼。问不出来就不问了——识别不准的时候硬问三遍最烦人。"""
        if self.state != "guest_name":
            self.state = "idle"
            return "您说。"
        raw = text.strip("，。 ")
        name = re.sub(r"^(我叫|我是|叫我|名字是|我姓|姓)", "", raw).strip("，。 ")
        # 只留汉字/字母：括号、数字、标点一定是识别噪声
        name = re.sub(r"[^\u4e00-\u9fa5A-Za-z]", "", name)[:4]
        # 识别噪声的典型长相：空、一个字叠着重复、开头两字相同、首字不沾姓氏
        bad = not _looks_like_name(name)
        if bad:
            self.retry += 1
            if self.retry >= 2:
                self.state = "idle"
                return "信号有点糊，回头再说名字。您先说要办的事。"
            return "没听清，您贵姓？"
        if len(name) == 1:
            name = name + "先生"
        p = identity.get_person(self.pid)
        identity.upsert_person(self.pid, {**p, "name": name, "display_name_at_call": name,
                                          "onboarded": True})
        identity.add_entry(self.pid, "fact", "name", name, source="call:%s" % self.number)
        self.on_event("profile_new", {"person": self.pid, "name": name})
        self.state = "idle"
        return "记下了，%s。您说，要我办什么？" % name

    # ---------- 起一单 ----------

    def _start(self, ttype, text):
        tpl = checklist.template(ttype) or {}
        tk = checklist.build_ticket(ttype, text, requester={"id": self.pid, "kind": "human"},
                                    target={"id": self.pid, "kind": "human"})
        checklist.save(tk)
        self.ticket = tk
        self.state = "slot"
        first = checklist.next_item(tk)
        self.on_event("ticket_open", {"ticket": tk["id"], "intent": text})
        if not first:
            return "好，我这就办。"
        return "行。%s" % (first.get("ask") or "先说说%s？" % first.get("q"))

    def _start_task(self, text):
        tk = checklist.build_ticket("task", text, requester={"id": self.pid, "kind": "human"},
                                    target={"id": self.pid, "kind": "human"},
                                    slots=[{"key": "what", "label": "要办的事", "ask": "您说，什么事？",
                                            "required": True, "answer": None}])
        checklist.save(tk)
        self.ticket = tk
        self.state = "slot"
        return "好，您说，什么事？"

    # ---------- 补槽 ----------

    def _slot(self, text):
        tk = self.ticket
        item = checklist.next_item(tk) if tk else None
        if not item:
            return self._wrap_up()
        key = item.get("key")
        val = checklist.parse_slot(key, text)
        if val is None:
            self.retry += 1
            if self.retry >= 2:
                checklist.mark_unknown(tk, item["seq"])
                self.retry = 0
                nxt = checklist.next_item(tk)
                self.state = "slot" if nxt else "confirm"
                return "没关系，先放着。%s" % (
                    (nxt.get("ask") or "那%s？" % nxt.get("q")) if nxt else self._readback())
            return "我没听准，%s" % (item.get("ask") or "再说一次%s？" % item.get("q"))
        checklist.answer(tk, item["seq"], val)
        self.retry = 0
        nxt = checklist.next_item(tk)
        if nxt:
            return "好，%s。%s" % (val, nxt.get("ask") or "那%s？" % nxt.get("q"))
        self.state = "confirm"
        return self._readback()

    def _readback(self):
        s = checklist.summary(self.ticket)
        return "我重复一下：%s，对吗？" % (s or "就这样")

    def _confirm(self, text):
        if _is_no(text):
            self.state = "slot"
            for i in self.ticket.get("items", []):
                if i.get("state") == "done":
                    i["state"] = "pending"
                    break
            checklist.save(self.ticket)
            item = checklist.next_item(self.ticket)
            self.state = "slot"
            return "那您说，%s" % (item.get("ask") if item else "哪里要改？")
        if not _is_yes(text):
            return "您说：“对”，我就照这个办。"
        return self._commit()

    def _commit(self):
        """按后果分档：能自主的直接办，要请示的才验码。

        层级定找谁，后果定要不要找 —— 事事验码等于让上级当人肉验证器。
        """
        from . import org
        tk = self.ticket
        external = tk.get("type") != "task"      # 订餐这类是替人对外承诺
        tier, reason = org.classify({
            "pid": self.pid,
            "text": tk.get("intent", ""),
            "external": external,
            "reversible": not external,
        })
        tk["decision"] = {"tier": tier, "reason": reason, "by": self.pid}
        checklist.save(tk)
        org.journal({"kind": "decide", "ticket": tk.get("id"), "tier": tier, "reason": reason})

        if tier == "hold":
            self.state = "idle"
            return "这事我不能办。%s，我先停下，等您回话。" % reason
        if tier == "auto":
            return self._finalize("auto")
        if tier == "notify":
            return self._finalize("notify")
        # ask：要授权才动
        if self.auth and self.auth.unlocked("execute"):
            return self._finalize("ask")
        return self._ask_code("execute")

    def _ask_code(self, kind):
        if not self.auth:
            return "我这儿还没您的授权记录，回头让管事的给您设一个。"
        if not auth.has_code(self.pid, kind):
            return "您还没设%s，这事我先记下来，回头提醒您设一下。" % ("支付码" if kind == "execute" else "查询码")
        locked, _ = auth.is_locked(self.pid, kind)
        if locked:
            return "码锁住了，得等一会儿或从后台解，我先记下这事。"
        self.auth.start(kind, "")
        self.state = "await_code"
        if kind == "execute":
            return "这事要动真格的，麻烦您按一下支付码，六位。开着免提的话，旁边人听得见按键音。"
        return "麻烦您按一下查询码，六位。"

    def _finalize(self, tier="ask"):
        tk = self.ticket
        tk["state"] = "ready"
        checklist.save(tk)
        payload = {"id": tk["id"], "text": tk.get("intent", ""), "type": tk.get("type"),
                   "items": tk.get("items"), "person": self.pid, "summary": checklist.summary(tk),
                   "tier": tier}
        self.on_event("task_new", payload)
        r = receipts.build(tk, "confirmed", quote="", to={"id": self.pid})
        receipts.save(r)
        self.on_event("receipt", {"ticket": tk["id"], "text": receipts.readable(r)})
        checklist.close(tk)
        self.ticket = None
        self.state = "idle"
        if tier == "auto":
            self.on_event("journal_auto", {"ticket": tk["id"], "what": tk.get("intent", "")})
        # 电话里就复述一句，短到不啰嗦：说清"记的是什么"，剩下交给短信那条回执。
        _s = checklist.summary(tk) or (tk.get("intent") or "")
        if len(_s) > 30:
            _s = _s[:30] + "…"
        return "记下了：%s。不对您说一声。" % _s

    # ---------- 按键 ----------

    def handle_dtmf(self, digit):
        if self.state != "await_code" or not self.auth:
            return ""
        st, info = self.auth.feed(digit)
        if st == "collect":
            return ""
        if st == "ok":
            self.state = "idle"
            if self.ticket:
                # 码通过了，直接把事办掉，别让人再复述一遍
                return "好，验证过了。" + self._finalize()
            return "好，验证过了。"
        if st == "fail":
            if info == "locked":
                self.state = "idle"
                return "码锁了，得等一会儿。这事我先记下，回头提醒您。"
            left = getattr(self.auth, "left", None)
            return "码不对，再按一次。"
        return ""

    # ---------- 其他 ----------

    def _status(self):
        if not self.ticket:
            return "您这边没有没办完的事。"
        left = [i.get("q") for i in checklist.pending_items(self.ticket)]
        return "有一单还在办：%s，还差%s。" % (self.ticket.get("intent", "一件事"),
                                          "、".join(left) if left else "最后确认")

    def _wrap_up(self):
        self.state = "confirm"
        return self._readback()

    def _chat(self, text):
        self.history.append({"role": "user", "content": text})
        reply = None
        if self.llm:
            try:
                reply = self.llm(self.history)
            except Exception:
                reply = None
        if not reply:
            # 以前这里是「嗯，您说的我记下了。还有别的吗？」——模型一挂，整通电话
            # 逐句都是这句，等于嘴上答应、什么都没记（12-05 用户："跟个傻子一样"）。
            reply = "这句我没听明白，您换个说法？"
        self.history.append({"role": "assistant", "content": reply})
        if len(self.history) > 8:
            self.history = self.history[-8:]
        return reply

    def closing_event(self):
        """通话结束时的收尾：未完成的记一笔，别丢。"""
        out = {}
        if self.ticket and self.ticket.get("state") not in ("done", "cancelled"):
            left = [i.get("q") for i in checklist.pending_items(self.ticket)]
            out["ticket_open"] = {"id": self.ticket.get("id"), "left": left}
            r = receipts.build(self.ticket, "partial", quote="", to={"id": self.pid},
                               next_action="下次来电接着问：" + "、".join(left))
            receipts.save(r)
            out["receipt"] = receipts.readable(r)
        if self.pid:
            self.on_event("call_summary", {"person": self.pid, "turns": self.turns,
                                           "ticket": (self.ticket or {}).get("id")})
        return out
