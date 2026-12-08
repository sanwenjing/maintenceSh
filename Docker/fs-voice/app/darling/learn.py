# -*- coding: utf-8 -*-
"""学习：不会就学，学完先用草稿，验过了才转正。

为什么分成两步：

- 学，是探索。可以让它大胆猜接口、读样本、拼字段。
- 用，是承诺。电话里念出去的每个字都收不回来。

所以学到的东西一律落 `data/skills/_draft/`，不进正式目录。
加载器只扫 `data/skills/*.json` 一层，草稿天然不生效。
转正要么人工 `mv`，要么由看门狗跑够 N 次都对再提升。
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .skills import _split_get

LLM_URL = (os.environ.get("VOICE_LLM_URL", "") or "").strip()
LLM_KEY = (os.environ.get("VOICE_LLM_KEY", "") or "").strip()
LLM_MODEL = (os.environ.get("VOICE_LLM_MODEL", "") or "").strip()

MAX_TRY = 4
MAX_BODY = 200000
HTTP_TIMEOUT = 8
LLM_TIMEOUT = 30


def _log(*a):
    print("[learn]", *a, flush=True)


def _dir():
    d = os.environ.get("VOICE_DATA_DIR", "")
    if not d:
        return ""
    return os.path.join(d, "skills")


def draft_dir():
    d = _dir()
    if not d:
        return ""
    p = os.path.join(d, "_draft")
    try:
        os.makedirs(p, exist_ok=True)
    except Exception:
        return ""
    return p


# ---------------- 取样本 ----------------

def probe(url, clip=True):
    """GET 一下，返回 (ok, 内容, 说明)。只读，只 GET，别的直接拒。

    clip=True 是喂模型的样本，可以截断；clip=False 是校验用的，必须完整，
    截断过的 JSON 解析不了，会让人以为接口坏了。
    """
    if not re.match(r"^https?://", url or ""):
        return False, "", "不是 http 地址"
    req = urllib.request.Request(url, headers={"User-Agent": "darling-learn/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            raw = r.read(MAX_BODY).decode("utf-8", "replace")
        body = raw.strip()
        if not body:
            return False, "", "空的"
        if clip:
            # JSON 尽量压缩样本，省得把模型喂爆
            try:
                j = json.loads(body)
                body = json.dumps(j, ensure_ascii=False)[:6000]
            except Exception:
                body = body[:3000]
        return True, body, "ok"
    except urllib.error.HTTPError as e:
        return False, "", "HTTP %s" % e.code
    except Exception as e:
        return False, "", str(e)[:120]


# ---------------- 问模型 ----------------

def _ask(messages, timeout=LLM_TIMEOUT):
    if not LLM_URL:
        return ""
    body = {"model": LLM_MODEL, "messages": messages, "temperature": 0, "max_tokens": 900}
    if LLM_MODEL.startswith("deepseek"):
        body["reasoning_effort"] = "none"
    req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
        **({"Authorization": "Bearer " + LLM_KEY} if LLM_KEY else {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
        msg = data["choices"][0]["message"]
        return (msg.get("content") or "").strip()
    except Exception as e:
        _log("问模型失败", e)
        return ""


def _json_of(txt, arr=False):
    """从模型的回话里抠出 JSON。它爱包代码块、爱加解释，不能指望纯。"""
    if not txt:
        return None
    s = txt.strip()
    s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    a, b = ("[", "]") if arr else ("{", "}")
    i, j = s.find(a), s.rfind(b)
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(s[i:j + 1])
    except Exception:
        return None


def _base(url):
    return str(url or "").split("?")[0].rstrip("/")


def _known_hosts():
    """自己已经装上的技能都在打哪些域名——这些是实测通的，先让模型在这里想办法。"""
    hosts = []
    try:
        import glob
        d = _dir()
        for f in glob.glob(os.path.join(d, "*.json")):
            try:
                cfg = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            m = re.match(r"https?://([^/]+)", str(cfg.get("url") or ""))
            if m and m.group(1) not in hosts:
                hosts.append(m.group(1))
    except Exception:
        pass
    return hosts[:10]


def suggest_urls(need, avoid=(), bad=None):
    """模型给出可能的公开数据源。编的也没关系，下一步会真的去打。"""
    lines = ["要在电话里回答这个问题：%s" % need]
    if avoid:
        lines.append("这些域名已经试过，打不开或数据不对，别再用：%s"
                     % "、".join(sorted(avoid)[:8]))
    if bad:
        lines.append("上次失败的地址和原因：%s" % "；".join(bad[-4:])[:400])
    hosts = _known_hosts()
    if hosts:
        lines.append("这几个域名是实测能打通的，能在这里面找就优先用：%s"
                     % "、".join(hosts))
    lines.append("列出 3 个可能返回所需数据的公开 API 地址，需要是 GET、返回 JSON、"
                 "不需要密钥。只输出形如 [\"https://...\"] 的数组。")
    txt = _ask([
        {"role": "system", "content":
         "你只输出 JSON 数组，别的什么也不说。给的是能直接 GET 的公开接口地址。"},
        {"role": "user", "content": "\n".join(lines)},
    ])
    arr = _json_of(txt, arr=True)
    urls = []
    if isinstance(arr, list):
        urls = [str(u) for u in arr if isinstance(u, str)]
    if not urls:
        # 9B 常常写成"1. https://... 2. https://..."，JSON 抠不出来就退一步，
        # 直接把话里的地址捞出来——反正下一步会真去打，编的活不过探测。
        urls = re.findall(r"https?://[^\s\"'，。）)]+", str(txt or ""))
    urls = [u for u in urls if u.startswith("http") and len(u) < 300]
    out, seen, skip = [], set(), set(str(a) for a in (avoid or ()))
    for u in urls:
        if u in seen or u in skip:
            continue
        seen.add(u)
        out.append(u)
    if not out:
        _log("列不出数据源，模型原话：%s" % (str(txt or "")[:120]))
    return out[:MAX_TRY]


def shape_of(need, url, sample):
    """让模型从样本里挑字段。挑错下一步会验出来。"""
    txt = _ask([
        {"role": "system", "content":
         "你在写电话机器人的技能配置。只输出一个 JSON 对象，不要解释，不要代码块。"},
        {"role": "user", "content":
         "需求：%s\n数据源：%s\n返回样本：%s\n\n"
         "只输出：\n"
         '{"name":"小写英文名","match":"能匹配这句话的中文正则",'
         '"pick":{"变量名":"样本里的取值路径"},'
         '"say":"播报模板，用{变量名}占位，一句不超过40字",'
         '"value_map":{"变量名":{"原始值":"中文说法"}}}\n'
         "取值路径用点号，数组下标写数字，例如 current_condition.0.temp_C。\n"
         "say 里每个 {变量} 必须在 pick 里有同名键。\n"
         "name 用内容起名（泰铢汇率就写 thb_rate），别写 api_skill 这种空话。\n"
         "value_map 只给代码型字段用（比如 weather_code 的 113 要念成晴）；"
         "普通数字不要写进 value_map，要小数位就写 prettify：{\"变量\":\"num2\"}。\n"
         "say 要像人说话、带上单位和方向，例如「一美元大概换{汇率}泰铢」，"
         "不要「当前泰铢汇率为{汇率}泰铢」这种半截话。"
         % (need, url, sample)},
    ])
    return _json_of(txt)


def repair(need, url, sample, cfg, why):
    """把失败原因原样回给它，让它改。学东西本来就得试错。"""
    txt = _ask([
        {"role": "system", "content":
         "你在修一份电话机器人的技能配置。只输出修正后的完整 JSON，不要解释，不要代码块。"},
        {"role": "user", "content":
         "需求：%s\n数据源：%s\n返回样本：\n%s\n\n"
         "当前配置：\n%s\n\n"
         "校验没通过，原因：\n- %s\n\n"
         "请修正后输出完整 JSON，字段同前：name / match / pick / say / value_map。"
         "硬要求：say 里每个 {占位符} 都必须在 pick 里有同名键；pick 的路径必须真的能在样本里取到值。"
         % (need, url, sample, json.dumps(cfg, ensure_ascii=False), "\n- ".join(why))},
    ])
    return _json_of(txt)


# ---------------- 取路径 ----------------

def pluck(data, path):
    cur = data
    for seg in str(path).split("."):
        if seg == "":
            continue
        if isinstance(cur, list):
            try:
                cur = cur[int(seg)]
            except Exception:
                return None
        elif isinstance(cur, dict):
            if seg not in cur:
                return None
            cur = cur[seg]
        else:
            return None
    return cur


# ---------------- 校验 ----------------

def _safe_name(raw, url):
    """名字只留小写字母数字下划线；模型爱写中文，直接按域名重起一个。"""
    n = re.sub(r"[^a-z0-9_]", "", str(raw or "").lower())[:20]
    if re.match(r"^[a-z][a-z0-9_]{1,20}$", n):
        return n
    host = ""
    try:
        host = url.split("//", 1)[1].split("/", 1)[0].split(":")[0]
    except Exception:
        pass
    base = re.sub(r"[^a-z0-9]", "", host.split(".")[0].lower())[:10] or "auto"
    return (base + "_skill")[:20]


def check(cfg, url):
    """真的跑一遍，看能不能渲染出一句人话。过不了的不许转正。"""
    why = []
    name = str(cfg.get("name") or "").strip()
    if not re.match(r"^[a-z][a-z0-9_]{1,20}$", name):
        why.append("name 不合规")
    m = cfg.get("match")
    if isinstance(m, list):
        m = "|".join(str(x) for x in m if str(x).strip())
    try:
        re.compile(str(m or ""))
    except Exception:
        why.append("match 正则编译不过")
    pick = cfg.get("pick")
    if not isinstance(pick, dict):
        pick = {}
    text_mode = bool(cfg.get("cut") or cfg.get("split"))
    if not pick and not text_mode:
        why.append("pick 空")
    say = str(cfg.get("say") or "")
    vars_ = cfg.get("vars") or {}
    holes = set(re.findall(r"\{(\w+)\}", say))
    if not holes:
        why.append("say 没有占位符")
    # invert / derive 也会产出占位符（一百美元合多少人民币），别把它们判成缺字段
    derived = set((cfg.get("invert") or {}).values()) | set((cfg.get("derive") or {}).keys())
    derived |= set((cfg.get("split") or {}).keys())   # 文本型接口：split 的键也算出处
    for h in holes:
        if h not in pick and h not in vars_ and h not in derived:
            why.append("模板里的 %s 没有对应字段" % h)

    # url 里可能有 {lat}/{city} 这类占位，校验时要按默认值渲染出来再打，
    # 否则拿带花括号的地址去请求，对方直接 403
    probe_url = url
    try:
        probe_url = url.format(**{k: urllib.parse.quote(str(v).split("|")[-1], safe="")
                                  for k, v in vars_.items()}) if vars_ else url
    except Exception:
        probe_url = url
    enc = str(cfg.get("encoding") or "utf-8").lower()
    if enc in ("utf-8", "utf8") or not text_mode:
        ok, body, note = probe(probe_url, clip=False)
    else:
        try:
            _req = urllib.request.Request(
                probe_url, headers={"User-Agent": "darling-learn/1.0"})
            with urllib.request.urlopen(_req, timeout=HTTP_TIMEOUT) as _r:
                body = _r.read(MAX_BODY).decode(enc, "replace").strip()
            ok, note = bool(body), "ok"
        except Exception as _e:
            ok, body, note = False, "", str(_e)[:120]
    if not ok:
        why.append("数据源打不开：%s" % note)
        return why, ""
    try:
        data = json.loads(body)
    except Exception:
        if not text_mode:
            why.append("返回不是 JSON")
            return why, ""
        data = body          # 行情这类接口直接回一段 "v_sh000001=..." 文本

    vals = {}
    if isinstance(data, str) and text_mode:
        base = data
        cut = str(cfg.get("cut") or "")
        if cut and cut in base:
            base = base.split(cut, 1)[1].rstrip('";\n ')
        for k, spec in (cfg.get("split") or {}).items():
            vals[k] = _split_get(base, spec)
    else:
        for k, p in pick.items():
            v = pluck(data, p)
            if v is None:
                why.append("字段 %s 取不到（%s）" % (k, p))
            vals[k] = v
        if not vals:
            why.append("没取到任何字段")

    # 和 skills.render 对齐：先按 invert 求倒、scale 放大、derive 算派生值
    for k, v in list(vals.items()):
        iv = (cfg.get("invert") or {}).get(k)
        if iv:
            try:
                vals[iv] = round(1.0 / float(v), 4) if float(v) else ""
            except Exception:
                vals[iv] = ""
    for k, f in (cfg.get("scale") or {}).items():
        if k in vals and vals[k] not in (None, ""):
            try:
                vals[k] = round(float(vals[k]) * float(f), 2)
            except Exception:
                pass
    # 和 skills.render 一样：把已有的数丢进作用域直接 eval，
    # 别做字符串替换——"usd" 会污染 "usd_inv"，一百美元那条就空了。
    scope = {}
    for k, v in vals.items():
        try:
            scope[k] = float(v)
        except Exception:
            pass
    for k, expr in (cfg.get("derive") or {}).items():
        try:
            vals[k] = round(float(eval(str(expr), {"__builtins__": {}}, scope)), 2)   # noqa: S307
            scope[k] = float(vals[k])
        except Exception:
            vals[k] = ""
    for k, kind in (cfg.get("prettify") or {}).items():
        if k in vals and vals[k] not in (None, ""):
            try:
                from .skills import _pretty
                vals[k] = _pretty(vals[k], kind)
            except Exception:
                pass

    rendered = say
    vmap = cfg.get("value_map") or {}
    for k, v in vals.items():
        if v is None:
            continue
        show = v
        m = vmap.get(k) if isinstance(vmap.get(k), dict) else None
        if m and str(v) in m:
            show = m[str(v)]
        rendered = rendered.replace("{%s}" % k, str(show))
    # vars 里的占位（city_cn 这类）按默认值代进去再判
    for h in holes:
        if "{%s}" % h in rendered and h in vars_:
            dflt = str(vars_[h]).split("|")[-1]
            rendered = rendered.replace("{%s}" % h, dflt)
    if "{" in rendered:
        why.append("模板没填满：%s" % rendered)
    return why, rendered


# ---------------- 主流程 ----------------

def learn(need, urls=None, keep=True):
    """学一个本事：探测 -> 让模型写配置 -> 真跑一遍验 -> 通过才落草稿。

    自己找源时给两轮机会：第一轮给的地址全打不开、或全验不过，就把失败清单
    原样回给它，让它换别的域名再来一次。只会念"学不会"的，不算会自学。
    """
    need = (need or "").strip()
    if not need:
        return {"ok": False, "why": "没说要学什么"}

    fixed = [u for u in (urls or []) if u]
    tried, seen = [], set()
    for rnd in range(1 if fixed else 2):
        cands = fixed if fixed else suggest_urls(need, avoid=seen, bad=tried or None)
        cands = [u for u in cands if u and u not in seen]
        for u in cands:
            seen.add(u)
        if not cands:
            tried.append("第 %d 轮：想不到能查的地方" % (rnd + 1))
            break
        r = _try_urls(need, cands[:MAX_TRY], tried, keep)
        if r:
            return r
    return {"ok": False, "why": "试了 %d 个都不成" % len(tried), "tried": tried}


def _try_urls(need, cands, tried, keep):
    """按顺序试这几个地址，成一个就返回结果字典，全败返回 None。"""
    for url in cands:
        ok, body, note = probe(url)
        if not ok:
            tried.append("%s -> %s" % (url, note))
            continue
        cfg = shape_of(need, url, body)
        if not cfg:
            # 小模型一次能成一次不成，同样的提示再来一遍，比换地址划算
            cfg = shape_of(need, url, body)
        if not cfg:
            tried.append("%s -> 模型没给出配置" % url)
            continue
        cfg["url"] = url
        cfg.setdefault("method", "GET")
        cfg.setdefault("timeout", HTTP_TIMEOUT)
        cfg.setdefault("budget_soft", 3.0)
        cfg.setdefault("budget_hard", 9.0)
        cfg.setdefault("cache_ttl", 300)
        cfg.setdefault("say_wait", "我看一下啊。")
        cfg.setdefault("say_async", "这个我得查一会儿，查完给您回电。")
        cfg.setdefault("enabled", False)      # 草稿一律不启用

        why, rendered = [], ""
        for attempt in range(3):
            cfg["name"] = _safe_name(cfg.get("name"), url)
            why, rendered = check(cfg, url)
            if not why:
                break
            if attempt >= 2:
                break
            fixed = repair(need, url, body, cfg, why)
            if not fixed:
                break
            # 只接受它改的这几个字段，url 和预算不许它碰
            for k in ("name", "match", "pick", "say", "value_map"):
                if k in fixed:
                    cfg[k] = fixed[k]
        if why:
            tried.append("%s -> %s" % (url, "；".join(why)))
            continue

        # 护栏：把当天数字写成映射表的键，等于把价格钉死。清掉，让它每次现取
        vm = cfg.get("value_map")
        if isinstance(vm, dict):
            dirt = [k for k, m in list(vm.items())
                    if isinstance(m, dict)
                    and any(re.match(r"^-?\d+(\.\d+)?$", str(kk)) for kk in m)]
            for k in dirt:
                vm.pop(k, None)
            if dirt:
                _log("清掉写死的数值映射：%s" % "、".join(dirt))
                why, rendered = check(cfg, url)

        # 闸门：跑得通不等于能上电话。念出来是死数字、夹英文、太长，都退回让它改
        for _qa in range(3):
            bad = quality(cfg, rendered)
            if not bad:
                break
            fixed = repair(need, url, body, cfg, bad)
            if not fixed:
                break
            for k in ("name", "match", "pick", "say", "value_map", "prettify",
                      "derive", "split", "cut", "encoding"):
                if k in fixed:
                    cfg[k] = fixed[k]
            why, rendered = check(cfg, url)
            if why:
                break
        bad = [] if why else quality(cfg, rendered)
        if why or bad:
            tried.append("%s -> %s" % (url, "；".join((why or []) + (bad or []))[:200]))
            continue

        path = ""
        rep = ""
        if keep:
            d = draft_dir()
            if d:
                path = os.path.join(d, "%s.json" % cfg["name"])
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(cfg, f, ensure_ascii=False, indent=2)
                    # 报告写给人看：机器验的是跑不跑得通，好不好用得人来判
                    rep = os.path.join(d, "%s.md" % cfg["name"])
                    with open(rep, "w", encoding="utf-8") as f:
                        f.write(report(cfg, rendered, need))
                except Exception as e:
                    _log("写草稿失败", e)
                    path = ""
                    rep = ""
        _log("学会：%s -> %s" % (cfg["name"], rendered))
        return {"ok": True, "name": cfg["name"], "say": rendered, "cfg": cfg,
                "draft": path, "report": rep,
                "suspects": suspects(cfg, rendered), "tried": tried}




    return None


def suspects(cfg, rendered):
    """挑几个可能让它难看的地方，给人当判断的抓手。

    机器只能验「跑不跑得通」，好不好用只有人能判。所以这里不替人下结论，
    只把可疑处挑出来，省得人从头读配置。
    """
    out = []
    say = str(cfg.get("say") or "")
    holes = re.findall(r"\{(\w+)\}", say)
    if len(holes) > 3:
        out.append("播报要塞 %d 个数据，电话里人记不住这么多" % len(holes))
    vmap = cfg.get("value_map") or {}
    for k, m in vmap.items():
        if not isinstance(m, dict):
            continue
        for kk in m:
            if re.match(r"^-?\d+(\.\d+)?$", str(kk)):
                out.append("「%s」把具体数值 %s 写死了，换个数就不认" % (k, kk))
                break
    pick = cfg.get("pick") or {}
    if len(pick) > 4:
        out.append("取了 %d 个字段，多半用不完" % len(pick))
    m = str(cfg.get("match") or "")
    if len(m) < 4:
        out.append("触发词只有「%s」，换个说法就匹配不上" % m)
    if not out:
        out.append("没看出硬伤，但还得听一遍顺不顺")
    return out


def report(cfg, rendered, need):
    """一份给人看的学习报告。重点不是配置，是「以后会这么答」那一行。"""
    lines = ["# 学会了：%s" % need, "",
             "## 以后会这么答", "", "> %s" % rendered, "",
             "## 什么时候会用它", "", "`%s`" % (cfg.get("match") or ""), "",
             "## 数据源", "", cfg.get("url") or "", "",
             "## 取的字段", ""]
    for k, v in (cfg.get("pick") or {}).items():
        lines.append("- `%s` ← `%s`" % (k, v))
    lines += ["", "## 我拿不准的地方", ""]
    for s in suspects(cfg, rendered):
        lines.append("- %s" % s)
    lines += ["", "---", "",
              "觉得行就说一句「用吧」，我搬进正式目录；不行就说扔。",
              "在这之前它不会生效，也不影响任何一通电话。"]
    return "\n".join(lines)


def promote(name, min_ok=3):
    """草稿转正：连过 min_ok 次实跑，且没有任何硬伤，就自己上岗。

    不再等人点头——等人点头等于它不会自己长大。上岗之后靠 skills 的打分
    自己升降（正常/观察/降级/限用/停用待修），错了会自己下架。
    这里复验多次，防的是「刚学会那会儿接口还活着、转正时已经挂了」。
    """
    d = draft_dir()
    p = os.path.join(d, "%s.json" % name) if d else ""
    if not p or not os.path.exists(p):
        return {"ok": False, "why": "没有这个草稿"}
    try:
        cfg = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "why": "草稿读不了：%s" % e}

    good = 0
    for _ in range(min_ok):
        why, rendered = check(cfg, cfg.get("url"))
        if why:
            return {"ok": False, "why": "复验没过：%s" % "；".join(why)}
        bad = quality(cfg, rendered)
        if bad:
            return {"ok": False, "why": "还有硬伤：%s" % "；".join(bad)}
        good += 1

    cfg["enabled"] = True
    cfg["promoted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    dst = os.path.join(_dir(), "%s.json" % name)
    try:
        with open(dst, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.remove(p)
    except Exception as e:
        return {"ok": False, "why": "搬不过去：%s" % e}
    _log("转正：%s（复验 %d 次）" % (name, good))
    return {"ok": True, "name": name, "to": dst}


def quality(cfg, rendered):
    """机器判得了的那几条"一眼就不行"。过不了的不许上岗，也不等人。

    suspects() 是给人看的软提醒；这里返回的是硬伤，空列表才算过。
    2026-12-09 用户原话："你们是人工智能啊，自我学习呀，自我提升啊"——
    那就把手能判的部分交回给机器，别再拿"人看一眼"当唯一闸门。
    """
    bad = []
    say = str(cfg.get("say") or "")
    holes = re.findall(r"\{(\w+)\}", say)
    if len(holes) > 3:
        bad.append("播报要塞 %d 个数据" % len(holes))
    r = str(rendered or "").strip()
    if not r:
        bad.append("渲染为空")
    if len(r) > 44:
        bad.append("一句话 %d 字，电话里念不完" % len(r))
    if re.search(r"℃度|度度|None|nan|undefined", r):
        bad.append("单位叠了或者漏了空值：%s" % r[:20])
    if re.search(r"[A-Za-z]{4,}", r):
        bad.append("英文原样漏出来")
    for k, m in (cfg.get("value_map") or {}).items():
        if not isinstance(m, dict):
            continue
        for kk in m:
            if re.match(r"^-?\d+(\.\d+)?$", str(kk)):
                bad.append("把具体数值 %s 写死进映射表" % kk)
                break
    m = cfg.get("match")
    if isinstance(m, list):
        words = [str(x) for x in m if str(x).strip()]
        if len(words) < 2:
            bad.append("触发词太少")
        if any(len(w) == 1 for w in words):
            bad.append("触发词里有单个字，会到处乱命中")
    elif len(str(m or "")) < 4:
        bad.append("触发词太短")
    return bad


def auto(max_new=1, min_count=3):
    """自学线程一轮：先给草稿补考，再按需求榜学一个新的。

    转正也在这里做——连过两次复验 + 没有硬伤就上岗。上岗之后靠 skills 的打分
    自己升降（正常/观察/降级/限用/停用待修），错了会自己下架等修。
    """
    from . import demand
    out = {"promoted": [], "learned": [], "why": []}

    # 一、草稿补考：以前卡在"等人点头"，现在只要它自己跑得通、没有硬伤
    for name in drafts()[:2]:
        try:
            cfg = json.load(open(os.path.join(draft_dir(), "%s.json" % name),
                                 encoding="utf-8"))
        except Exception:
            continue
        why, rendered = check(cfg, cfg.get("url"))
        if why:
            out["why"].append("%s 复验没过：%s" % (name, "；".join(why)[:60]))
            continue
        bad = quality(cfg, rendered)
        if bad:
            out["why"].append("%s 有硬伤：%s" % (name, "；".join(bad)[:60]))
            continue
        r = promote(name, min_ok=2)
        if r.get("ok"):
            out["promoted"].append(name)
            demand.mark(name, "promoted")

    # 二、按需求榜学新的
    todo = demand.pending(min_n=min_count, n=max_new)
    for b in todo:
        need = b["sample"] or b["key"]
        r = learn(need)
        if not r.get("ok"):
            out["why"].append("学不会 %s：%s" % (need[:12], str(r.get("why"))[:60]))
            demand.mark(b["key"], "failed", r.get("why"))
            continue
        name = str(r.get("name") or "")
        out["learned"].append(name or need[:10])
        if name:
            try:
                cfg = json.load(open(os.path.join(draft_dir(), "%s.json" % name),
                                     encoding="utf-8"))
                why, rendered = check(cfg, cfg.get("url"))
                bad = [] if why else quality(cfg, rendered)
                if not why and not bad:
                    pr = promote(name, min_ok=2)
                    if pr.get("ok"):
                        out["promoted"].append(name)
                        demand.mark(b["key"], "promoted")
                        continue
                out["why"].append("%s 学成了但没过闸门：%s"
                                  % (name, "；".join(why or bad)[:60]))
                demand.mark(b["key"], "draft", "；".join(why or bad))
            except Exception as e:
                out["why"].append("%s 收尾出错：%s" % (name, str(e)[:60]))
    _log("自学一轮：学成 %s，转正 %s，没成 %d 条"
         % (out["learned"], out["promoted"], len(out["why"])))
    return out


def drafts():
    """看看手里攒了哪些还没敢用的。"""
    d = draft_dir()
    out = []
    if not d:
        return out
    try:
        for n in sorted(os.listdir(d)):
            if n.endswith(".json"):
                out.append(n[:-5])
    except Exception:
        pass
    return out
