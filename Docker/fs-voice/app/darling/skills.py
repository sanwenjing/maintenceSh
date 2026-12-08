"""技能：让达令在电话里当场把「能查的」查了。

一份技能一个 json，放在 data/skills/ 下。声明五样东西：怎么匹配、调哪个地址、
两个时间预算、三句台词、结果怎么取名。

运行时按实测延迟分流，不靠人记哪个技能快哪个慢：

    instant   soft 秒内回来        -> 当场念结果，用户听不出中间有个网络请求
    async     超过 soft            -> 先说一句「查完给您回电」，后台跑完落成待办
    fail      出错、超 hard、渲染空 -> 落到 on_fail 那句实话，不许编

三条硬边界（破了就等于给它开了后门）：

1. method 只许 GET。带 POST/PUT/DELETE 的 json 一律不加载 —— 技能只取信息，
   不产生后果。下单、改期、转账这些事情仍然只能走「传话」那条老路。
2. 只有状态 idle 才能触发。正在补槽、正在确认的时候，用户说「天气」是在回答
   问题，不是在点菜。
3. 任何异常都不许穿透到电话里。超时就是超时，失败就是失败，念一句实话翻篇。
"""
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from . import identity, netfix, store

netfix.install()

DEFAULT_SOFT = 2.5      # 超过它，先开口安抚，别让电话里出现长空白
DEFAULT_HARD = 8.0      # 超过它，不再等，转待办
ALLOWED_METHODS = ("GET",)
MAX_BODY = 400000

_cache = {"sig": None, "skills": []}
# 同一地址查过的结果短时间复用：天气五分钟不会变，没必要每句话都握一次手
_data_cache = {}


def _log(*a):
    try:
        print("[skill]", *a, flush=True)
    except Exception:
        pass


def _dir():
    try:
        return store.ensure("skills")
    except Exception:
        return ""


def _signature():
    d = _dir()
    if not d:
        return ()
    try:
        return tuple((n, os.path.getmtime(os.path.join(d, n)))
                     for n in sorted(os.listdir(d)) if n.endswith(".json"))
    except Exception:
        return ()


def load(force=False):
    """扫目录。带 mtime 签名缓存：加一个 json 不用重启进程。"""
    sig = _signature()
    if force or sig != _cache["sig"]:
        _cache["skills"] = _load_raw()
        _cache["sig"] = sig
    return _cache["skills"]


def _load_raw():
    d = _dir()
    out = []
    if not d:
        return out
    try:
        names = sorted(os.listdir(d))
    except Exception:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        p = os.path.join(d, n)
        try:
            with open(p, encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            _log("读不了", n, e)
            continue
        if not raw.get("enabled", True):
            continue
        method = (raw.get("method") or "GET").upper()
        if method not in ALLOWED_METHODS:
            _log("拒绝加载（只许 GET）", n, method)
            continue
        raw.setdefault("name", n[:-5])
        raw["_path"] = p
        # match 写成字符串（学出来的草稿常见）会被当成字符串逐字编译，
        # 每个字都成了正则，等于什么都匹配——这里统一成列表
        m = raw.get("match")
        if isinstance(m, str):
            raw["match"] = [m]
        elif not isinstance(m, list):
            raw["match"] = []
        try:
            out.append(Skill(raw))
        except Exception as e:
            _log("装配失败", n, e)
    return out


def match(text):
    t = (text or "").strip()
    if not t:
        return None
    for s in load():
        if s.hit(t):
            return s
    return None


def describe():
    """给 /status 或排查用：现在装了哪些、各自预算多少。"""
    return [{"name": s.name, "title": s.title, "soft": s.soft, "hard": s.hard,
             "stats": s.stats_hint()} for s in load()]



_CITYS = ("北京", "上海", "广州", "深圳", "成都", "杭州", "南京", "武汉", "西安",
          "重庆", "天津", "苏州", "青岛", "长沙", "郑州", "厦门", "香港", "澳门",
          "台北", "东京", "首尔", "曼谷", "新加坡")


def _city_in(text):
    """用户话里点了哪个城市。"""
    t = str(text or "")
    for c in _CITYS:
        if c in t:
            return c
    return ""


def _split_get(text, spec):
    """spec = 分隔符 + 尾随下标：",3" 按逗号切取第 3 段，"~,1" 按 "~," 切取第 1 段。
    下标可以是负数（-1 是最后一段）。"""
    s = str(text or "")
    spec = str(spec or "")
    m = re.match(r"^(.*?)(-?\d+)$", spec)
    if not m:
        return s
    sep, idx = m.group(1), m.group(2)
    try:
        i = int(idx)
    except Exception:
        return s
    parts = s.split(sep) if sep else s.split()
    try:
        return parts[i].strip().strip('";')
    except Exception:
        return s


def _pretty(v, kind):
    """把机器格式的取值翻成人话。技能 json 里用 prettify 声明：
    日出日落这种接口给的是 06:37 AM / 2026-12-04T06:37，念出来没人听得懂。"""
    s = str(v or "").strip()
    if not s:
        return v
    if kind in ("num2", "num1", "num0"):
        nd = int(kind[-1])
        try:
            return ("%%.%df" % nd) % float(s)
        except Exception:
            return v
    if kind == "hhmm":
        m = re.search(r"(\d{1,2}):(\d{2})", s)
        if not m:
            return v
        h, mi = int(m.group(1)), m.group(2)
        if re.search(r"\b(PM|pm)\b", s) and h != 12:
            h += 12
        if re.search(r"\b(AM|am)\b", s) and h == 12:
            h = 0
        return "%d点%s分" % (h, mi)
    return v


# ---------- 打分：不拿开关当评价 ----------
# 一次"不对"不等于这项本事废了。按五个维度打分，滑窗看趋势，落到哪档做哪档的事。
WEIGHTS = {"avail": 0.30, "full": 0.20, "range": 0.20, "fresh": 0.15, "wording": 0.15}
CITIES = ("北京", "上海", "广州", "深圳", "杭州", "成都", "南京", "武汉", "西安",
          "重庆", "天津", "苏州", "青岛", "长沙", "郑州", "厦门")
LEVELS = ("正常", "观察", "降级", "限用", "停用待修")


def _stats_rows(name, n=10):
    rows = []
    try:
        import os as _os
        fp = _os.path.join(_dir(), "_stats.jsonl")
        if not _os.path.exists(fp):
            return rows
        with open(fp, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("skill") == name and isinstance(r.get("score"), (int, float)):
                    rows.append(r)
    except Exception:
        pass
    return rows[-n:]


def _level_of(ema, recent):
    """分数 + 最近三次 → 档位。停用要"连续三次低"，一次抖动不许判死。"""
    low3 = len(recent) >= 3 and all((r.get("score") or 0) < 0.4 for r in recent[-3:])
    if ema < 0.4 and low3:
        return "停用待修"
    if ema >= 0.85:
        return "正常"
    if ema >= 0.7:
        return "观察"
    if ema >= 0.55:
        return "降级"
    return "限用"


def _score_call(cfg, data, rendered, text, mode):
    """五维打分。拿不到数据的维度按中性偏保守给分，不硬判。"""
    dims = {}
    dims["avail"] = {"instant": 1.0, "async": 0.8}.get(mode, 0.0)

    pick = cfg.get("pick") or {}
    vals = {}
    for k, pth in pick.items():
        try:
            vals[k] = _dig_static(data, pth) if data is not None else None
        except Exception:
            vals[k] = None
    if pick:
        good = sum(1 for v in vals.values() if v not in (None, "", "None"))
        dims["full"] = round(good / float(len(pick)), 2)
    else:
        dims["full"] = 0.8

    # 范围：问的城市和答的城市对不上，直接判低
    asked = [c for c in CITIES if c in str(text or "")]
    said = [c for c in CITIES if c in str(rendered or "")]
    if asked and said and not set(asked) & set(said):
        dims["range"] = 0.4
    elif asked and not said and cfg.get("vars"):
        dims["range"] = 0.7
    else:
        dims["range"] = 1.0

    # 新鲜：数据里带时间就看时间，没有就按 0.8 中性
    fresh = 0.8
    ts = ""
    try:
        cur = data.get("current") if isinstance(data, dict) else None
        if isinstance(cur, dict) and cur.get("time"):
            ts = str(cur["time"])
        elif isinstance(data, dict):
            ts = str(data.get("observation_time") or "")
    except Exception:
        ts = ""
    if ts:
        today = time.strftime("%Y-%m-%d")
        if len(ts) >= 10 and ts[:10] == today:
            fresh = 1.0
        elif re.search(r"\b(AM|PM)\b", ts) or re.match(r"^\d{1,2}:", ts):
            fresh = 0.9          # 只给时分，按当次处理
        else:
            fresh = 0.6          # 有日期但不是今天
    dims["fresh"] = fresh

    # 措辞：机器格式漏出来、空值、超出数据范围的断言
    w = 1.0
    s = str(rendered or "")
    if not s:
        w = 0.2
    for pat, cut in ((r"None|nan|undefined", 0.5), (r"℃度", 0.2),
                     (r"\b(AM|PM)\b", 0.2), (r"[A-Za-z]{4,}", 0.1),
                     (r"明天|后天|下周", 0.2)):
        if re.search(pat, s):
            w -= cut
    dims["wording"] = max(0.0, round(w, 2))

    total = round(sum(WEIGHTS[k] * dims[k] for k in WEIGHTS), 3)
    return total, dims


def _dig_static(obj, path):
    cur = obj
    for seg in str(path).split("."):
        if seg == "":
            continue
        if isinstance(cur, list):
            cur = cur[int(seg)]
        else:
            cur = cur[seg]
    return cur

class Skill:
    def __init__(self, raw):
        self.raw = raw
        self.path = raw.get("_path") or ""
        self.name = raw.get("name") or "skill"
        self.title = raw.get("title") or self.name
        self.pats = []
        _m = raw.get("match") or []
        if isinstance(_m, str):
            _m = [_m]
        for p in _m:
            try:
                self.pats.append(re.compile(p))
            except Exception:
                pass
        self.method = (raw.get("method") or "GET").upper()
        self.url = raw.get("url") or ""
        self.timeout = float(raw.get("timeout") or DEFAULT_HARD)
        self.soft = float(raw.get("budget_soft") or DEFAULT_SOFT)
        self.hard = float(raw.get("budget_hard") or DEFAULT_HARD)
        self.vars = dict(raw.get("vars") or {})
        self.pick = dict(raw.get("pick") or {})
        self.value_map = dict(raw.get("value_map") or {})
        # scale：把接口给的「1 单位换多少」放大成人话里的「一百块换多少」
        self.scale = dict(raw.get("scale") or {})
        self.headers = dict(raw.get("headers") or {})
        self.encoding = str(raw.get("encoding") or "utf-8")
        # split：把 "2026-12-04,3614.94" 这种一段文本切成值，格式 "分隔符,下标"
        self.split = dict(raw.get("split") or {})
        # cut：接口回的是 JS 赋值（var hq_str_x="…"），先从这个记号往后切
        self.cut = str(raw.get("cut") or "")
        self.prettify = dict(raw.get("prettify") or {})
        # invert：接口给的是「1 单位本币换多少外币」，反过来再算一个「1 外币换多少本币」
        self.invert = dict(raw.get("invert") or {})
        self.derive = dict(raw.get("derive") or {})
        self.value_default = dict(raw.get("value_default") or {})
        self.say = raw.get("say") or ""
        self.cache_ttl = float(raw.get("cache_ttl") or 0)
        self.say_wait = raw.get("say_wait") or ""
        self.say_async = raw.get("say_async") or "这个我得查一会儿，查完给您回电。"
        self.on_fail = raw.get("on_fail") or "这个我这一会儿没查到，过会儿我自己再试一次。"

    def hit(self, text):
        return any(p.search(text) for p in self.pats)

    # ---------- 取数 ----------

    def _vars_for(self, pid=None):
        """vars 写成 @key|默认值 的，按当前来电人的档案取；取不到就用默认值。
        这样「天气」不再永远是上海，档案里存了 city 就按他的城市查。"""
        out = {}
        for k, v in self.vars.items():
            if isinstance(v, str) and v.startswith("@"):
                key, _, dflt = v[1:].partition("|")
                got = None
                if pid:
                    try:
                        got = identity.value_of(pid, key.strip())
                    except Exception:
                        got = None
                out[k] = got if got not in (None, "") else dflt.strip()
            else:
                out[k] = v
        return out

    def _url(self, vals=None):
        src = self._vars_for() if vals is None else vals
        vals = {}
        for k, v in src.items():
            vals[k] = urllib.parse.quote(str(v), safe="")
        try:
            return self.url.format(**vals)
        except Exception:
            return self.url

    def _fetch(self, vals=None):
        url = self._url(vals)
        now = time.time()
        ttl = self.cache_ttl * (0.5 if getattr(self, "_level", "") == "降级" else 1.0)
        if ttl > 0:
            hit = _data_cache.get(url)
            if hit and now - hit[0] < ttl:
                return hit[1]
        req = urllib.request.Request(url, method=self.method,
                                       headers={"User-Agent": "darling-skill/1.0"})
        req.add_header("User-Agent", "fs-voice-skill/1")
        for k, v in self.headers.items():
            try:
                req.add_header(str(k), str(v))
            except Exception:
                pass
        data = None
        for attempt in (1, 2):
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read(MAX_BODY)
            txt = body.decode(self.encoding, "replace").strip()
            if not txt:
                if attempt == 1:
                    time.sleep(0.4)
                    continue
                raise ValueError("接口返回空")
            try:
                data = json.loads(txt)
            except Exception:
                data = txt          # 新浪这种直接回一段 JS 文本
            break
        if self.cache_ttl > 0:
            _data_cache[url] = (now, data)
            if len(_data_cache) > 32:
                for k in sorted(_data_cache, key=lambda x: _data_cache[x][0])[:8]:
                    _data_cache.pop(k, None)
        return data

    def _dig(self, obj, path):
        cur = obj
        for seg in str(path).split("."):
            if seg == "":
                continue
            if isinstance(cur, list):
                cur = cur[int(seg)]
            else:
                cur = cur[seg]
        return cur

    def render(self, data, vals=None):
        vals = dict(self._vars_for() if vals is None else vals)
        if isinstance(data, str):
            base = data
            if self.cut and self.cut in base:
                base = base.split(self.cut, 1)[1].rstrip('";\n ')
            for k, spec in self.split.items():
                vals[k] = _split_get(base, spec)
            # 文本接口也要能算派生值：涨跌幅 =（现价-昨收）/昨收
            for out, expr in (self.derive or {}).items():
                try:
                    scope = {"__builtins__": {}}
                    for k2, v2 in vals.items():
                        try:
                            scope[k2] = float(v2)
                        except Exception:
                            pass
                    vals[out] = round(float(eval(str(expr), scope)), 2)
                except Exception:
                    vals[out] = ""
            for k, kind in self.prettify.items():
                if k in vals:
                    vals[k] = _pretty(vals[k], kind)
            if not self.say:
                return ""
            try:
                return self.say.format(**vals).strip()
            except Exception as e:
                _log("模板渲染失败", self.name, e)
                return ""
        for k, p in self.pick.items():
            try:
                v = self._dig(data, p)
            except Exception:
                v = ""
            iv = self.invert.get(k)
            if iv:
                try:
                    vals[iv] = round(1.0 / float(v), 4) if float(v) else ""
                except Exception:
                    vals[iv] = ""
            sp = self.split.get(k)
            if sp and isinstance(v, str):
                v = _split_get(v, sp)
            if isinstance(v, float) and v == int(v):
                v = int(v)          # 免得念出「-0 到 8 度」
            f = self.scale.get(k)
            if f:
                try:
                    v = round(float(v) * float(f), 2)
                except Exception:
                    pass
            m = self.value_map.get(k)
            if isinstance(m, dict):
                dflt = self.value_default.get(k)
                v = m.get(str(v), dflt if dflt is not None else v)
            vals[k] = v
        # derive：拿已取到的数再算一个（一百美金换多少人民币这类换算）
        for out, expr in (self.derive or {}).items():
            try:
                scope = {}
                for k2, v2 in vals.items():
                    try:
                        scope[k2] = float(v2)
                    except Exception:
                        pass
                scope["__builtins__"] = {}
                vals[out] = round(float(eval(str(expr), scope)), 2)
            except Exception:
                vals[out] = ""
        for k, kind in self.prettify.items():
            if k in vals:
                vals[k] = _pretty(vals[k], kind)
        if not self.say:
            return ""
        try:
            return self.say.format(**vals).strip()
        except Exception as e:
            _log("模板渲染失败", self.name, e)
            return ""

    # ---------- 跑 ----------

    def run(self, text, on_async=None, pid=None):
        box = {}
        vals = self._vars_for(pid)
        # 话里点了城市就以话里的为准，别拿档案里的默认城市顶（「明天北京天气」曾答成上海）
        try:
            c = _city_in(text)
            if c:
                for k in ("city", "city_cn"):
                    if k in (self.vars or {}):
                        vals[k] = c
        except Exception:
            pass

        def work():
            t0 = time.time()
            try:
                box["data"] = self._fetch(vals)
            except Exception as e:
                box["err"] = e
            box["ms"] = int((time.time() - t0) * 1000)

        th = threading.Thread(target=work, daemon=True)
        th.start()
        th.join(self.soft)

        if th.is_alive():
            self._later(th, box, text, on_async, vals)
            self._stat("async", None)
            return {"mode": "async", "text": self.say_async, "skill": self.name}

        ms = box.get("ms")
        if "data" in box:
            out = self.render(box["data"], vals)
            if out:
                total, dims = _score_call(self.raw, box["data"], out, text, "instant")
                rows = _stats_rows(self.name) + [{"score": total}]
                ema = round(sum((r.get("score") or 0) for r in rows) / len(rows), 3)
                level = _level_of(ema, rows)
                out, acted = self._apply_level(out, level)
                self._stat("instant", ms, total, dims, ema, level)
                if level == "停用待修":
                    self._park(ema, dims)
                _log("评分 %s %.2f -> %s %s" % (self.name, total, level, acted))
                return {"mode": "instant", "text": out, "skill": self.name, "ms": ms,
                        "score": total, "level": level, "acted": acted}
            # 查到了但模板对不上：宁可说没查到，也不念半句残话
            self._log_fail("渲染为空")
        else:
            self._log_fail(box.get("err"))
        total, dims = _score_call(self.raw, None, "", text, "fail")
        rows = _stats_rows(self.name) + [{"score": total}]
        ema = round(sum((r.get("score") or 0) for r in rows) / len(rows), 3)
        level = _level_of(ema, rows)
        self._stat("fail", ms, total, dims, ema, level)
        if level == "停用待修":
            self._park(ema, dims)
        return {"mode": "fail", "text": self.on_fail, "skill": self.name, "ms": ms,
                "score": total, "level": level}

    def _later(self, th, box, text, on_async, vals=None):
        """慢的那条腿：不堵电话，查完落到待办，让人去回电。"""
        def fin():
            th.join(max(1.0, self.hard - self.soft))
            if "data" not in box:
                _log("后台查询失败", self.name, box.get("err"))
                return
            try:
                out = self.render(box["data"], vals)
            except Exception:
                out = ""
            if not out:
                _log("后台渲染为空", self.name)
                return
            try:
                if on_async:
                    on_async(self, text, out)
                else:
                    store.append_jsonl("skills/_pending.jsonl", {
                        "at": store.now_iso(), "skill": self.name,
                        "text": text, "result": out,
                    })
            except Exception as e:
                _log("后台落地失败", self.name, e)
        threading.Thread(target=fin, daemon=True).start()

    # ---------- 记账 ----------

    def _apply_level(self, text, level):
        """落在哪档就做哪档的事：降级少说，限用先说一句丑话，其它照常。"""
        t = str(text or "").strip()
        self._level = level
        if level == "降级":
            return (t + "（这个数我只能确认到这一步）", "降级：只念有把握的部分")
        if level == "限用":
            return ("这个数据可能不太准：" + t, "限用：先声明")
        return (t, "")

    def _park(self, ema, dims):
        """停用待修：不是删，是关掉等它自己好。修好由 _repair_loop 复验上岗。"""
        if not self.path:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                cfg = json.load(f)
            cfg["enabled"] = False
            cfg["_repair"] = {"at": store.now_iso(), "score": ema, "dims": dims}
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            _log("停用待修", self.name, ema)
        except Exception as e:
            _log("停用写不动", e)

    def _stat(self, mode, ms, score=None, dims=None, ema=None, level=""):
        try:
            rec = {"at": store.now_iso(), "skill": self.name,
                   "mode": mode, "ms": ms, "soft": self.soft}
            if score is not None:
                rec.update({"score": score, "dims": dims, "ema": ema, "level": level})
            store.append_jsonl("skills/_stats.jsonl", rec)
        except Exception:
            pass

    def _log_fail(self, err):
        _log("失败", self.name, err)

    def stats_hint(self):
        """近 50 次的中位数，用来判断这个技能的预算是不是该调。"""
        try:
            rows = store.read_jsonl("skills/_stats.jsonl", limit=400)
        except Exception:
            return {}
        mine = [r for r in rows if r.get("skill") == self.name and r.get("ms")]
        if not mine:
            return {}
        vals = sorted(int(r["ms"]) for r in mine[-50:])
        return {"n": len(vals), "p50_ms": vals[len(vals) // 2], "max_ms": vals[-1]}
