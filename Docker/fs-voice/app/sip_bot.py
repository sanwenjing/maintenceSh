#!/usr/bin/env python3
"""fs-voice 的 SIP 机器人 —— 把自己当成一个分机（默认 8100）注册到 FreeSWITCH。

和 HTTP 版的关系：TTS/ASR 还是本机离线那套（见 voice_core.py），
这里多了一层 SIP 终端 + 双向实时音频：
   对方说话 -> 8k PCM -> 静音检测切句 -> whisper 识别 -> 生成回复 -> piper 合成 -> 推回对方

对外接口（HTTP，默认 18090）：
   GET  /health                     -> ok
   GET  /status                     -> 注册状态 JSON
   POST /tts   {"text":"..."}       -> wav
   POST /asr   <wav 字节>            -> 文本
   POST /call  {"to":"1001","text":"..."}  -> 主动呼叫并播报（任务完成通知）

环境变量：SIP_DOMAIN / SIP_EXT / SIP_PASS / SIP_PORT / HTTP_PORT
           VOICE_LLM_URL / VOICE_LLM_KEY（可选，接大模型；不填走固定话术）
"""
import io
import datetime
import json
import os
import queue
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import ipaddress
import mimetypes
import calendar
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import audioop
import pjsua2 as pj

import rcs
import vision
import zh
import voice_core as vc
import behave
import ttsfallback

# 语音转写等确认：号码 -> 转出来的话
_SMS_PENDING = {}
_SMS_SEEN = {}
_SMS_OUT_SEEN = {}   # (收信人, 内容) -> 上次发的时间          # 同一条消息重发两遍时，别回两遍
import sipmsg
import jobs as jobstore
from darling import auth as d_auth, intent
from darling import apidoc as d_apidoc, groom as d_groom, hooks as d_hooks
from darling import reach as d_reach
from darling import outbox as d_outbox
from darling import answer as d_answer
from darling import toolbox as d_toolbox
from darling import capability as d_cap
from darling import (agentloop, brief as dbrief, confirm, dialogue, hold, identity,
                     learn, memory, org, policy, receipts, share, skills, smsstore,
                     store, websearch)
try:                                   # 会算的执行器；缺了也不影响其它功能
    from darling import coder as _coder
except Exception as _e:                # noqa: BLE001
    _coder = None
    print("coder 没加载：%s" % _e)

DOMAIN = os.environ.get("SIP_DOMAIN", "192.168.31.150")
EXT = os.environ.get("SIP_EXT", "8100")
PASS = os.environ.get("SIP_PASS", "fs8100pass")
SIP_PORT = int(os.environ.get("SIP_PORT", "5070"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "18090"))
RTP_START = int(os.environ.get("SIP_RTP_START", "40000"))
RTP_COUNT = int(os.environ.get("SIP_RTP_COUNT", "100"))
# 注册目标：默认就是 SIP_DOMAIN，可单独指定 host[:port]。
# 机器人跑在公网 PBX 的本机时可以填 127.0.0.1，省一次绕外网。
REGISTRAR = (os.environ.get("SIP_REGISTRAR", "") or "").strip()
# 公网地址通告：机器人自己在 NAT 后面时必须给，否则 SDP 里是自己的内网地址，
# 对方把 RTP 打过来全是黑洞（"能接通、没声音"）。
#   auto（默认）= 启动时问一次公网 IP 接口；查不到就退回本机内网地址
#   1.2.3.4     = 直接指定
#   local       = 不用（同机/同内网时正确）
PUBLIC_IP = (os.environ.get("SIP_PUBLIC_IP", "auto") or "auto").strip()
# all=每句都让模型判断要不要记成长期规矩；off=只在明确指令时记（默认）
LEARN_MODE = (os.environ.get("VOICE_LEARN_MODE", "off") or "off").strip().lower()
# 这个实例的名字：电话里自报家门用它，任务回传里也带它
VOICE_NAME = (os.environ.get("VOICE_NAME", "") or "小丽").strip()
DATA_DIR = (os.environ.get("VOICE_DATA_DIR", "/opt/voice/data") or "/opt/voice/data").strip()
# 任务/消息回传地址（POST JSON）；留空就只落本地文件
REPORT_URL = (os.environ.get("VOICE_REPORT_URL", "") or "").strip()
LLM_URL = os.environ.get("VOICE_LLM_URL", "").strip()
LLM_KEY = os.environ.get("VOICE_LLM_KEY", "").strip()
LLM_MODEL = os.environ.get("VOICE_LLM_MODEL", "gpt-4o-mini")

SR = 8000
FRAME = 320          # 20ms @ 8k / 16bit
SPEECH_RMS = 500     # 单人说话经验阈值，可按现场噪声调
START_FRAMES = 3     # 连续 3 帧算开口
END_SILENCE = 48     # 静音 0.96s 算说完。原来 1.3s，人听着就是"慢半拍"
EARLY_SILENCE = 24   # 静音 0.48s 就先偷偷转一遍：真说完时字已经在手里了
BARGE_WINDOW = 25    # 2026-12-24 播放中插话判定：看最近 0.5s（25 帧）
BARGE_LOUD_MIN = 12  # 这 25 帧里 ≥12 帧（0.24s）够响就算插话，允许字间掉 1~2 帧
BARGE_PREROLL = 25   # 打断成立时把触发前 0.5s 也带上，开口头几个字不丢
KEY_WRONG_TEXT = "您的按键不正确，请重新输入。"
KEY_WRONG_HANGUP = "按键不正确，先挂断了。"
KEY_MAX_WRONG = 3            # 连续按错 3 次自动挂断（2026-12-24 用户定）
MENU_WAIT_SEC = 5.0          # 外呼播完 / 说完后静候 5 秒，没声没键才进按键态
READBACK_WAIT_SEC = 8.0      # 来电复述确认的按键等待秒数（与外呼超时同一套：8 秒重念一次）
MIN_SPEECH = 12      # 少于 0.24s 的当噪声丢掉
MAX_UTTER = 500      # 单句最长 10s。30s 的句子这台机器转不完，切碎才有救


def _silence_wav(sec=1.0, rate=SR):
    """一段静音 wav，用来把 whisper 的冷启动先踩热。"""
    import io as _io
    import wave as _wave
    buf = _io.BytesIO()
    w = _wave.open(buf, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(rate)
    w.writeframes(b"\x00\x00" * int(rate * sec))
    w.close()
    return buf.getvalue()


def log(*a):
    print("[voice]", *a, flush=True)


def _is_private(ip):
    try:
        p = [int(x) for x in ip.split(".")]
    except Exception:
        return True
    if len(p) != 4:
        return True
    return (p[0] in (10, 127) or (p[0] == 192 and p[1] == 168)
            or (p[0] == 172 and 16 <= p[1] <= 31) or (p[0] == 169 and p[1] == 254))


def _resolve(host):
    """自己解析，别让 pjsua 的解析器插一脚（它没有 DNS 模块时会走 NAPTR/SRV
    再落到 getaddrinfo，头一次发送经常 EUNSUPTRANSPORT，同一条 INVITE 发两遍，
    PBX 那边就容易会话错乱）。"""
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
    except Exception:
        return host


def _peer_names():
    """机器人同事的名字。默认 1004=小丽、1005=小明，可用 VOICE_ROBOT_NAMES 覆盖。"""
    out = {"1004": "小丽", "1005": "小明"}
    for item in (os.environ.get("VOICE_ROBOT_NAMES") or "").split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


def _target_uri(to):
    # 同一个宿主机上的机器人互打，直接走本机端口，别绕 PBX+frp。
    # 绕出去的话 200 OK 和 ACK 经常对不上：主叫侧 CONFIRMED、被叫侧 32 秒后 408，
    # 一通电话两本账。VOICE_PEER_URI 例：1005=sip:1005@127.0.0.1:5076
    try:
        _num = identity.digits_of(to)
        for _item in (os.environ.get("VOICE_PEER_URI") or "").split(","):
            _item = _item.strip()
            if not _item or "=" not in _item:
                continue
            _ext, _uri = _item.split("=", 1)
            if _ext.strip() == str(_num):
                return _uri.strip()
    except Exception as e:
        log("读 VOICE_PEER_URI 出错：", e)
    host = REGISTRAR or DOMAIN
    port = "5060"
    if ":" in host:
        host, port = host.rsplit(":", 1)
    # 外呼 URI 里写 IP，FS 认不出这个域，可能直接 503/480。
    # VOICE_OUTBOUND_DOMAIN 置成 frp.example.com[:5080] 就让请求头带域名与端口（解析仍走本机 DNS）。
    override = os.environ.get("VOICE_OUTBOUND_DOMAIN", "").strip()
    if override:
        host = override
        if ":" in host:
            host, port = host.rsplit(":", 1)
    else:
        host = _resolve(host)
    return "sip:%s@%s:%s;transport=udp" % (to, host, port)


def resolve_public_ip():
    """机器人在 NAT 后面时，SDP/Contact 里必须通告公网地址，否则没有声音。"""
    want = PUBLIC_IP
    if want in ("", "local", "none", "off"):
        return ""
    if want != "auto":
        return want if not _is_private(want) else ""
    for url in ("http://ip.3322.net", "http://ipv4.icanhazip.com",
                "http://ifconfig.me/ip", "http://myip.ipip.net"):
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                body = r.read(200).decode("utf-8", "replace")
            m = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", body)
            if m and not _is_private(m.group(1)):
                return m.group(1)
        except Exception:
            continue
    return ""


def pcm_rms(buf):
    """PCM 16bit 的均方根。用标准库算，不为这一行把 numpy 打进镜像。"""
    b = bytes(buf or b"")
    if len(b) < 2:
        return 0
    try:
        db = audioop.rms(b[:len(b) - len(b) % 2], 2)
    except Exception:
        return 0
    return float(db)


# ---------- 音量自适应：值由模型定，代码只按值放大、夹范围和留痕 ----------
TUNE = {"rx_db": 0.0, "tx_db": 0.0, "vad_mult": 1.0, "why": "还没调过", "at": ""}


def load_tune():
    """读模型上次定的参数。文件坏了就当没调过。"""
    try:
        t = store.read_json("audio_tune.json", {}) or {}
    except Exception:
        return TUNE
    if isinstance(t, dict):
        for k in ("rx_db", "tx_db", "vad_mult"):
            v = t.get(k)
            if isinstance(v, (int, float)):
                TUNE[k] = float(v)
        TUNE["why"] = str(t.get("why") or "")
        TUNE["at"] = str(t.get("at") or "")
    return TUNE


def db_gain(pcm, db):
    """按 dB 放大一段 16bit PCM。audioop.mul 自带削顶，不会溢出。"""
    if not pcm or not db:
        return pcm
    try:
        import audioop
        return audioop.mul(bytes(pcm), 2, min(8.0, 10.0 ** (float(db) / 20.0)))
    except Exception:
        return pcm


def _tune_audio(stats, rec=""):
    """一通结束复盘一次：把电平事实交给模型，参数它自己定。

    代码只做三件事：算事实、夹住一步的范围、写文件留痕。判断全在模型。
    """
    try:
        frames = int(stats.get("frames") or 0)
        loud = int(stats.get("loud") or 0)
        if frames < 50 or loud < 5:        # 没接通/没说话的通话不参与调参
            return
        mean = int((stats.get("lv") or 0) / max(1, loud))
        var = (stats.get("lv2") or 0) / max(1, loud) - mean * mean
        sd = int(max(0.0, var) ** 0.5)
        peak = int(stats.get("peak") or 0)
        asr = int(stats.get("asr") or 0)
        empty = int(stats.get("empty") or 0)
        cur = load_tune()
        hist = store.read_json("audio_hist.json", []) or []
        hist = list(hist)[-7:]
        hist.append({"at": store.now_str(), "mean": mean, "sd": sd, "peak": peak,
                     "loud_ratio": round(float(loud) / max(1, frames), 3),
                     "asr": asr, "empty": empty,
                     "rx_db": round(float(cur.get("rx_db") or 0), 1),
                     "vad_mult": round(float(cur.get("vad_mult") or 1), 2)})
        hist = hist[-8:]
        store.write_json("audio_hist.json", hist)
        facts = "\n".join(
            "%s 说话段均方根 %d、抖动 %d、峰值 %d、说话帧占 %d%%、识别 %d 句其中空转写 %d"
            % (h["at"], h["mean"], h["sd"], h["peak"],
               int(float(h.get("loud_ratio") or 0) * 100), h.get("asr") or 0, h.get("empty") or 0)
            for h in hist)
        q = ("这是你最近几通电话的收话音量事实（8k、16bit，满幅 32767）：\n%s\n\n"
             "现在参数：收话增益 %+0.0fdB，说话增益 %+0.0fdB，判定\"在说话\"的门槛 = %d × %.2f。\n\n"
             "怎么算好：说话段均方根落在 800~3000 最好；峰值别超 29000（满幅 32767，"
             "峰值到 30000 以上就不是小声了，是削顶成破音——这时候识别一定坏，必须往下调收话增益）。"
             "空转写多、可峰值已经很高，那不是声音弱，是破了，别往上抬；"
             "空转写多、峰值也不高，才考虑抬增益或降门槛；"
             "可是门槛降太低会把底噪、回声当成有人在说话（误触发），抬太高会把小声的人整句丢掉。\n"
             "这些参数你自己定，一次只动一步，别跳。\n"
             '只回一行 JSON：{"rx_db":数值,"tx_db":数值,"vad_mult":数值,"why":"一句话"}'
             % (facts, float(cur.get("rx_db") or 0), float(cur.get("tx_db") or 0),
                int(SPEECH_RMS), float(cur.get("vad_mult") or 1)))
        raw = llm_chat([{"role": "user", "content": q}],
                       "你在调一台电话机器人的音量，只按 JSON 回话。",
                       timeout=25, max_tokens=300) or ""
        import re as _re
        m = _re.search(r"\{.*\}", raw, _re.S)
        if not m:
            log("音量自适应：模型没按格式回：%s" % raw[:80])
            return
        j = json.loads(m.group(0))

        def pick(k, lo, hi, step):
            try:
                v = float(j.get(k))
            except (TypeError, ValueError):
                return float(cur.get(k) or (0 if k != "vad_mult" else 1))
            base = float(cur.get(k) or (0 if k != "vad_mult" else 1))
            v = max(base - step, min(base + step, v))
            return max(lo, min(hi, v))

        new = {"rx_db": round(pick("rx_db", 0, 12, 6), 1),
               "tx_db": round(pick("tx_db", -6, 12, 6), 1),
               "vad_mult": round(pick("vad_mult", 1.0, 6.0, 1.0), 2),
               "why": str(j.get("why") or "")[:80], "at": store.now_str()}
        # 护栏（这是"别把耳朵搞聋了"，不是替它判断音量）：
        # 峰值顶到 32000 就是削波，削过的声音 ASR 必坏——它还一个劲往上抬，
        # 2026-12-13 真机就是 +17dB 把对方的菜单听成"就回娘自家亲真的爱你"。
        prev = hist[-2] if len(hist) > 1 else {}
        prev_peak = int(prev.get("peak") or 0)
        if prev_peak >= 30000 and new["rx_db"] > float(cur.get("rx_db") or 0):
            log("音量护栏：上一通峰值 %d 已削顶，收话增益不许再抬（%+0.0f→%+0.0f）"
                % (prev_peak, float(cur.get("rx_db") or 0), new["rx_db"]))
            new["rx_db"] = float(cur.get("rx_db") or 0)
        if prev_peak >= 30000 and new["rx_db"] >= 0:
            new["rx_db"] = 0.0
            log("音量护栏：削顶了（峰值 %d），收话增益先归零，靠源头的音量说话" % prev_peak)
        store.write_json("audio_tune.json", new)
        TUNE.update(new)
        log("音量自适应：收话 %+0.0fdB→%+0.0fdB，说话 %+0.0fdB→%+0.0fdB，门槛 ×%.2f→×%.2f（%s）"
            % (float(cur.get("rx_db") or 0), new["rx_db"],
               float(cur.get("tx_db") or 0), new["tx_db"],
               float(cur.get("vad_mult") or 1), new["vad_mult"], new["why"] or "没说理由"))
    except Exception as e:
        log("音量复盘出错：", e)


def wav_bytes(pcm, rate=SR):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return bio.getvalue()


def mix2way(a, b):
    """把收、发两个方向的 PCM 叠成一条。长度取长的，短的补零。

    纯混音会削顶，乘 0.7 让双方都听得见又不炸。
    """
    if not a:
        return b
    if not b:
        return a
    n = max(len(a), len(b))
    n -= n % 2
    a, b = a[:n], b[:n]
    try:
        import audioop            # 3.13 之后没了，有就用
        if len(a) < n:
            a = a + b"\x00" * (n - len(a))
        if len(b) < n:
            b = b + b"\x00" * (n - len(b))
        return audioop.mul(audioop.add(a, b, 2), 2, 0.7)
    except Exception:
        import array as _ar
        fa = _ar.array("h"); fa.frombytes(a)
        fb = _ar.array("h"); fb.frombytes(b)
        if len(fa) < len(fb):
            fa.extend([0] * (len(fb) - len(fa)))
        elif len(fb) < len(fa):
            fb.extend([0] * (len(fa) - len(fb)))
        out = _ar.array("h", [0]) * len(fa)
        for i in range(len(fa)):
            v = int((fa[i] + fb[i]) * 0.7)
            out[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
        return out.tobytes()


def clean_for_speech(s):
    """把大模型的输出收拾成能直接念的一段话：去 markdown、去括号注释、去表情。"""
    s = zh.to_simplified(s)   # 念出来之前一律简体，模型会飘繁体
    s = re.sub(r"```.*?```", "", s, flags=re.S)
    s = re.sub(r"[*_`#>~\-\u2022]+", " ", s)
    s = re.sub(r"[（(][^）)]{0,30}[）)]", "", s)
    s = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > 160:
        s = s[:160].rsplit("，", 1)[0] + "。"
    return s


def _ability_line():
    """自己会什么：照代码事实讲，不吹也不瞒。
    data/skills 里装了什么就报什么，没有就说没有——但"能学"这件事本身在。"""
    names = []
    try:
        for x in skills.load():
            nm = getattr(x, "title", "") or getattr(x, "name", "")
            if nm:
                names.append(str(nm))
    except Exception:
        pass
    line = "记事、到点提醒（发消息或打电话）、发消息传话；能上网查东西"
    if names:
        line += "，现成会" + "、".join(names[:6])
    line += "；别的本事能现学，学完先试过才敢正式用"
    return line


def _is_lookup(t):
    """是不是让我去查个外部事实。

    交给模型判断，不维护说法表：「查一下元旦怎么放假」要查，
    「查一下我几点开会」是查自己记过的，不该上网。
    有现成本事的先走本事，别绕远路去搜。
    """
    t = (t or "").strip()
    if not t:
        return False
    # 算数不是查资料：37乘58 交给算数工具，别去搜
    if re.search(r"\d\s*[\+\-\*/×÷]", t) or \
            re.search(r"[0-9一二三四五六七八九十百千]{1,6}\s*(乘|除以|加|减|的百分之)", t):
        return False
    try:
        if skills.match(t):
            return False
    except Exception:
        pass
    # 日期推算有本地工具，别绕去搜网：搜出来的模型会把「工具：日期…」当答案念出来
    try:
        if _needs_tool(t) == "日期":
            return False
    except Exception:
        pass
    return intent.is_lookup(t)


def _capability_reply(t):
    """「你会什么」「能不能上网」这类，用本地事实答。
    模型容易把有的说成没有，也容易把没有的答应下来——两头都不能靠它自觉。"""
    t = (t or "").strip()
    if not t or len(t) > 30:
        return None
    if re.search(r"会什么|会些什么|有什么本事|有什么技能|有什么能力|有没有.*(技能|本事|能力)|"
                 r"会不会学|能不能学|学习能力|能干什么|都能干啥|有什么(用|本事)", t):
        return "我能%s。" % _ability_line()
    if re.search(r"能上网|会上网|能联网|能查|能搜", t):
        if skills.match(t):
            return None          # 有对应本事，交给正常流程真去查
        return "能上网，但只有手头装好的那几样能当场查；没装的我不硬答应，可以先学。"
    if re.search(r"上网|网上|联网|搜索|搜一下|百度", t) and not skills.match(t):
        return "这个我手头没有现成的本事，硬答应就是骗你；要我现学一个吗？"
    return None


SYSTEM_PROMPT = (
    "你叫%(name)s，是一个电话语音助手，正在和用户通电话。"
    "第一人称自称%(name)s，要口语化、像真人说话，最多两句话，不要用列表、编号、符号、表情。"
    "用户的话来自电话语音识别，可能有同音错字或漏字，请先按最合理的语义理解，再回答，不要反过来纠正用户。"
    "拿不准的事情就直说不知道，不要编造具体数字、天气、价格。"
    "但问到你自己会什么、有没有某样本事，别推说不知道，按实情讲：你能%(ability)s。"
    "不许把明明有的本事说成没有，也不许吹牛说自己马上就能办到本来办不到的事。"
    "被问到会不会学新东西，别含糊：不会的就学，学完先自己试几遍，验过了才敢正式用。"
    "被问能不能上网，答能：天气这类是现去网上查的。但上网不等于什么都能查——只有上面列的那几样能当场查；没装的，不许说「我去查一下」，要么直说办不了，要么问要不要现学一个。"
    "如果用户让你记一件事、派一个活儿，就用一句话确认你已记下，不要复述整段。"
) % {"name": VOICE_NAME, "ability": _ability_line()}


_DATA_SUBS = ("inbox", "rec", "img", "jobs", "skills", "sms", "calls",
              "org", "profiles")


def _ensure_data_dirs():
    """数据目录整个是挂进来的，镜像里没有——所以每次启动自己把要用的子目录建好。

    2026-12-10 踩过：data/inbox 不存在，收图那一步只会返回空路径，
    上层只能念"没看清"，图和"没看清"其实毫无关系。
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception:
        pass
    for sub in _DATA_SUBS:
        try:
            os.makedirs(os.path.join(DATA_DIR, sub), exist_ok=True)
        except Exception:
            pass


def store_path(name):
    """任务/消息都落在数据目录里，主 Agent 直接读这些文件就能看到。"""
    _ensure_data_dirs()
    return os.path.join(DATA_DIR, name)


def _append_jsonl(fname, obj):
    obj = dict(obj)
    obj.setdefault("at", store.now_str())
    obj.setdefault("voice", VOICE_NAME)
    obj.setdefault("ext", EXT)
    try:
        with open(store_path(fname), "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except Exception as e:
        log("写 %s 失败：%s" % (fname, e))
    return obj


def report(kind, payload):
    """双向都要留痕：本地 jsonl 给主 Agent 读，REPORT_URL 给外部 webhook。"""
    ev = {"kind": kind, "payload": payload}
    _append_jsonl("inbox.jsonl", ev)
    if REPORT_URL:
        def _post():
            try:
                req = urllib.request.Request(
                    REPORT_URL,
                    data=json.dumps({"voice": VOICE_NAME, "ext": EXT, "kind": kind,
                                     "payload": payload,
                                     "at": store.now_str()},
                                    ensure_ascii=False).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=5).read()
            except Exception as e:
                log("回传失败：", e)
        threading.Thread(target=_post, daemon=True).start()


def tasks_all():
    out = []
    try:
        with open(store_path("tasks.jsonl"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return out


TASK_HINT = re.compile(r"帮我|帮个|记一?下|记下|记住|记录|提醒|安排|待办|任务|跟进|处理一下|告诉豆包|通知豆包|推到|部署|重启")


# ---------------- 到点兑现：时间、通道、免打扰 ----------------

# 免打扰时段放在 data/tune.json（键 quiet_hours），这里只是老名字的兼容壳。
QUIET_HOURS = (behave.get("quiet_hours") or "").strip()

# 容器里 TZ 没真正生效，date 仍是 UTC；对外说的时间一律按北京时间，别用容器本地时间
CST = datetime.timezone(datetime.timedelta(hours=8))


def now_cn():
    """当前北京时间（naive，便于直接格式化）。"""
    return datetime.datetime.now(CST).replace(tzinfo=None)

_CN_NUM = {"零": 0, "〇": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn2num(s):
    """'五'->5，'十五'->15，'二十'->20，'半'->0.5，'3'->3；认不出返回 None。"""
    s = (s or "").strip()
    if not s:
        return None
    if s == "半":
        return 0.5
    if s in _CN_NUM:
        return _CN_NUM[s]
    m = re.match(r"^([一二两三四五六七八九])?十([一二三四五六七八九])?$", s)
    if m:
        tens = _CN_NUM.get(m.group(1), 1) if m.group(1) else 1
        ones = _CN_NUM.get(m.group(2), 0) if m.group(2) else 0
        return tens * 10 + ones
    try:
        return float(s) if "." in s else int(s)
    except Exception:
        return None


_REL_MIN = re.compile(r"(\d+|[一二两三四五六七八九十]+|半)\s*分钟\s*(?:之?后|以后)")
_REL_HOUR = re.compile(r"(\d+|[一二两三四五六七八九十]+|半)\s*个?\s*(?:小时|钟头)\s*(?:之?后|以后)")
_REL_DAY = re.compile(r"(\d+|[一二两三四五六七八九十]+)\s*(?:天|日)\s*(?:之?后|以后)")
_AT_CLOCK = re.compile(
    r"(今天|明天|明早|明晚|今晚|今早|后天)?\s*"
    r"(早上|上午|中午|下午|傍晚|晚上|夜里|凌晨)?\s*"
    r"(\d{1,2}|[一二两三四五六七八九十]+)\s*(?:点|时)\s*"
    r"(半|\d{1,2}|[一二两三四五六七八九十]+)?\s*分?")


_FUZZY_SOON = re.compile(r"到时候|过会儿|待会儿|一会儿|等会儿|晚点|晚些|尽快|待会")


def due_or_default(text, now=None):
    """读时间；读不出但说的是"一会儿/到时候"就当半小时。

    「到时候回个电话给我」这种话，人心里是有个数的，只是没说数字。
    追问"您说几点"会把人问烦（2026-12-05 真事：他回了句"没事了"就挂了）。
    """
    due, hint = parse_due(text, now)
    if due:
        return due, hint
    t = text or ""
    if re.search(r"半小时|半个钟头|半个小时", t):
        return (now or now_cn()) + datetime.timedelta(minutes=30), "半小时"
    if _FUZZY_SOON.search(t):
        return (now or now_cn()) + datetime.timedelta(minutes=30), "一会儿"
    return None, ""


def parse_due(text, now=None):
    """一句话里读出「什么时候响」。读不出返回 (None, "")。
    认这几种：五分钟后 / 半小时后 / 两个小时后 / 三天后 / 今天明天后天+几点几分。
    宁可认不出让人再说一句，也不猜一个错的点。"""
    now = now or now_cn()
    t = (text or "").strip()
    if not t:
        return None, ""

    # 模型按"现在是几点"自己算好的绝对时刻，直接用，别再猜一遍
    _iso = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T]+(\d{1,2}):(\d{2})", t)
    if _iso:
        try:
            d = datetime.datetime(int(_iso.group(1)), int(_iso.group(2)),
                                  int(_iso.group(3)), int(_iso.group(4)),
                                  int(_iso.group(5)))
            return d, _iso.group(0)
        except Exception:
            pass

    m = _REL_MIN.search(t)
    if m:
        n = _cn2num(m.group(1))
        if n:
            return now + datetime.timedelta(minutes=float(n)), m.group(0)

    m = _REL_HOUR.search(t)
    if m:
        n = _cn2num(m.group(1))
        if n:
            return now + datetime.timedelta(minutes=60.0 * float(n)), m.group(0)

    m = _REL_DAY.search(t)
    if m:
        n = _cn2num(m.group(1))
        if n:
            d = (now + datetime.timedelta(days=int(n))).replace(
                hour=8, minute=0, second=0, microsecond=0)
            return d, m.group(0)

    # 「半小时回个电话」「二十分钟提醒我」——口语里常不带"后"。
    # 只在带明确动作时认，免得把"一个小时的会"读成到点时间。
    _dur = re.search(r"(半|[\d一二三四五六七八九十两]+)\s*个?\s*(小时|钟头|分钟|分)",
                     t)
    if _dur and re.search(r"回电|回个?电|打给我|打电话|联系我|提醒我|叫我|喊我", t):
        n = 0.5 if _dur.group(1) == "半" else _cn2num(_dur.group(1))
        unit = _dur.group(2)
        if n:
            mins = 30.0 if (n == 0.5 and unit != "分钟" and unit != "分") else (
                60.0 * float(n) if unit in ("小时", "钟头") else float(n))
            return now + datetime.timedelta(minutes=mins), _dur.group(0)

    m = _AT_CLOCK.search(t)
    if m:
        day_w, seg_w, h_w, mi_w = m.group(1), m.group(2), m.group(3), m.group(4)
        hh = _cn2num(h_w)
        if hh is None or hh > 24:
            return None, ""
        mm = 0
        if mi_w:
            mm = _cn2num(mi_w)
            mm = 30 if mm == 0.5 else (mm or 0)
        seg = seg_w or ""
        if seg in ("下午", "傍晚", "晚上", "夜里") and hh < 12:
            hh = hh + 12
        if seg == "中午" and 1 <= hh <= 3:
            hh = hh + 12
        if seg == "凌晨" and hh == 12:
            hh = 0
        if hh >= 24 or mm >= 60:
            return None, ""
        d = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        if day_w in ("明天", "明早", "明晚"):
            d = d + datetime.timedelta(days=1)
        elif day_w == "后天":
            d = d + datetime.timedelta(days=2)
        elif not day_w:
            # 没说哪天、也没说上下午的「三点」，先按下午理解；还过点就顺到明天同一钟点。
            # 宁可当明天下午，也不能推成明天凌晨三点去吵人。
            bumped = False
            if not seg and hh <= 12 and d.replace(hour=hh + 12) > now:
                d = d.replace(hour=hh + 12)
                bumped = True
            if d < now - datetime.timedelta(seconds=30):
                d = d + datetime.timedelta(days=1)
                if not seg and not bumped and hh <= 12:
                    d = d.replace(hour=hh + 12)
        return d, m.group(0)

    return None, ""


# 「打电话」只是其中一种说法。用户说「电话通知我」「用电话叫我」「打电话说一声」，
# 意思一模一样，只认前一种就会出现「要电话却发了短信」这种答非所问。
# 要不要打电话，交给模型判断「他希望被怎样联系」，不维护说法表。
# 词表补不完，补一次漏一次，漏的时候就是「要电话却发了短信」。
CALL_WORD = re.compile(r"电话|通话|拨打|来电|打给我|打我|响一声|响铃")
SMS_WORD = re.compile(r"短信|微信|消息|发给我|字条")


def want_call(text):
    """到点打电话还是发短信。

    嘴上明说「电话」的，就别再让模型去猜——实测「半个小时后电话通知我起床」
    被判成短信，用户以为没执行。词能定的，词先定；词定不了才问模型。
    """
    t = text or ""
    hit_call, hit_sms = bool(CALL_WORD.search(t)), bool(SMS_WORD.search(t))
    if hit_call and not hit_sms:
        return True
    if hit_sms and not hit_call:
        return False
    return intent.want_call(text)


def _hhmm(s):
    h, m = s.strip().split(":")
    return int(h) * 60 + int(m)


def _quiet_ranges():
    out = []
    for seg in (behave.get("quiet_hours") or "").split(","):
        seg = seg.strip()
        if "-" not in seg:
            continue
        a, b = seg.split("-", 1)
        try:
            out.append((_hhmm(a), _hhmm(b)))
        except Exception:
            pass
    return out


# ---- 机器人互打的三根小护栏（2026-12-09 真机互打后加）----

_TOOL_JUNK = re.compile(r"<(?:tool_call|/?tool|function)[^>]*>[\s\S]*?(?:</(?:tool_call|tool)>|$)",
                        re.I)
_PARAM_JUNK = re.compile(r"</?(?:parameter|function)[^>]*>", re.I)


def _clean_speech(text):
    """把模型吐出来的协议残渣摘掉。摘完是空的，就干脆不吭声。"""
    t = str(text or "").strip()
    # 又退回老协议了：{"act":"say","text":"..."} —— 念 text，别念 JSON
    if t.startswith("{") and t.endswith("}") and '"act"' in t:
        try:
            d = json.loads(t)
        except Exception:
            d = None
        if isinstance(d, dict):
            act = str(d.get("act") or "")
            said = str(d.get("text") or d.get("say") or "").strip()
            if act in ("hangup", "bye", "end"):
                log("这句是动作 hangup，不念")
                return ""
            if said:
                return said
            return ""
    if "<" not in t:
        return t
    t = _PARAM_JUNK.sub("", _TOOL_JUNK.sub("", t))
    t = re.sub(r"<[^<>]{0,40}>", "", t)
    return re.sub(r"\s{2,}", " ", t).strip()


def _fillers():
    """各技能自己的垫场话（say_wait）。对面是机器人时，这些都不能当问题听。"""
    out = set()
    try:
        import darling.skills as _sk
        for s_ in _sk.load():
            w = str(getattr(s_, "say_wait", "") or "").strip(" 。，！？!?")
            if 2 <= len(w) <= 14:
                out.add(w)
    except Exception:
        pass
    for w in ("我查一下，稍等", "我看一下啊", "我看看啊", "稍等", "等一下啊"):
        out.add(w)
    return out


def _is_filler(text):
    """纯垫场句：短、且和某件技能的垫场话对得上（或含在里面）。"""
    t = str(text or "").strip(" 。，！？!?、,")
    if not t or len(t) > 16:
        return False
    try:
        for w in _fillers():
            if w and (t == w or w in t or t in w):
                return True
    except Exception:
        pass
    return False


def _robot_exts():
    """哪些号码是机器人自己（不是人）。机器人互打不看免打扰——那边没人睡觉。
    默认 1004 小丽 / 1005 小明；加新实例时用 VOICE_ROBOT_EXTS 追加。"""
    raw = os.environ.get("VOICE_ROBOT_EXTS", "1004,1005")
    return set(x.strip() for x in raw.split(",") if x.strip())


def in_quiet(ts=None):
    """这个时刻在不在免打扰里。默认 22:00-08:00 与 12:00-14:00。"""
    now = datetime.datetime.fromtimestamp(ts, CST).replace(tzinfo=None) if ts else now_cn()
    cur = now.hour * 60 + now.minute
    for a, b in _quiet_ranges():
        if a <= b:
            if a <= cur < b:
                return True
        elif cur >= a or cur < b:
            return True
    return False


def quiet_end(ts=None):
    """在免打扰里就返回它结束的那一刻，不在返回 None。"""
    now = datetime.datetime.fromtimestamp(ts, CST).replace(tzinfo=None) if ts else now_cn()
    cur = now.hour * 60 + now.minute
    for a, b in _quiet_ranges():
        if a <= b:
            if a <= cur < b:
                return now.replace(hour=b // 60, minute=b % 60, second=0, microsecond=0)
        else:
            if cur >= a:
                return (now + datetime.timedelta(days=1)).replace(
                    hour=b // 60, minute=b % 60, second=0, microsecond=0)
            if cur < b:
                return now.replace(hour=b // 60, minute=b % 60, second=0, microsecond=0)
    return None


def ts_of(s):
    """任务里的时间字符串（北京时间）-> unix 秒；认不出返回 0。"""
    try:
        d = datetime.datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S")
        return d.replace(tzinfo=CST).timestamp()
    except Exception:
        return 0


def fmt_due(d):
    return d.strftime("%Y-%m-%d %H:%M:%S")


def due_speak(d, now=None):
    """给人看的说法：马上 / 五分钟后 / 今天15:30 / 明天08:00。"""
    now = now or now_cn()
    delta = int((d - now).total_seconds())
    if 0 <= delta < 90:
        return "马上"
    if 90 <= delta < 3600:
        return "%d分钟后" % max(1, round(delta / 60.0))
    if d.date() == now.date():
        return "今天%02d:%02d" % (d.hour, d.minute)
    if (d.date() - now.date()).days == 1:
        return "明天%02d:%02d" % (d.hour, d.minute)
    return "%d月%d日%02d:%02d" % (d.month, d.day, d.hour, d.minute)


def add_task(text, source="call", extra=None, requester=None, due_text=None):
    tasks = tasks_all()
    tid = "T%03d" % (len(tasks) + 1)
    due, hint = parse_due(due_text) if due_text else (None, "")
    if due is None:
        due, hint = parse_due(text)
    made = now_cn()
    t = {"id": tid, "text": text, "status": "pending", "source": source,
         "voice": VOICE_NAME, "ext": EXT, "at": fmt_due(made),
         "created_at": made.strftime("%Y-%m-%d %H:%M:%S"),
         "requester": str(requester or "").strip(),
         "due_at": fmt_due(due) if due else None,
         "due_hint": hint or "",
         "channel": "call" if source in ("call", "skill", "learn") else "sms",
         "fallback": "sms"}
    if extra:
        t.update(extra)
    if not t.get("requester"):
        t["requester"] = str(t.get("to") or "").strip()
    try:
        with open(store_path("tasks.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(t, ensure_ascii=False) + "\n")
    except Exception as e:
        log("写任务失败：", e)
    report("task_new", t)
    return t


def edit_task(tid, **fields):
    """改一条待办（合并同类项时用：只改存在的字段）。"""
    tasks = tasks_all()
    hit = None
    for t in tasks:
        if t.get("id") == tid:
            for k, v in (fields or {}).items():
                if v not in (None, ""):
                    t[k] = v
            hit = t
    if hit is None:
        return None
    try:
        with open(store_path("tasks.jsonl"), "w", encoding="utf-8") as f:
            for t in tasks:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
    except Exception as e:
        log("改任务失败：", e)
        return None
    return hit


def _task_key(body):
    """这件事"给谁办什么"——模型抽出来，代码只做相等比较。

    为什么不直接问模型"是不是同一件"：同一个 9B 对同一对句子会一会儿说是一会儿说不是。
    但它说"要办的是吃药"很稳，剩下的事就不用它了。
    """
    try:
        got = llm_chat(
            [{"role": "user", "content": "要办的是哪件事？"}],
            ("只输出一行 JSON：{\"do\":\"这件事要做什么，2 到 6 个字，"
             "比如 吃药 / 洗脚 / 报天气 / 收袜子\",\"to\":\"办给谁，分机号或称呼，没有就空\"}\n"
             "要办的事：%s" % str(body or "")[:60]),
            timeout=6, max_tokens=60)
    except Exception as e:
        log("抽事项出错：", e)
        return None
    txt = str(got or "")
    try:
        j = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
    except Exception:
        return None
    do = re.sub(r"[^\w\u4e00-\u9fff]", "", str(j.get("do") or ""))[:8]
    if not do:
        return None
    to = re.sub(r"[^\w\u4e00-\u9fff]", "", str(j.get("to") or ""))[:12]
    # 「提醒喝水」和「喝水」是同一件事；「7点40提醒吃药」也就是吃药。
    # 时间和"提醒/通知"这种壳都不是要办的事，剥掉再比（文本归一，不替它判断）
    for _ in range(2):
        do = re.sub(r"^\d{1,2}\s*[点时:：]?\s*\d{0,2}\s*分?\s*", "", do) or do
        do = re.sub(r"^(半|一刻|整)?\s*(早上|上午|中午|下午|晚上|夜里|凌晨)?\s*", "", do) or do
        do = re.sub(r"^(提醒|通知|告诉|喊|让|叫)(我|他|她|您)?", "", do) or do
    if to and do.startswith(to) and len(do) > len(to):
        do = do[len(to):]
    return "%s|%s" % (to, do)


def _key_eq(a, b):
    """两个 key 是不是同一件事：事项相等或互相包含，给谁办允许一边留空。

    只是字符串比，"倒垃圾"和"王辉倒垃圾"该算一件——不然一通电话就记两条。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    ta, da = (a.split("|", 1) + [""])[:2]
    tb, db = (b.split("|", 1) + [""])[:2]
    if ta and tb and ta != tb:
        return False
    if not da or not db:
        return False
    if da == db:
        return True
    return (len(da) >= 2 and da in db) or (len(db) >= 2 and db in da)


def _task_key_of(t):
    """账上那条的 key：算过就存着，别每次再问一遍模型。"""
    k = str((t or {}).get("_key") or "")
    if k:
        return k
    k = _task_key(str((t or {}).get("text") or ""))
    if k and (t or {}).get("id"):
        try:
            edit_task(t["id"], _key=k)
        except Exception:
            pass
    return k


def _same_task_verdict(body, due, cands):
    """新这条和账上哪条同一件：比"给谁办什么"。模型抽的，代码比的。"""
    key = _task_key(body)
    if not key:
        return None
    for t in cands or []:
        if _key_eq(_task_key_of(t), key):
            return {"same": True, "keep": t.get("id"),
                    "due": str(t.get("due_at") or "")}
    return {"same": False}


def _tasks_groom(dry=False, limit=12):
    """让它自己看一眼账上的重复：同一件只留一条（same 用 do/to 比）。

    dry=True 只看不动（GET /groom?dry=1 用）。
    """
    pend = [t for t in tasks_all() if t.get("status") == "pending"][-limit:]
    keep_by_key = {}
    merged = []
    for t in pend:
        k = _task_key_of(t)
        if not k:
            continue
        hit_k = next((x for x in keep_by_key if _key_eq(x, k)), None)
        if hit_k is None:
            keep_by_key[k] = t
            continue
        first = keep_by_key[hit_k]
        if not dry:
            done_task(t.get("id"), "同一件事，并进 %s" % first.get("id"))
        merged.append({"merged": t.get("id"), "into": first.get("id"), "key": k})
        log("待办自净：%s 并进 %s（%s）" % (t.get("id"), first.get("id"), k))
    return {"checked": len(pend), "merged": merged, "dry": bool(dry)}


def done_task(tid, result=""):
    tasks = tasks_all()
    hit = None
    for t in tasks:
        if t.get("id") == tid:
            t["status"] = "done"
            t["result"] = result
            t["done_at"] = store.now_str()
            hit = t
    if hit is None:
        return None
    try:
        with open(store_path("tasks.jsonl"), "w", encoding="utf-8") as f:
            for t in tasks:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
    except Exception as e:
        log("更新任务失败：", e)
    report("task_done", hit)
    try:
        d_hooks.emit("task.done", {
            "robot": VOICE_NAME, "task_id": hit.get("id"),
            "text": str(hit.get("text") or "")[:120],
            "result": str(result or "")[:120],
            "due_at": hit.get("due_at") or "",
        })
    except Exception as e:
        log("回调事件失败：", e)
    return hit


def mark_task(tid, **kv):
    """给任务补字段（比如 needs_agent），不动 status。"""
    tasks = tasks_all()
    hit = None
    for t in tasks:
        if t.get("id") == tid:
            t.update(kv)
            hit = t
    if hit is None:
        return None
    try:
        with open(store_path("tasks.jsonl"), "w", encoding="utf-8") as f:
            for t in tasks:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
    except Exception as e:
        log("标记任务失败：", e)
    return hit


# 9B 爱顺口编查询结果：「快递查到了，停在杭州中转站」。账上根本没有这条结果，
# 电话里说出来就收不回。所以代码兜一道，不指望它每次都听话。
_FABRICATE = re.compile(r"查(到|好了|出来|过了)|在(路上|途中|转运)|已经(到|送|发)|中转站|派送")
_SELF_SKILLS = re.compile(r"天气|空气|汇率|股票|大盘|紫外线|日出|日落|气温")
HONEST_NO_RESULT = "这个还没查到结果，查到我就告诉您。"


def _ground(reply, brief):
    """账上没结果，就别让"查到了"出口。只看这通真有没办完的事，别误伤查天气。"""
    if not reply or not brief:
        return reply
    if brief.get("resolved"):          # 这通电话手上确实有结果，随便它说
        return reply
    if not brief.get("open_tasks"):
        return reply
    if _FABRICATE.search(reply) and not _SELF_SKILLS.search(reply):
        log("答话里编了查询结果，改成实话：%s" % reply[:40])
        return HONEST_NO_RESULT
    return reply


# 换脑子的开关：开了就由模型每轮自己决定说什么、办什么；不开还是老路。
# 先只在小丽（fs-voice）上开，听完效果再给小明。
# 开不开 agent 模式只看显式配置。以前是"VOICE_NAME 是小丽/小明就开"，
# 改个名字整个脑子会静默退回老协议——那是最难查的一类故障。
# 优先级：环境变量 > data/tune.json 的 agent_loop > 默认开。
AGENT_LOOP = bool(behave.get("agent_loop"))


def llm_chat(messages, system, timeout=8, max_tokens=200):
    """把整段 system 交给模型（由调用方自己写）。失败返回 None。"""
    if not LLM_URL:
        return None
    body = {
        "model": LLM_MODEL,
        "messages": ([{"role": "system", "content": system}] + list(messages)[-10:]),
        "temperature": 0.4,
        "max_tokens": max_tokens,
    }
    if LLM_MODEL.startswith("deepseek"):
        body["reasoning_effort"] = "none"
    req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
        **({"Authorization": "Bearer " + LLM_KEY} if LLM_KEY else {}),
    })
    t0 = time.time()
    for _try in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode())
            out = (d["choices"][0]["message"].get("content") or "").strip()
            log("脑子 %0.2fs：%s" % (time.time() - t0, out[:80]))
            return out or None
        except Exception as e:
            if _try == 2:
                log("脑子调用失败：", e)
                return None
            time.sleep(0.3)


def llm_tools(messages, system, timeout=12, max_tokens=300, tools=None):
    """带 tools 的一次调用。返回整条 assistant 消息（含 tool_calls），失败返回 None。

    和 llm_chat 的区别只有一处：这里把工具表塞进请求，让模型在协议层说"我要调谁"。
    它返回的是结构化字段，不用再解析一行 JSON 文本。
    """
    if not LLM_URL:
        return None
    spec = tools if tools is not None else d_toolbox.specs()
    if not spec:
        return None
    body = {
        "model": LLM_MODEL,
        "messages": ([{"role": "system", "content": system}] + list(messages)[-10:]),
        "temperature": 0.4,
        "max_tokens": max_tokens,
        "tools": spec,
        "tool_choice": "auto",
    }
    if LLM_MODEL.startswith("deepseek"):
        body["reasoning_effort"] = "none"
    req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
        **({"Authorization": "Bearer " + LLM_KEY} if LLM_KEY else {}),
    })
    t0 = time.time()
    for _try in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode())
            m = d["choices"][0].get("message") or {}
            calls = m.get("tool_calls") or []
            log("工具调用 %0.2fs：%s%s" % (
                time.time() - t0,
                ",".join((c.get("function") or {}).get("name", "?") for c in calls) or "-",
                ("｜" + (m.get("content") or "")[:60]) if m.get("content") else ""))
            return m
        except Exception as e:
            if _try == 2:
                log("工具调用失败：", e)
                return None
            time.sleep(0.3)


PHONE_NO_TOOL = ("电话里别写任何「工具：」开头的行，系统自己会查。"
                 "能查的只有天气、空气、汇率、股市、日出日落、紫外线；"
                 "别的查不了就说查不了，别说「我查一下」，也别现编结果。")


def llm_reply(messages, timeout=8, brief=None, tools=True):
    """接 OpenAI 兼容接口；失败返回 None，由固定话术兜底。"""
    if not LLM_URL:
        return None
    body = {
        "model": LLM_MODEL,
        "messages": ([{"role": "system", "content": SYSTEM_PROMPT + chr(10) + "【现在】" + _now_line()
                                              + "涉及日期、星期、时间照这个说，不要自己推算。"
                                              + (chr(10) + dbrief.render(brief) if brief else "")
                                              + chr(10) + (tool_prompt(_last_user(messages)) if tools
                                                           else PHONE_NO_TOOL)}]
                     + messages[-6:]),
        "temperature": 0.6,
        "max_tokens": 240,
    }
    if LLM_MODEL.startswith("deepseek"):
        # 这家的 deepseek-flash 默认会先长篇思考，电话里等不起，直接关掉
        body["reasoning_effort"] = "none"
    req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
        **({"Authorization": "Bearer " + LLM_KEY} if LLM_KEY else {}),
    })
    t0 = time.time()
    data = None
    for _try in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
            break
        except Exception as e:
            if _try == 2:
                log("大模型调用失败，回退固定话术：", e)
                return None
            # 上游偶尔 503 / 冷启动卡住；一次就放弃，整通电话就全是兜底话
            # （12-05 那通「跟傻子一样」的电话，逐句都是「嗯，您说的我记下了」）
            log("大模型第一次失败（%s），重试一次" % str(e)[:40])
            time.sleep(0.4)
    try:
        msg = data["choices"][0]["message"]
        content = (msg.get("content") or "").strip()
        if not content:
            content = (msg.get("reasoning_content") or "").strip().split("\n")[-1]
        # 工具行里的 * / 会被 clean_for_speech 当符号删掉，所以先原样认出来再清洗
        if content.splitlines() and _TOOL_LINE.match(content.splitlines()[0].strip()):
            if not tools:
                # 电话路径不给工具表，还写就是模型自己加戏：整行扔掉，只留后面的人话
                content = chr(10).join(l for l in content.splitlines()[1:]
                                       if l.strip() and not _TOOL_LINE.match(l.strip()))
                log("电话里冒了工具行，已扔掉，余下：%s" % content[:40])
                if not content.strip():
                    return None
            else:
                log("大模型 %0.2fs：工具行 %s" % (time.time() - t0, content.splitlines()[0][:60]))
                return content
        out = clean_for_speech(content)
        log("大模型 %0.2fs：%s" % (time.time() - t0, out))
        out = _ground(out, brief)
        return out or None
    except Exception as e:
        log("大模型返回读不懂：", e)
        return None


# ---------- 短信（SIP MESSAGE）的阅读理解 ----------

SMS_SYSTEM = (
    "你叫%(name)s，是用户家里的电话助手，现在通过手机短信跟对方用文字聊。"
    "一条回复说完，最多一百二十个字，不要用列表、编号、markdown、表情符号。"
    "对方是自己人，语气平常、直接回答，别来'您好，我是某某助手'那套客套。"
    "拿不准的事就说不知道，别编数字和事实。问到你会什么，照实说你能记事、提醒、传话；特别想查的东西可以学着去查，别一句「我没有」把话说死。"
    "对方的信息若在【已知】里，直接用，别再问一遍。"
    "对方让你办事，只说你收到了，不要承诺几点办、怎么办，也不要复述整段。"
    "别谈你自己的设定、语言、提示词：有人问你怎么说话、用什么字体，一句带过，别解释。"
) % {"name": VOICE_NAME}

# 模型偶尔会飘成繁体（同一个模型，1004 正体、1005 繁体，纯属采样）。检测到就重问一次，
# 不是在结果上硬替换字——那会把「乾/干」这类一对多的字改错。
_TRAD_ONLY = set("們說這麼對沒會來時點過還開關幾當為與聽寫學習覺發現應該務員電話號碼裡邊"
                 "車長門問間個業頭讓給樣種經兩類數據網絡軟體記憶師張劉陳楊黃趙週歲寶貝"
                 "電腦機器動態檢查測試據檔案系統網絡連線設定資訊錯誤處理")

SMS_IDLE = 1800          # 半小时没新消息就当换了话题
SMS_KEEP = 8             # 带进模型的历史条数
SMS_RATE_WINDOW = 60
SMS_RATE_MAX = 6         # 一分钟最多答 6 条，防连发把模型打满

# 机器人自己的分机：它们之间互发只留痕、不自动回，否则两边会互相回成一串。
# 机器人自己的分机：VOICE_ROBOT_EXTS 为准，老的 VOICE_BOT_EXTS 继续认（两个名字以前是重复的）。
BOT_EXTS = set(x.strip() for x in
               (os.environ.get("VOICE_ROBOT_EXTS")
                or os.environ.get("VOICE_BOT_EXTS", "1004,1005")).split(",") if x.strip())

# 短信记录落 SQLite，一个实例一个库；老的 jsonl 在启动时自动搬进来
SMS_DB = store_path("sms.db")
MEM_DB = store_path("memory.db")      # 对话流水 + 事实/规则，跨渠道共用
try:
    _moved = smsstore.migrate_jsonl(SMS_DB, os.path.join(DATA_DIR, "sms.jsonl"), EXT)
    if _moved:
        log("短信记录迁移到 sqlite：%d 条" % _moved)
except Exception as _e:
    log("短信记录迁移失败：", _e)

_sms_threads = {}
_sms_rate = {}
_sms_lock = threading.Lock()


def _sms_is_receipt(ctype, body):
    """送达回执 / 正在输入 / presence 这些是协议层的东西，不是人说的话。

    手机客户端收到我们的短信后会回一条 message/imdn+xml 的"已送达"通知，
    以前把它当用户消息回，对方再回执，来回滚成几十条。
    """
    c = (ctype or "").lower()
    if any(k in c for k in ("imdn", "delivery-notification", "im-iscomposing",
                            "cpim", "pidf", "sipfrag", "message/feedback")):
        return True
    b = (body or "")[:600].lower()
    return ("<imdn" in b) or ("delivery-notification" in b) or ("<iscomposing" in b)


_sms_seen = {}
_sms_seen_lock = threading.Lock()


def _sms_dup(num, body, window=60):
    """同一个人 60 秒内发来一模一样的话，只答一次（客户端重发、网络重传）。"""
    key = (num, (body or "").strip()[:200])
    now = time.time()
    with _sms_seen_lock:
        last = _sms_seen.get(key)
        _sms_seen[key] = now
        if len(_sms_seen) > 500:
            for k in [k for k, v in _sms_seen.items() if now - v > 600]:
                _sms_seen.pop(k, None)
    return bool(last and now - last < window)


def _sms_binary(body, ctype):
    """图片/文件能不能当文本读：ctype 是 image/ 或有 NUL 的都是二进制。"""
    if (ctype or "").lower().startswith("image/"):
        return True
    if (ctype or "").lower().startswith("application/"):
        return True
    return ("\x00" in body) or ("\udc00" in body)


def _sms_rate_ok(num):
    now = time.time()
    with _sms_lock:
        arr = [t for t in _sms_rate.get(num, []) if now - t < SMS_RATE_WINDOW]
        _sms_rate[num] = arr
        if len(arr) >= SMS_RATE_MAX:
            return False
        arr.append(now)
        return True


def build_brief(num, text="", job_id="", incoming=False):
    """打电话前先备课：为什么打、账上记着他什么、他最近说了什么。

    在这之前外呼只有一句 say —— 模型不知道自己为什么打、上次聊到哪，
    用户一追问「我让你查的快递呢」就只能靠正则去猜（2026-12-05 那次"跟傻子一样"）。
    备课把它补上：账本原文、到点时间、这个人最近说过的话，全塞进【这通电话】。
    """
    try:
        num = str(identity.digits_of(num) or num or "")
        pid, _why = identity.resolve(num) if num else (None, "")
        rows = tasks_all()
        task = {}
        ref = str(job_id or "")
        tid = ref.split("-", 1)[1] if ref.startswith("task-") else ""
        if tid:
            for t in rows:
                if str(t.get("id")) == tid:
                    task = t
                    break
        if not task and text:
            for t in reversed(rows):
                if str(t.get("say") or "") == text or str(t.get("text") or "") == text:
                    task = t
                    break
        pend, done = [], []
        for t in rows:
            who = str(t.get("requester") or t.get("to") or "")
            if who != num:
                continue
            if str(t.get("status")) == "cancelled":
                continue                 # 撤了的事别进备课，模型会照着它乱说
            (pend if str(t.get("status")) == "pending" else done).append(t)
        mine = pend[:5] + done[-2:]      # 没办完的都带上，办完的只带最近两条
        chats = memory.recent(MEM_DB, peer=num, limit=8) if num else []
        facts = memory.prompt_block(MEM_DB, pid) if pid else ""
        who = ""
        if pid:
            who = str((identity.get_person(pid) or {}).get("name") or "")
        return dbrief.build(num, text=text, task=task, tasks=mine,
                            chats=chats, facts=facts, voice=VOICE_NAME,
                            who=who, incoming=incoming,
                            reach=d_reach.hint_for(num))
    except Exception as e:
        log("备课失败：", e)
        return {}


_LEARN_Q = queue.Queue(maxsize=20)
_LEARN_STARTED = False


def _remember(num, text, channel, direction="in", pid=None):
    """一句话进来或出去：落流水；进来的再让模型看看有没有值得记的。
    写不进去、模型不回，都只记日志，绝不影响这一次回话。"""
    try:
        if not (text or "").strip():
            return []
        if pid is None:
            pid, _why = identity.resolve(num)
        pid = pid or ""
        memory.log_chat(MEM_DB, num, channel, direction, text, person=pid)
        if direction != "in" or not pid:
            return []
        # 机器人之间的话不进长期记忆：两台互相通报的事，不该变成对方主人的规矩
        try:
            if identity.digits_of(num) in _robot_exts():
                return []
        except Exception:
            pass
        # 2026-12-13 关掉"每句自动提炼规矩"：9B 判断不住，闲话被记成规矩，
        # 反过来把她的提示词污染成"以后每次都要说哦知道了好拜拜"，行为就乱了。
        # 长期记忆改由明确指令触发（记住/以后都这样），默认不再对每句闲话判断。
        if LEARN_MODE == "all":
            _learn_enqueue(pid, text, "%s:%s" % (channel, num))
        return []
    except Exception as e:
        log("记忆写入失败：", e)
        return []


LEARN_SYSTEM = """你是电话机器人（8k 电话线，转写常听错）。下面是主人刚在电话里说的一句话。你只判断一件事：这句话里，他有没有给"我"立一条**长期**规矩——以后都得照这么办的那种。

算：明确的长期要求，比如"以后每天七点提醒我吃药""以后别在十点后打给我""我不吃辣"。
不算是这样的（这几条你必须判"不算"，一条都不许记）：
- "以后回电话是几点啊" —— 问句，带"以后"也是问；
- "不要再打了" —— 抱怨，是让你别做某件事；
- "一定要能降你缺點連与能降你guitar生olun成高高高" —— 转写乱码，中英文杂串、读不通；
- "十分钟后提醒我收衣服" —— 一次性的事；
- "嗯""那个""喂" —— 碎片。
判据（自己问自己）：这句话**读得通**吗？读不通就是转写坏了，坏话不算数；
说得通再看：这是"以后一直照办"的要求，还是"现在办一下"的事？
一次性的只办不记；长期要求才记。

只回一行 JSON，不要别的字：
{"rules":["照他说的原话，别改写"],"prefs":["长期喜好/忌口，没有就空"],"name":""}
没有就回 {"rules":[],"prefs":[],"name":""}"""


def _learn_enqueue(pid, text, source):
    """把一句话排进记忆判断队列：一个消费者，排满了就丢，宁可少记也不堵电话。"""
    global _LEARN_STARTED
    try:
        if not _LEARN_STARTED:
            _LEARN_STARTED = True
            threading.Thread(target=_learn_worker, daemon=True).start()
        _LEARN_Q.put_nowait((pid, text, source))
    except queue.Full:
        log("记忆判断排队满了，这句先不判")
    except Exception as e:
        log("记忆判断入队失败：", e)


def _learn_worker():
    while True:
        item = _LEARN_Q.get()
        try:
            _learn_by_model(*item)
        except Exception as e:
            log("记忆判断线程出错：", e)


def _learn_by_model(pid, text, source, timeout=12):
    """让模型判断这句话里有没有长期规矩，有就落库。失败只记日志。"""
    try:
        raw = llm_chat([{"role": "user", "content": text}], LEARN_SYSTEM,
                       timeout=timeout, max_tokens=200)
        if not raw:
            log("记忆判断：模型这轮没回（超时或空），这句先不记")
            return
        s = str(raw)
        i, j = s.find("{"), s.rfind("}")
        if i < 0 or j < i:
            log("记忆判断没按格式回：%s" % s[:80])
            return
        got = json.loads(s[i:j + 1])
        if not isinstance(got, dict):
            return
        for rule in (got.get("rules") or [])[:3]:
            rule = str(rule or "").strip()[:120]
            if len(rule) < 4:
                continue
            if memory.similar(MEM_DB, pid, rule):
                log("模型认下的规矩跟库里重了，跳过：%s" % rule)
                continue
            if memory.set_fact(MEM_DB, pid, "rule", memory.rule_key(rule), rule,
                               source, confidence="stated"):
                log("模型认下一条规矩：%s" % rule)
        for pref in (got.get("prefs") or [])[:3]:
            pref = str(pref or "").strip()[:120]
            if len(pref) < 3:
                continue
            if memory.similar(MEM_DB, pid, pref):
                log("模型认下的偏好跟库里重了，跳过：%s" % pref)
                continue
            if memory.set_fact(MEM_DB, pid, "preference",
                               memory.rule_key("p:" + pref), pref,
                               source, confidence="inferred"):
                log("模型认下一条偏好：%s" % pref)
        name = str(got.get("name") or "").strip()[:20]
        if name:
            # 名字照旧不直接改档案（转写最易错），只留一句他这么说过
            log("听到名字（未写入档案）：%s 自称 %s" % (pid, name))
    except Exception as e:
        log("模型记忆判断失败：", e)



def sms_text(s):
    s = re.sub(r"```.*?```", "", s or "", flags=re.S)
    s = re.sub(r"[*_`#>~]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > 160:
        s = s[:160].rsplit("。", 1)[0] + "。"
    return s


def sms_llm(messages, timeout=30, sys_extra=""):
    """短信可以慢慢想，超时放宽到 30 秒；失败返回 None，由人话兜底。
    sys_extra 是这个人的长期记忆：规则、事实、偏好。"""
    if not LLM_URL:
        return None
    sys_text = (SMS_SYSTEM
                + chr(10) + "【现在】" + _now_line()
                + "涉及日期、星期、时间一律照这个说，不要自己推算；农历不清楚就说不清楚。"
                + chr(10) + tool_prompt()
                + ((chr(10) + "【已知】" + chr(10) + sys_extra) if sys_extra else ""))
    body = {
        "model": LLM_MODEL,
        "messages": [{"role": "system", "content": sys_text}] + messages[-SMS_KEEP:],
        "temperature": 0.5,
        "max_tokens": 300,
    }
    if LLM_MODEL.startswith("deepseek"):
        body["reasoning_effort"] = "none"
    req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
        **({"Authorization": "Bearer " + LLM_KEY} if LLM_KEY else {}),
    })
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
        m = data["choices"][0]["message"]
        raw = (m.get("content") or "").strip()
        if raw.splitlines() and _TOOL_LINE.match(raw.splitlines()[0].strip()):
            log("短信模型 %0.2fs：工具行 %s" % (time.time() - t0, raw.splitlines()[0][:60]))
            return raw          # 工具行原样给 agent，别做符号清洗
        out = sms_text(raw)
        # 模型会飘成繁体，系统提示压不住，出口处直接确定性转简体（OpenCC 字表）。
        if out:
            out = zh.to_simplified(out)
        log("短信模型 %0.2fs：%s" % (time.time() - t0, out))
        return out or None
    except Exception as e:
        log("短信模型调用失败：", e)
        return None


_DELEG_RE = re.compile(
    r"(?:给|叫|让|跟)\s*(?P<who>小丽|小明|1004|1005)\s*(?:打个|打|去个)?\s*电话"
    r"|(?:给|叫|让)\s*(?P<who2>小丽|小明)\s*(?:在|到)?")


def _sms_delegate(num, body):
    """「给1005打个电话，让他在半小时后通知我起床」——这是托付，不是提醒。

    以前这条路一个字都不落库，模型嘴上说「好的我记下了」，其实什么都没发生
    （2026-12-06 用户：让小丽打给1005，结果小丽只跟他聊了两句）。
    现在：真给那个机器人打过去，把事用一句它听得懂的话交代清楚。
    """
    b = (body or "").strip()
    if not b or len(b) > 200:
        return None
    m = _DELEG_RE.search(b)
    if not m:
        return None
    who = m.group("who") or m.group("who2") or ""
    ext = {"小丽": "1004", "小明": "1005"}.get(who, identity.digits_of(who) or who)
    if ext not in _robot_exts():
        return None
    if not re.search(r"电话|联系|通知|提醒|叫我|喊我|说一声", b):
        return None
    due, _hint = parse_due(b)
    # 说给对方的原话：把「让我叫他干什么」剥出来
    say = b
    for cut in ("打个电话", "打电话", "电话"):
        if cut in say:
            say = say.split(cut, 1)[-1]
    say = re.sub(r"^(给|让|叫|他|她|它|你|我|一下|在|到)+", "", say).strip(" 。，,！!")
    say = re.sub(r"^(半小时|半个小时|一小时|十分钟|\d+分钟)(以后|之后|后)?", "", say).strip(" 。，,！!")
    say = re.sub(r"^(通知|提醒|叫|喊)(一下)?", "", say).strip(" 。，,！!") or "该办的事了"
    when = due_speak(due) if due else "到点"
    line = "帮我记一下：%s给%s打个电话，说「%s」。" % (
        (when if due else ""), num, say[:40])
    try:
        r = BOT.call_out(ext, line, "normal")
        log("短信托付 %s：%s -> %s" % (ext, line[:50], r))
    except Exception as e:
        log("短信托付失败：", e)
        return "我这边没打通%s，这事没交代成。" % who
    return "好，我这就打给%s交代：%s给%s打电话，提醒%s。" % (who or ext, when, num, say[:24])


def sms_try_reminder(num, body):
    """文字里的「到点提醒我 X」：先落库，再如实回一句。
    落了库才敢说「我提醒你」；没说时间就问，不许空口答应。"""
    t = (body or "").strip()
    if not t or len(t) > 200:
        return None
    if not re.search(r"提醒|叫我|喊我|通知我|别忘了|到点", t):
        return None
    due, hint = parse_due(t)
    if not due:
        return "什么时候提醒？给个点，比如「五分钟后」或者「明天八点」，我记下来。"
    m = re.search(r"(?:提醒|叫|喊|通知)(?:我|一下我|一下)?\s*(.+)$", t)
    what = (m.group(1) if m else t).strip(" 。，,！!")
    what = re.sub(r"^(一下|我)", "", what).strip() or "这件事"
    channel = "call" if want_call(t) else "sms"
    extra = {"to": num, "channel": channel, "say": what,
             "due_at": fmt_due(due), "due_hint": hint}
    add_task(t, source="sms", extra=extra, requester=num)
    log("提醒落库：%s -> %s %s" % (t[:30], fmt_due(due), channel))
    when = due_speak(due)
    if extra.get("deferred_until"):
        end = datetime.datetime.strptime(extra["deferred_until"], "%Y-%m-%d %H:%M:%S")
        return "记下了，%s。那会儿是免打扰，我到%s再提醒你%s。" % (when, due_speak(end), what)
    if channel == "call":
        return "记下了，%s给你打电话，提醒你%s。" % (when, what)
    return "记下了，%s发短信提醒你%s。" % (when, what)


_LOOK_STOP = ("帮我", "查一下", "查下", "一下", "今天", "明天", "昨天", "现在", "怎么", "什么",
              "多少", "情况", "可以", "能不能", "有没有", "请问", "麻烦", "我想")


_LOOK_PLACES = ("北京", "上海", "广州", "深圳", "成都", "杭州", "南京", "武汉",
                "西安", "重庆", "天津", "苏州", "青岛", "长沙", "郑州", "厦门",
                "香港", "澳门", "台北", "东京", "首尔", "曼谷", "新加坡")
_LOOK_NOUNS = ("机票", "航班", "飞机", "高铁", "火车", "动车", "票价", "机场", "起飞",
               "降落", "天气", "暴雨", "台风", "限号", "限行", "油价", "电价", "水价",
               "放假", "地铁", "停运", "封路", "交通管制", "余票", "车次")


def _no_data_line(t):
    """查过、没查到：给一句实话，别拿模型的世界知识顶实时数据。
    机票价格、航班时刻这种，编一句错的比说不知道贵得多。"""
    t = str(t or "")
    if re.search(r"机票|航班|飞机|票价|起飞|降落", t):
        return ("机票和航班的实时信息我这边没有数据源，查不到，也不敢瞎报一个价。"
                "你自己在订票平台上看一眼最准；要我帮你查别的就说。")
    if re.search(r"高铁|火车|动车|车次|余票", t):
        return "车次和余票的实时信息我这边查不到，12306 上看最准。"
    # 2026-12-13 用户嫌这句话"讨厌"：像在跟人打官腔。换成一句人话。
    return "这个我这儿查不到，你换个说法我再试试。"


def _query_keys(t):
    """从问题里挑出"必须出现在资料里"的关键词：地名、名词。"""
    t = str(t or "")
    keys = [c for c in ("北京", "上海", "广州", "深圳", "成都", "杭州", "南京", "武汉",
                        "西安", "重庆", "天津", "苏州", "青岛", "长沙", "郑州", "厦门",
                        "香港", "澳门", "台北", "东京", "首尔", "曼谷", "新加坡") if c in t]
    for w in _LOOK_NOUNS:
        if w in t:
            keys.append(w)
    if not keys:
        # 没抓到明确名词，退回长一点的实词
        keys = [x for x in re.findall(r"[\u4e00-\u9fa5]{2,4}", t) if x not in _LOOK_STOP][:4]
    return keys


def _lookup_answer(t, fetch_timeout=8, llm_timeout=20, bodies=2):
    """去网上查一段，压成能直接念的一两句。查不到返回空串。
    资料和结论分开：资料原样给模型，结论必须能落回资料，别让它自由发挥。"""
    try:
        mat = websearch.digest(t, limit=4, timeout=fetch_timeout,
                               bodies=bodies, body_timeout=fetch_timeout)
    except Exception as e:
        log("联网查出错：", e)
        return ""
    if not mat:
        return ""
    # 搜回来的东西跟问题八竿子打不着（"上海到北京机票"搜回一堆日历黄历），
    # 这时候喂给模型只会让它顺着资料编。宁可说查不到。
    keys = _query_keys(t)
    keys = keys if isinstance(keys, list) else [keys]
    nouns = [k for k in keys if k in _LOOK_NOUNS]
    places = [k for k in keys if k in _LOOK_PLACES]
    if nouns and not any(n in mat for n in nouns):
        log("资料里没有 %s，判查不到" % "、".join(nouns))
        return ""
    if places and not all(p in mat for p in places):
        log("资料里缺地点 %s，判查不到" % "、".join(p for p in places if p not in mat))
        return ""
    # 地点和名词得在同一段里挨着出现：搜「深圳限行」搜到一段讲北京限行的，也不算数
    if places and nouns:
        near = False
        for p in places:
            i = mat.find(p)
            while i >= 0 and not near:
                seg = mat[max(0, i - 80): i + 80]
                if any(n in seg for n in nouns):
                    near = True
                i = mat.find(p, i + 1)
        if not near:
            log("地点和 %s 不在同一段，判查不到" % "、".join(nouns))
            return ""
    if keys and not any(k in mat for k in keys):
        log("资料和问题不相关（关键词 %s），判查不到" % "、".join(keys[:5]))
        return ""
    ask = ("用户问：%s\n"
           "照着下面刚查到的资料，用一两句话回答。口语，不要编号、不要列表、不要出处。\n"
           "只说对方问的那一件事，不要顺手把整份通知念完；总共别超过七十字。\n"
           "资料只提到一部分，就把能确定的那部分说出来，比如时间、地点、数字，别一句「查不到」打发人；\n"
           "资料互相打架，就说「几种说法不太一样」；一个字都没有，才说没查到。任何数字都必须能在资料里找到，不许自己补。\n"
           "资料没提到的事（有没有票、有没有直达、要不要转机、几点起飞）就说不知道，不许推测，也不许说「明天有早班机」这种资料里没有的话。\n"
           "不要写「工具：…」，你不是在调工具。\n\n"
           "【资料】\n%s" % (t, mat))
    try:
        ans = sms_llm([{"role": "user", "content": ask}], timeout=llm_timeout,
                      sys_extra="你现在是替主人查东西：只依据给定资料说话，资料没有的就直说没查到。")
    except Exception as e:
        log("查资料总结出错：", e)
        return ""
    ans = " ".join((ans or "").split())
    ans = re.sub(r"^(资料显示|根据资料|网上说)[，,]?", "", ans)
    # 嘴里说"资料没明确/没写清楚"，前面那半句就成了瞎断；这种直接判没查到
    if re.search(r"资料(里)?(并)?没(有)?(明确|写清|提到|说)|资料不足|没查到具体|查不到具体", ans):
        log("模型自己承认没依据：%r" % ans[:40])
        return ""
    # 查资料这条路上它还是写工具行：真跑一次，再把结果交给它说一句
    m = _TOOL_LINE.match(ans)
    if m:
        try:
            res = _tool_result(m.group(1), m.group(2).strip(), t, sms_llm, "lookup")
        except Exception as e:
            log("查资料里调工具失败：", e)
            res = ""
        if not res:
            return ""
        try:
            ans = sms_llm([{"role": "user", "content":
                            "工具结果：%s\n用户问：%s\n就这个结果用一句话回答，不要写工具行。"
                            % (res, t)}],
                          timeout=llm_timeout,
                          sys_extra="只依据工具结果说话，结果里没有的就说不知道。")
        except Exception:
            ans = res
        ans = " ".join((ans or "").split())
        if _TOOL_LINE.match(ans):
            ans = res
    return ans[:140]


_RECALL_RE = re.compile(r"我刚才说(的|了什么|啥)|上一条(短信|消息)|我上次说(的|了什么)")


def _recall_line(num):
    """把上一句进来说的话找出来——这是记忆，不是查资料。"""
    try:
        hist = memory.recent(MEM_DB, peer=num, limit=6) or []
    except Exception:
        hist = []
    said = [r.get("body") for r in hist if r.get("direction") == "in" and (r.get("body") or "").strip()]
    if not said:
        return "我这儿还没记到你说过的话。"
    last = said[-1].strip()
    return "你上一句说的是：%s" % last[:60]


def _merge_frag(prev, frag):
    """「那明天呢」+ 上一句「今天下午会不会下雨」-> 「明天下午会不会下雨」。
    小模型看不出省略了主语，只能替它把话补全。"""
    t = str(frag or "")
    when = ""
    for w in ("明天", "后天", "今天", "今晚", "明早", "下周"):
        if w in t:
            when = w
            break
    part = ""
    for w in ("上午", "下午", "晚上", "早上", "中午"):
        if w in t:
            part = w
            break
    topic = str(prev or "")
    topic = re.sub(r"^(哎|诶|嗯|那个|我说|帮我|麻烦|请|你)", "", topic).strip()
    topic = re.sub(r"今天|明天|后天|今晚|明早|上午|下午|晚上|早上|中午", "", topic).strip()
    topic = re.sub(r"帮我|麻烦|看看|查查|查一下|看一下|问一下|想问|想知道|一下", "", topic)
    topic = re.sub(r"[，,。！!？?、\s]+", "", topic).strip()
    if not topic:
        return t
    return "%s%s%s" % (when, part, topic)


def _sms_callback(num, body):
    """短信里交代回电：落一条 call 待办，回一句准话。不是回电的一律返回空。"""
    t = (body or "").strip()
    if not t:
        return ""
    if not (dialogue.CALLBACK.search(t) or re.search(r"回电", t)):
        return ""
    due, _hint = due_or_default(t)
    if not due:
        return ""
    num2 = identity.digits_of(num) or str(num or "")
    if not num2:
        return ""
    try:
        task = add_task(t, source="call", requester=num2,
                        extra={"to": num2, "say": "喂，我是小丽，刚才您让我回个电话，您现在方便说吗？",
                               "kind": "callback"})
        log("短信约回电：%s -> %s" % (task.get("id"), fmt_due(due)))
    except Exception as e:
        log("短信约回电落库失败：", e)
        return ""
    return "好，%s给您打过来。" % due_speak(due)


_BOT_BY_NAME = {"小丽": "1004", "小明": "1005"}


def _agent_add_task(num, body, due=None, to=None, menu=None):
    # 同一件事、同一个点，账上已经有了就不再记一条。
    # 2026-12-06：一次通话里同一句被记了两遍（T031/T032），到点连打两通，
    # 主人以为它抽风。去重是执行层的事，不是替它判断这句话什么意思。
    try:
        _d, _ = parse_due(due) if due else (None, "")
        if _d is None:
            _d, _ = parse_due(body)
        _key = fmt_due(_d)[:16] if _d else ""
        for old_t in tasks_all():
            if old_t.get("status") != "pending":
                continue
            if str(old_t.get("text") or "").strip() != str(body or "").strip():
                continue
            if str(old_t.get("due_at") or "")[:16] == _key:
                log("同一条待办已经有了：%s，不再记" % old_t.get("id"))
                return old_t
    except Exception as _e:
        log("查重出错：", _e)
    t = add_task(body, source="call", requester=num, due_text=(due or None),
                 extra=dict({"to": identity.digits_of(str(to or "")) or num},
                            **({"menu": menu} if menu else {})))
    try:
        d_hooks.emit("message.left", {
            "robot": VOICE_NAME, "from": str(num or ""),
            "text": str(body or "")[:160], "task_id": t.get("id")})
    except Exception as e:
        log("回调事件失败：", e)
    for c in list(BOT.calls.values()):
        try:
            if identity.digits_of(c.peer) == str(num):
                c.new_tasks.append(t)
        except Exception:
            pass
    return t


def delegate_to(ext, who, what, due=""):
    """把事托给别人：打过去，用一句它听得懂的话交代。"""
    ext = _BOT_BY_NAME.get(str(ext or "").strip(), identity.digits_of(str(ext or "")))
    if ext not in _robot_exts():
        log("托付目标不认：%r" % ext)
        return False
    body = str(what or "").strip()[:60]
    if "打个电话" in body or "打电话" in body:
        # 模型自己把整句话写全了，别再套一层，否则会变成「说「给1001打电话，说「…」」」
        line = "%s，我这边是%s。帮我记一下：%s%s。" % (
            _peer_names().get(ext, ""), VOICE_NAME, due, body)
    else:
        line = "%s，我这边是%s。帮我记一下：%s给%s打个电话，说「%s」。" % (
            _peer_names().get(ext, ""), VOICE_NAME, due,
            identity.digits_of(who) or who, body)
    try:
        r = BOT.call_out(ext, line, "normal")
        log("托付 %s：%s -> %s" % (ext, line[:60], r))
        return not r.get("queued")
    except Exception as e:
        log("托付失败：", e)
        return False


def _fresh_skills():
    """每次现读脑子和备课两个模块。

    提示词是这套系统改得最勤的地方（一天好几版），每改一次就重启容器，
    等于把通话全断一遍。这两个模块没有常驻状态，重载很便宜。
    sip_bot 本身改了还是要重启——那是真改结构。
    """
    import importlib
    for mod in (dbrief, agentloop):
        try:
            importlib.reload(mod)
        except Exception as e:
            log("重载 %s 失败：", getattr(mod, "__name__", mod), e)


TOOL_MODE = os.environ.get("VOICE_TOOL_MODE", "0") == "1"


def _t_tasks_list(args, ctx):
    """账上还没办的事。"""
    rows = [t for t in (tasks_all() or []) if t.get("status") == "pending"]
    rows = rows[:8]
    if not rows:
        return "账上没有还没办的事"
    out = []
    for t in rows:
        out.append("%s｜%s｜给%s｜%s" % (
            t.get("id"), str(t.get("due_at") or "不定时")[:16],
            str(t.get("to") or (t.get("extra") or {}).get("to") or ""),
            str(t.get("text") or "")[:40]))
    return "待办 %d 条：\n%s" % (len(rows), "\n".join(out))


def _person_of(num):
    """一个号码背后是谁。1001/1002/1003 都是王辉，人在哪台机器上都算他本人。"""
    try:
        pid, why = identity.resolve(identity.digits_of(str(num or "")))
        return pid if why == "ok" else None
    except Exception:
        return None


def _same_owner(a, b):
    """账上写的收件号 a，现在说话的人 b，是不是同一个人。

    一个人有好几台终端：1001 随身、1002 家里手机、1003 家里座机，都是王辉。
    numbers.json 里 1002 单开了一个 p_1002 的档，但 p_1001 的号段里有 1002，
    所以两边号段有一个能对上就算同一个人，别把本人挡在门外。
    """
    a = identity.digits_of(str(a or ""))
    b = identity.digits_of(str(b or ""))
    if not a or not b or a == b:
        return True
    pa, pb = _person_of(a), _person_of(b)
    if pa and pb:
        if pa == pb:
            return True
        na = set(identity.get_person(pa).get("numbers") or [])
        nb = set(identity.get_person(pb).get("numbers") or [])
        if a in nb or b in na:
            return True
        return False
    if a in _robot_exts() or b in _robot_exts():
        return False
    return True          # 身份没建档就先不拦，不能因为档案缺就把他本人挡住


def _key_proof(eng, digit="0", age=40):
    """他本人刚按过这个键吗。按键是他自己按出来的，模型编不出来。"""
    lk = getattr(eng, "last_key", None) or {}
    if not lk:
        return False
    try:
        if time.time() - float(lk.get("at") or 0) > age:
            return False
    except Exception:
        return False
    return str(lk.get("digit") or "") == str(digit)


def _t_task_cancel(args, ctx):
    """把账上的一条待办取消掉。撤账是"删"，两道都不猜：

      * 谁在撤：只认账的主人。人按人认——1001/1002/1003 都是王辉，
        从手机还是座机说都算他；换了别人（同事机器人、别的号码）不动他的账。
      * 算不算真要撤：电话里必须他本人刚按过 0（他自己按的，模型编不出来）；
        短信是文字、来路是注册过的分机，他说撤就撤，由模型判断。
        （2026-12-12 的教训：电话里他一句"好的，谢谢"，模型就把十分钟后要响的
         煮饭提醒撤了。语义靠引导，"撤"这个动作靠他亲手按。）
    """
    num = identity.digits_of(str(ctx.get("num") or ""))
    try:
        if num in _robot_exts():
            log("同事对话里的取消只留痕，不动账：%s" % str(args.get("id") or "")[:12])
            return "这是跟同事机器人在通话，账我不动"
    except Exception:
        pass
    channel = str(ctx.get("channel") or "call")
    eng = ctx.get("engine")
    tid = str(args.get("id") or "").strip().upper()
    pend = [t for t in (tasks_all() or []) if t.get("status") == "pending"]
    if not pend:
        return "账上没有还没办的事，不用取消"

    def _line(t):
        return "%s｜%s｜%s" % (t.get("id"), str(t.get("due_at") or "不定时")[:16],
                              str(t.get("text") or "")[:30])

    if tid in ("ALL", "全部"):
        targets = list(pend)
    elif not tid:
        return "要取消哪一条？账上有：\n" + "\n".join(_line(t) for t in pend)
    else:
        targets = [t for t in pend if str(t.get("id")) == tid]
        if not targets:
            return "%s 不在账上。能取消的是：%s" % (
                tid, "、".join(str(t.get("id")) for t in pend))

    # 一、这是谁的账
    for t in targets:
        if not _same_owner(t.get("to") or (t.get("extra") or {}).get("to") or "", num):
            log("取消被挡：%s 的账不是 %s 的" % (str(t.get("id")), num))
            return "这条是别人的账，我不撤——让他本人来说。"

    # 二、电话里得他亲手按 0
    if channel == "call":
        if not _key_proof(eng):
            short = str((targets[0].get("text") or ""))[:20] if len(targets) == 1 \
                else "账上这 %d 条" % len(targets)
            left = "，".join(str(t.get("id")) for t in targets)
            log("取消等按键确认：%s" % left)
            return ("还没他按键确认，账我不动。要撤就先问他：用 ask_keys，"
                    "say 说清是哪条——“%s，要撤吗？按 0 我就撤”；tool 填 task_cancel；"
                    "args 填 {\"id\": \"%s\"}；do_digit 填 0、no_digit 填 1。"
                    "他按了 0 才算撤，没按就照旧挂着、到点照提醒。"
                    % (short, "ALL" if tid in ("ALL", "全部") else left))
        try:
            eng.last_key = None          # 一个 0 只撤这一次，不许拿去撤下一条
        except Exception:
            pass
    elif tid in ("ALL", "全部"):
        # 短信没有按键，全清这种大动作要他嘴上真说了"都/全"
        said = "".join(list(getattr(eng, "turns", []) or [])[-8:]) + str(ctx.get("_said") or "")
        if not any(w in said for w in ("全部", "都", "所有", "全")):
            return "他刚才只说要取消某一条，没说全取消。账上还有 %d 条，要全清就让他说明白。" % len(pend)

    if tid in ("ALL", "全部"):
        for t in pend:
            done_task(t.get("id"), "他让全部取消，不办了")
        try:
            ctx["_cancelled"] = True
        except Exception:
            pass
        log("取消待办：全部 %d 条" % len(pend))
        return "全取消了，一共 %d 条" % len(pend)
    t = targets[0]
    done_task(tid, "他让取消，不办了")
    try:
        ctx["_cancelled"] = True
    except Exception:
        pass
    log("取消待办：%s %s" % (tid, str(t.get("text") or "")[:30]))
    return "取消了：%s（原定 %s）" % (str(t.get("text") or "")[:30],
                                     str(t.get("due_at") or "不定时")[:16])


def _t_task_add(args, ctx):
    """记一件到点要办的事。"""
    body = str(args.get("text") or "").strip()
    if not body:
        return "没说要办什么，没记"
    due = str(args.get("due") or "").strip()
    # 对面是同事机器人：这通是验线/对数据，不是托事。记了就要到点回拨，
    # 两台机器人会人均一条待办互相打电话（真机踩到过），只留痕不记账。
    try:
        if identity.digits_of(str(ctx.get("num") or "")) in _robot_exts():
            log("同事对话里的待办只留痕：%s" % body[:40])
            return "这是跟同事机器人在对话，不用记待办"
    except Exception:
        pass
    if not due:
        # 没有时间的"待办"不是待办，是会立刻回拨的雷。
        # 2026-12-09 真机：小明把"小丽问现在几点"记成待办（to 默认成了来电号），
        # 记账即回拨，两台机器人互相打电话停不下来。
        _remember(ctx.get("num") or "", body, ctx.get("channel") or "call")
        return "这句话没时间点，我当话记下了，不当待办"
    to = identity.digits_of(str(args.get("to") or "")) or ctx.get("num")
    # 要不要他按键回报结果（吃药这种）：菜单由他给，播报和按键都从这份菜单生成，
    # 模型不再自己在话里写"按一"，那样说了没人接（2026-12-13 真机）。
    menu = args.get("menu") if isinstance(args.get("menu"), dict) else {}
    menu = {str(k).strip(): str(v).strip() for k, v in menu.items()
            if str(k).strip() and str(v).strip() and str(k).strip() != "9"}
    # 同一件事模型换个说法就记成两条——让模型自己看账上有没有同一件（判断归模型）
    try:
        pend = [x for x in tasks_all() if x.get("status") == "pending"]
        v = _same_task_verdict(body, due, pend)
        if v and v.get("same") and str(v.get("keep") or "") in [x.get("id") for x in pend]:
            keep = str(v.get("keep"))
            hit = edit_task(keep,
                            text=str(v.get("text") or "").strip() or None,
                            due_at=str(v.get("due") or "").strip() or None)
            if hit:
                log("模型判成同一件：%s，合并进去不再新增" % keep)
                return "这跟账上 %s 是同一件，我没重复记（时间按 %s）。回话时把事由和时间都跟他说清" % (
                    keep, str(hit.get("due_at") or "不定时")[:16])
    except Exception as e:
        log("判重失败，照常记：", e)
    t = _agent_add_task(ctx.get("num") or "", body, due, to, menu=menu or None)
    if not t:
        return "没记上"
    if menu:
        keys = "、".join("%s=%s" % (k, v) for k, v in sorted(menu.items()))
        return "记下了：%s（%s）；到点会让他按键：%s、9=重听。回话时把事由和时间都跟他说清" % (
            str(t.get("text") or body)[:40], str(t.get("due_at") or "不定时")[:16], keys)
    return "记下了：%s（%s）。回话时把事由和时间都跟他说清" % (
        str(t.get("text") or body)[:40], str(t.get("due_at") or "不定时")[:16])


def _t_send_message(args, ctx):
    """给一个分机发文字。座机没有消息功能。"""
    to = identity.digits_of(str(args.get("to") or ""))
    text = str(args.get("text") or "").strip()
    if not to or not text:
        return "缺号码或内容，没发"
    row = (identity.load_numbers() or {}).get(to) or {}
    if not row:
        return "%s 不是认得的分机，没发" % to
    if str(row.get("type")) == "landline":
        return "%s 是座机，看不了消息" % to
    mid = d_outbox.new_id()
    sent, code, note = _sms_out(to, text[:200], why="tool", mid=mid)
    if not sent:
        if code == "dup":
            return "这句一分钟里刚发过一条，没再发（同一句话说两遍，对方会当成两条短信）"
        return "没发：%s" % (note or code)
    d_hooks.emit("message.sent", {"robot": VOICE_NAME, "to": to, "type": "text",
                                  "text": text[:120], "message_id": mid})
    if not str(code or "").startswith("2"):
        return "发给 %s 了，但没收到服务器回执（可能到了，也可能没到，别当已读）" % to
    return "发给 %s 了" % to


def _t_run_skill(args, ctx):
    """查现成技能（天气、汇率、快递这类）。"""
    name = str(args.get("name") or "").strip()
    arg = str(args.get("arg") or args.get("question") or "").strip()
    if not name:
        return "没说查哪个技能"
    # 拿技能自己的触发词对一对：对不上就别换一个硬答——听岔一个词，答案就整个跑偏了
    try:
        import darling.skills as _dsk
        _me = None
        for _s in _dsk.load():
            if _s.name == name:
                _me = _s
                break
        if _me is not None and arg and not _me.hit(arg):
            _other = _dsk.match(arg)
            if _other is None:
                return ("「%s」跟「%s」这个技能对不上。他到底要查哪一样？"
                        "听不准就问一句，别换个技能硬答。" % (arg, name))
            if _other.name != name:
                return "「%s」该查 %s，不是 %s。按对的那个来。" % (arg, _other.name, name)
    except Exception as e:
        log("核对技能名出错：", e)
    try:
        return _tool_result("技能", ("%s %s" % (name, arg)).strip(), arg, None,
                            ctx.get("num") or "")
    except Exception as e:
        return "这回没查成：%s" % str(e)[:80]


def _t_remember(args, ctx):
    """记住一条事实或规矩。"""
    text = str(args.get("text") or "").strip()
    if not text:
        return "没内容，没记"
    try:
        # 每句自动提炼已关；这里是他明确让"记住"的，当场交给模型判一次再落库
        pid = ctx.get("pid") or ""
        if not pid:
            pid, _why = identity.resolve(ctx.get("num") or "")
        # 2026-12-24：被质问/反话时模型会把旧账当新要求再 remember 一遍
        # （"那为什么提醒洗袜子"→ 又记两条"以后通知我洗袜子"）。同义的不重复记，也不刷旧条时间。
        try:
            dup = memory.similar(MEM_DB, pid, text) if pid else None
        except Exception:
            dup = None
        if dup:
            log("记住查重：已有「%s」，不再重复记「%s」" % (dup.get("value"), text))
            return "已经有这条了，没重复记：%s" % dup.get("value")
        _remember(ctx.get("num") or "", text, ctx.get("channel") or "call")
        _learn_by_model(pid or "", text, "explicit:%s" % (ctx.get("num") or ""), timeout=12)
        return "记住了"
    except Exception as e:
        return "没记上：%s" % str(e)[:80]


def _t_ask_keys(args, ctx):
    """请他按键：念一遍要办的事，1 确认、2 改、0 不记。办不办由模型自己定。"""
    eng = ctx.get("engine")
    if eng is None:
        return "这里没有对话引擎，按不了键"
    if getattr(eng, "confirmed", False):
        # 2026-12-24：来电复述确认门已经按过 1 了，别再让他按第二遍
        return "他已经按 1 确认过了，不要再 ask_keys；直接照办。"
    say = str(args.get("say") or "").strip()
    tool = str(args.get("tool") or "").strip()
    if not say or not tool:
        return "say 和 tool 都得给：say 是要念的那句，tool 是按 1 之后去办的工具"
    _args = args.get("args") if isinstance(args.get("args"), dict) else {}
    eng.ask_keys(say, tool, _args, ctx,
                 ok_say=str(args.get("ok_say") or ""),
                 mod_say=str(args.get("mod_say") or ""),
                 no_say=str(args.get("no_say") or ""),
                 do_digit=str(args.get("do_digit") or "1"),
                 no_digit=str(args.get("no_digit") or "0"))
    return "按键等待挂上了：你把这句原样说出来——%s" % say


def _t_press_key(args, ctx):
    """我自己按一下键发给对面（对面在念"按 1 确认"这种菜单时用）。

    只允许对机器人按：人打来要按键，那是他自己按，我不能替他按。
    """
    digit = str(args.get("digit") or "").strip()[:1]
    if digit not in "0123456789*#":
        return "键只能是 0-9、*、#，别的发不出去"
    num = identity.digits_of(str(ctx.get("num") or ""))
    try:
        if num not in _robot_exts():
            return "这是人在跟你说话，键该他自己按，我不替他按"
    except Exception:
        pass
    call = ctx.get("call")
    if call is None:
        return "这通电话发不了按键（不是从一通真实通话打进来的）"
    try:
        call.dtmf_send(digit)
    except Exception as e:
        return "按键没发出去：%s" % str(e)[:60]
    return "按了 %s。对面会按它的菜单办，你不用再重复按，也别再问一遍。" % digit


def _t_what_time(args, ctx):
    """现在几点。模型自己算时间容易错。"""
    return store.now_str()


def _register_tools():
    if d_toolbox.names():
        return
    d_toolbox.tool(
        "tasks_list", "看账上还没办的待办：都记了什么、什么时候、打给谁。",
        {"limit": {"type": "integer", "description": "最多几条，默认 8"}},
    )(_t_tasks_list)
    d_toolbox.tool(
        "task_add", "记一件到点要办的事（打电话、提醒、通知）。时间要给绝对时刻。"
        "要他回报结果的（吃药吃了没、门窗关了没）就带 menu，到点这通会挂上按键菜单。"
        "话里不许自己写“按 X 确认”——按键由 menu 生成。",
        {"text": {"type": "string", "description": "要办的事，一句话", "required": True},
         "due": {"type": "string", "description": "绝对时刻，如 2026-12-10 09:00；不定时空着"},
         "to": {"type": "string", "description": "到点打给谁的分机号，如 1001"},
         "menu": {"type": "object",
                  "description": "要他按键回报才给：{\"1\":\"吃了\",\"2\":\"没吃\"}。"
                                 "9 固定是重听，不用写。"}},
    )(_t_task_add)
    d_toolbox.tool(
        "task_cancel", "把账上的一条待办取消掉（他改主意了、说别提醒了）。先 tasks_list 看清是哪条再给 id；"
        "编号那条的事由必须跟他说的事对得上，对不上就别调，照实说账上没有这件。要全取消给 ALL。"
        "电话里这一下不会真撤：得他本人按 0。它会把该问的话退给你（用 ask_keys，do_digit=0），照做。",
        {"id": {"type": "string", "description": "待办编号，如 T055；全部取消填 ALL",
                "required": True},
         "quote": {"type": "string",
                   "description": "他说的那句要撤的原话，逐字抄，留个痕（如“别提醒了”“这个不用了”）。",
                   "required": False}},
        write=True, danger="删掉他就收不到提醒了",
    )(_t_task_cancel)
    d_toolbox.tool(
        "send_message", "给对方发一条文字消息（短信通道）。电话里也能用。",
        {"to": {"type": "string", "description": "分机号，如 1001", "required": True},
         "text": {"type": "string", "description": "内容，200 字以内", "required": True}},
        write=True,
    )(_t_send_message)
    d_toolbox.tool(
        "run_skill", "查现成的数据技能：天气、空气、汇率、股市、日出日落这类。",
        {"name": {"type": "string", "description": "技能名", "required": True},
         "arg": {"type": "string", "description": "查询关键词，如城市名"}},
    )(_t_run_skill)
    d_toolbox.tool(
        "ask_keys", "拿不准就先请他按键：把要办的事念一遍，让他按 1 确认、按 2 改、按 0 不记。"
        "按确认键系统会真去办，你不用再重复办；按 2 就听他说哪儿改。"
        "要撤账就用它：tool 填 task_cancel，args 填 {\"id\":\"T0xx\"}，do_digit 填 0（按 0 才撤）、"
        "no_digit 填 1，say 里把哪条、什么时候说清。",
        {"say": {"type": "string", "description": "念给他听的话，几个键都说清", "required": True},
         "tool": {"type": "string", "description": "按确认键之后真去办的工具名，一般 task_add",
                  "required": True},
         "args": {"type": "object", "description": "给那个工具的参数，比如 text/due/to"},
         "ok_say": {"type": "string", "description": "办成后说的一句，如 记好了"},
         "no_say": {"type": "string", "description": "按放弃键时说的，如 好，这条不记了"},
         "do_digit": {"type": "string", "description": "哪个键算确认，默认 1；撤账用 0"},
         "no_digit": {"type": "string", "description": "哪个键算放弃，默认 0；撤账用 1"}},
        write=True,
    )(_t_ask_keys)
    d_toolbox.tool(
        "remember", "记住一条关于对方的事实或规矩，以后要用。",
        {"text": {"type": "string", "description": "要记的内容", "required": True}},
        write=True,
    )(_t_remember)
    d_toolbox.tool(
        "press_key", "对面也是机器人、它在电话里念了“按 1 确认”这类菜单：我自己按一下键回它。"
        "digit 填它说的那个键，一位。人打来的电话不许用这个——键该他自己按。",
        {"digit": {"type": "string", "description": "要按的键，一位，如 1", "required": True}},
        write=True,
    )(_t_press_key)
    d_toolbox.tool(
        "what_time", "现在几点。凡涉及时间先问它，别自己算。", {}, timeout=2,
    )(_t_what_time)


def kg_agent(num, brief_dict=None, channel="call", ctx_extra=None):
    """造一个脑子。电话、短信共用一套，别再各写一套规则。"""
    if behave.get("reload_agent"):
        _fresh_skills()
    b = brief_dict if brief_dict is not None else build_brief(num, incoming=True)
    if TOOL_MODE:
        try:
            _register_tools()
        except Exception as e:
            log("注册工具失败：", e)
    return agentloop.PhoneAgent(
        voice=VOICE_NAME,
        brief_text=dbrief.render(b),
        ask=lambda msgs, sys_prompt: llm_chat(msgs, sys_prompt),
        ask_tools=(lambda msgs, sys_prompt: llm_tools(msgs, sys_prompt)) if TOOL_MODE else None,
        tool_ctx=dict({"num": str(num or ""), "channel": channel, "voice": VOICE_NAME},
                      **(ctx_extra or {})),
        run_skill=lambda name, arg, q: _tool_result(
            "技能", ("%s %s" % (name, arg)).strip(), q, None, num),
        save_task=lambda body, due=None, to=None: _agent_add_task(num, body, due, to),
        save_callback=lambda body, due=None: add_task(
            body, source="call", requester=num,
            extra={"to": num, "kind": "callback",
                   "say": "喂，我是%s，刚才您让我回个电话，现在方便说吗？" % VOICE_NAME}),
        save_fact=lambda text: _remember(num, text, channel),
        delegate=lambda ext, what, due: delegate_to(ext, num, what, due),
        skill_names="、".join(n for n, _t in _skill_index()),
        log=log,
        channel=channel,
        opening=str((b or {}).get("opening") or ""),
    )


def describe_image(path):
    """看一眼这张图。只如实描述，不推断。"""
    return vision.describe(
        path,
        question=("这是别人发来的一张图。用两三句大白话说清：这是什么、"
                  "上面有些什么字、关键的是什么。不要分点罗列、不要编号、"
                  "不要写标题格式，就像随口告诉一个人你看见了什么。"
                  "看不清的地方就说看不清，不要猜；"
                  "只用你真在图上看见的东西说话，别拿你记得的常识补数字。"),
        max_tokens=300)


def image_message(path):
    """一张图 + 一句请他看的话。图直接给模型看，它自己会看。"""
    url = vision.data_url(path)
    if not url:
        return ""
    return [
        {"type": "text", "text": "（他发来一张图片。你看看这是什么，直接跟他说："
                                 "是什么、上面有什么字、关键的是什么。别反问，别说收到。）"},
        {"type": "image_url", "image_url": {"url": url}},
    ]


def image_body(desc):
    """把"我看到的东西"交给脑子时的原话。"""
    return "（他发来一张图片。我能看到的：%s）" % (desc or "")


def sms_agent_answer(num, body):
    """短信也交给那个脑子：它自己决定回话、记事、约回电、托付别人。"""
    if not AGENT_LOOP:
        return None
    try:
        ag = kg_agent(num, channel="sms")
        for r in (memory.recent(MEM_DB, peer=num, limit=int(behave.get("memory_recent"))) or []):
            # 电话里的对话不能当短信的上下文：上一通结尾的"那我先挂了"会把脑子带沟里，
            # 真机回过一句"好的，明白。那我现在挂断。"——它以为还在打电话。
            if str(r.get("channel") or "") == "call":
                continue
            role = "user" if str(r.get("direction")) == "in" else "assistant"
            txt = str(r.get("body") or "").strip()
            if txt:
                ag.history.append({"role": role, "content": txt})
        ag.history = ag.history[-8:]
        return ag.handle(body)
    except Exception as e:
        log("短信脑子出错，走老路：", e)
        return None


def sms_answer_text(num, body, voice=False):
    """一条文字短信 -> 一句人话回复。上下文从库里取，机器人重启也不丢。
    返回 None 表示这条不回（被限流），别再拿一句话去顶。"""
    # 判断只归模型：短信也走同一个脑子。它答不出来就如实说，不回退到关键词分支。
    if AGENT_LOOP:
        return sms_agent_answer(num, body) or "我这会儿没看明白，你再说一遍？"
    hit = sms_try_reminder(num, body)
    if hit:
        return hit
    fest0 = _festival_line(body)
    if fest0:
        return fest0
    if _FRAG.match((body or "").strip()):
        # 「那中秋呢」这种，没上文也能靠节日表答
        fest = _festival_line((body or "") + "是哪天")
        if fest:
            return fest
        prev = ""
        try:
            for r in reversed(memory.recent(MEM_DB, peer=num, limit=6) or []):
                if r.get("direction") == "in" and (r.get("body") or "").strip() \
                        and not _FRAG.match((r.get("body") or "").strip()):
                    prev = (r.get("body") or "").strip()
                    break
        except Exception:
            prev = ""
        if prev:
            body = _merge_frag(prev, body)
            log("半句补全：%s" % body[:40])
            # 补全出来的是一句完整问话，直接交给本事查，别再让它去联搜索引一通
            fest = _festival_line(body)
            if fest:
                return fest
            try:
                hit_sk = skills.match(body)
                if hit_sk:
                    got = _tool_result("技能", hit_sk.name, body, None, num)
                    if got:
                        log("半句按本事答：%s" % hit_sk.name)
                        return got
            except Exception as e:
                log("半句查本事失败", e)
    hit = _time_answer(body)
    if hit:
        log("时间直答：%s -> %s" % (body[:20], hit))
        return hit
    if _RECALL_RE.search(body or ""):
        return _recall_line(num)
    hit = _capability_reply(body)
    if hit:
        return hit
    # 短信里说"半小时后回电话给我"——这是派活，不是聊天。
    # 用户实测：打电话时没说清时间，改发短信补一句，结果这边只回了句闲话。
    cb = _sms_callback(num, body)
    if cb:
        return cb
    if not _sms_rate_ok(num):
        log("短信限流，跳过：", num)
        return None
    if _is_lookup(body):
        got = _lookup_answer(body)
        if got:
            log("短信联网查：%s -> %s" % (body[:20], got[:40]))
            return got
        log("短信联网查不到：%s" % body[:40])
        return _no_data_line(body)
    pid, _why = identity.resolve(num)
    who = identity.greeting_name(pid) if pid else ""
    msgs = []
    hist = memory.recent(MEM_DB, peer=num, limit=SMS_KEEP)
    if not hist:
        # 记忆库还空着（刚上线），退回投递台账，别一上来就失忆
        hist = smsstore.recent(SMS_DB, EXT, num, SMS_KEEP)
    for r in hist:
        txt = (r.get("body") or "").strip()
        if not txt:
            continue
        if r.get("direction") == "in" and who:
            txt = "（发信人：%s）%s" % (who, txt)
        msgs.append({"role": "user" if r.get("direction") == "in" else "assistant",
                     "content": txt[:1500]})
    # 历史里未必包含"刚进来的这一句"（记忆库可能还没落盘），补在最末尾。
    # 少了这一步，模型会接着上一条旧消息聊：1005 把「大盘」答成了昨天的天气。
    core = (body or "").strip()[:1500]
    if not msgs:
        msgs = [{"role": "user", "content": core}]
    elif core and core not in (msgs[-1].get("content") or ""):
        msgs.append({"role": "user", "content": core})
    extra = memory.prompt_block(MEM_DB, pid) if pid else ""
    if voice:
        # 语音转写会有同音错字（"再见"能被听成"开拘"），先把这层不确定告诉模型，
        # 让它按最合理的意思理解，而不是抓住一个错字反问。
        extra += ("\n这条是对方用语音说的，文字是转写来的，可能有个别同音错字，"
                  "按最合理的意思理解；回复照你说的风格，别复述整句。")
    out = _agent_reply(lambda m: sms_llm(m, sys_extra=extra), msgs, who=who or num)
    return out or "收到，我看到了。"


_WEEK = "一二三四五六日"


def _now_line():
    """给模型看的"现在"，一句话。每次调用现算，不是启动时算一次。"""
    n = store.local_now()
    return "今天是%d年%d月%d日 星期%s，现在%d点%02d分（北京时间）。" % (
        n.year, n.month, n.day, _WEEK[n.weekday()], n.hour, n.minute)


def _time_answer(text):
    """问时间/日期：直接按系统时钟答。

    小模型没有"现在几号"的时钟，问它就是让它编——1005 编了"星期四"（今天星期五），
    1004 干脆说"我不清楚"。这类问题没有推理空间，读表就是唯一正确答案。
    命中才返回，不命中返回空串，不影响别的意图。
    """
    t = text or ""
    ask_time = bool(re.search(r"几点|多少点|什么时间|现在时间|当前时间|现在是什么时", t))
    ask_date = bool(re.search(r"几号|几日|几月|日期|星期|周几|礼拜几|哪天", t))
    if not (ask_time or ask_date):
        return ""
    # “日出几点”“几点天黑”问的是别的事的时间，不是现在几点
    if re.search(r"日出|日落|天亮|天黑|月出|月落|涨潮|退潮|开门|关门|出发|到站", t):
        return ""
    # 句子里带着具体日期（2027年1月1日 / 12月25号）就交给日期工具，
    # 别拿“今天是几号”去顶——1004 曾把「2027年1月1日是星期几」答成今天星期五
    if re.search(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}|\d{1,2}\s*月\s*\d{1,2}\s*[日号]", t) \
            and not re.search(r"今天|现在|明天|昨天", t):
        return ""
    # 要往后/往前推的，交给日期工具算，别拿"今天是几号"顶
    if re.search(r"下周|下个?星期|上周|上个?星期|再过|还有\s*\d+\s*天|\d+\s*天(?:之?后)|"
                 r"\d+\s*个?月(?:之?后)|天后|周后", t) and not re.search(r"今天几号|今天几", t):
        return ""
    if not re.search(r"几|什么|星期|日期|时间", t):
        return ""
    now = store.local_now()
    off = 1 if "明天" in t else (-1 if "昨天" in t else 0)
    d = now + datetime.timedelta(days=off)
    wk = "星期" + _WEEK[d.weekday()]
    date_s = "%d年%d月%d日，%s" % (d.year, d.month, d.day, wk)
    lead = "明天是" if off == 1 else ("昨天是" if off == -1 else "今天是")
    if ask_time and ask_date:
        return "%s%s，现在是%d点%02d分。" % (lead, date_s, now.hour, now.minute)
    if ask_date:
        return "%s%s。" % (lead, date_s)
    return "现在是%d点%02d分。" % (now.hour, now.minute)


# ---- 会算：直接拿本机 python 跑，不让模型心算 ----
_CN_OP = (("乘以", "*"), ("除以", "/"), ("加上", "+"), ("减去", "-"),
          ("的百分之", "/100*"), ("百分之", "/100*"),
          ("加", "+"), ("减", "-"), ("乘", "*"), ("除", "/"),
          ("×", "*"), ("÷", "/"), ("＝", "="))


def _expr_of(text):
    """从一串文字里抠出"干净算式"：遇到中文、标点就停。
    返回 (算式, 是否可疑)。可疑=数字挨着数字、没有运算符连接的。
    """
    s = _CN_OP_APPLY(text or "")
    m = re.match(r"\s*([0-9\.\+\-\*/\(\)%\s]+)", s)
    expr = (m.group(1) if m else "").strip()
    expr = re.sub(r"\s+", " ", expr).strip("*/+.- ")
    # 括号配平
    while expr and expr.count("(") != expr.count(")"):
        if expr.count("(") > expr.count(")"):
            expr = expr[1:] if expr.startswith("(") else expr.replace("(", "", 1)
        else:
            expr = expr[:-1] if expr.endswith(")") else expr.replace(")", "", 1)
        expr = expr.strip("*/+.- ")
    if not expr or not re.search(r"[0-9]", expr) or not re.search(r"[\+\-\*/]", expr):
        return "", True
    if "**" in expr or "//" in expr:
        return "", True
    # "1200 15/100" 这种：数字和一个中间没有运算符的片段相邻 → 不可信
    suspicious = bool(re.search(r"\d\s+\d", expr))
    return expr, suspicious


def _CN_OP_APPLY(t):
    for a, b in _CN_OP:
        t = t.replace(a, b)
    return t


def _eval_expr(expr):
    """真跑一次 python，返回数值字符串；算不了返回空串。"""
    expr = (expr or "").strip()
    if not expr or len(expr) > 100:
        return ""
    r = _coder.run("print(%s)" % expr, who="算数")
    if not r.get("ok"):
        log("算数没算出来：%s -> %s" % (expr, r.get("blocked") or r.get("err", "")[:60]))
        return ""
    val = ((r.get("out") or "").strip().splitlines() or [""])[-1].strip()
    if not val:
        return ""
    try:
        f = float(val)
        if abs(f - round(f)) < 1e-9 and abs(f) < 1e15:
            val = str(int(round(f)))
        else:
            val = ("%.6f" % f).rstrip("0").rstrip(".")
    except Exception:
        pass
    log("算数：%s = %s" % (expr, val))
    return val


def _calc_value(text):
    """一句话里的算式 -> 数值（不需要精确时用，兜底话术那边才用得上）。"""
    expr, bad = _expr_of(text)
    if not expr or bad:
        return ""
    return _eval_expr(expr)


# ---------- 工具：模型自己决定要不要用 ----------
# 不靠关键词抢答：模型读懂了才写这一行；写完等结果，再组织成人话。
_TOOL_LINE = re.compile(
    r"^\s*(?:工具|tool|TOOL)\s*[:：]?\s*(算了|计算|算数|算一下|现在|几点|日期|几号|技能|查|技能列表"
    r"|学|学习|用|装上|草稿|撤|下架|别用|不对|说错|答错|错了|不准|不太准|有点偏)\s*(.*)$")
_DATE_RE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})")
_DELTA_RE = re.compile(r"([加减+\-])\s*(\d+)\s*(天|日|周|星期|个月|月)")

TOOL_PROMPT_HEAD = (
    "【工具】必须记住：凡是涉及算数（再简单也算）、日期前后推算、或下面这些现成的本事，"
    "你都要先写一行工具调用，而且这一行就是你的整个回答——不许写答案、不许写解释、不许加单位、不许接着说话。\n"
    "工具：算了 17*23\n"
    "工具：现在\n"
    "工具：日期 加 10 天\n"
    "工具：日期 2026-12-04 减 3 天\n"
    "工具：技能列表\n"
    "工具：学 查快递（自己没有办法查、用户又想要的时候才学，一次学一样）\n"
    "工具：草稿\n"
    "工具：不太准 / 不对（用户说答得有点偏或答错了，记一次扣分，别急着撤）\n"
    "工具：撤 技能名（用户明确说以后别用这个了，才撤）\n"
)
TOOL_PROMPT_TAIL = (
    "算式只许用阿拉伯数字和 + - * / ( ) 这几个符号，不要空格、不要中文数字、不要单位"
    "（百分之十五写成 *15/100）。\n"
    "看到【工具结果】之后，再用一句人话把结果说出来，不要写工具行，也不要自己另算一遍。"
    "学了新本事要自己复验过才用。用户说不太准/不对，就写「工具：不太准」或「工具：不对」"
    "记一次扣分，不许自己说撤、也不许说记下了；只有用户明说以后别用，才写「工具：撤 名字」。"
    "寒暄、记事、闲聊这类不用算也不用查的，直接回答，不要调工具。"
)


def _match_hint(name):
    """技能匹配到哪些说法，写进工具表——不然 9B 会把「大盘」错派给「深证成指」。"""
    try:
        for s in skills.load():
            if s.name == name:
                m = (getattr(s, "raw", {}) or {}).get("match") or []
                if isinstance(m, str):
                    m = [m]
                words = [str(w) for w in m if w][:6]
                return "：" + "、".join(words) if words else ""
    except Exception:
        pass
    return ""


def _skill_index():
    """技能库 -> [(名字, 说明)]。每次现读，扔个 json 进来就生效，不用重启。"""
    out = []
    try:
        for s in skills.load():
            nm = str(getattr(s, "name", "") or "").strip()
            if not nm:
                continue
            out.append((nm, str(getattr(s, "title", "") or nm).strip()))
    except Exception as e:
        log("读技能库失败：", e)
    return out


def _last_user(messages):
    """取消息里最后一条用户说的话，用来裁剪工具表。"""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            c = m.get("content") or ""
            if not c.startswith("【工具结果】"):
                return c
    return ""


def tool_prompt(question=""):
    """系统提示里的工具表：技能库有什么就列什么，不写死。

    「不太准 / 不对 / 撤」这三样只在用户真的在评价时才摆出来。9B 看见这几行就爱乱写，
    把「北京空气质量怎么样」记成一次扣分（实测两次）。不摆，它就没有这个念头。
    """
    idx = _skill_index()
    head = TOOL_PROMPT_HEAD
    tail = TOOL_PROMPT_TAIL
    if not _FB_ASK.search(str(question or "")):
        head = "".join(l for l in head.splitlines(True)
                       if "不太准 / 不对" not in l and not l.startswith("工具：撤"))
        tail = "".join(x for x in tail.split("。")
                       if "不太准" not in x and "记下了" not in x) + "。"
    lines = [head]
    if idx:
        lines.append("现成的本事（要用就写「工具：技能 名字 关键词」，一次一个）：\n")
        for nm, title in idx[:10]:
            lines.append("工具：技能 %s …（%s%s）\n" % (nm, title, _match_hint(nm)))
    else:
        lines.append("现在没有装别的本事。\n")
    lines.append(tail)
    return "".join(lines)


_FESTIVALS = {
    "元旦": "01-01", "劳动节": "05-01", "国庆": "10-01", "国庆节": "10-01",
    "清明": "04-05", "儿童节": "06-01", "教师节": "09-10",
    # 农历的，按已公布的历法钉死，过期就删
    "春节": {"2026": "02-17", "2027": "02-06"},
    "除夕": {"2026": "02-16", "2027": "02-05"},
    "端午": {"2026": "06-19", "2027": "06-09"},
    "中秋": {"2026": "09-25", "2027": "09-15"},
    "中秋节": {"2026": "09-25", "2027": "09-15"},
    "端午节": {"2026": "06-19", "2027": "06-09"},
    "中秋节快乐": {"2026": "09-25", "2027": "09-15"},
}


def _festival_line(text):
    """问节日是哪天，直接给日期和星期，别让模型去翻网页（会翻成天气）。"""
    t = str(text or "")
    if not re.search(r"哪天|几号|几月|什么时候|是哪天|日期", t):
        return ""
    for name, v in _FESTIVALS.items():
        if name not in t:
            continue
        y = store.local_now().year
        m = re.search(r"(20\d\d)", t)
        if m:
            y = int(m.group(1))
        if isinstance(v, dict):
            mmdd = v.get(str(y))
            if not mmdd:
                return "%s是农历节日，%d年的日子我这儿没存，不敢乱报。" % (name, y)
        else:
            mmdd = v
        try:
            mm, dd = [int(x) for x in mmdd.split("-")]
            d = datetime.date(y, mm, dd)
        except Exception:
            return ""
        wk = "一二三四五六日"[d.weekday()]
        return "%s是%d年%d月%d日，星期%s。" % (name, y, mm, dd, wk)
    return ""


def _date_calc(arg, question=""):
    """「日期」工具：基于某天（默认今天）加减天数/周，回一句带星期。
    模型经常只写"减 7 天"却不写从哪天算，这时候拿用户原话里提到的日期当基准。"""
    fest = _festival_line("%s %s" % (arg or "", question or ""))
    if fest:
        return fest
    n = store.local_now()
    d = n.date()
    m = _DATE_RE.search(arg or "") or _DATE_RE.search(question or "")
    if m:
        try:
            d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:
            pass
    # 「再过20天」「下周三」「上周三」「下个月5号」这些没有"加/减"字样，单独认一遍
    src = "%s %s" % (arg or "", question or "")
    handled = False
    m = re.search(r"(?:再过|过|还有)\s*(\d{1,3})\s*(天|日|周|个?星期|个月)", src)
    if m:
        k = int(m.group(1))
        d = d + datetime.timedelta(days=k * (7 if "周" in m.group(2) or "星期" in m.group(2) else 1))
        handled = True
    else:
        m = re.search(r"(\d{1,3})\s*(天|日|周|个?星期)\s*(?:之后|以后|后)", src)
        if m:
            k = int(m.group(1))
            d = d + datetime.timedelta(days=k * (7 if "周" in m.group(2) or "星期" in m.group(2) else 1))
            handled = True
    wk = re.search(r"(下|上|本|这)(?:个)?(?:周|星期)([一二三四五六日天])", src)
    if wk:
        handled = True
        idx = "一二三四五六日".index("日" if wk.group(2) == "天" else wk.group(2))
        monday = d - datetime.timedelta(days=d.weekday())
        shift = {"下": 7, "上": -7}.get(wk.group(1), 0)
        d = monday + datetime.timedelta(days=shift + idx)
    else:
        m = re.search(r"(下|上)?(?:个)?月(\d{1,2})\s*[日号]", src)
        if m:
            try:
                month = d.month + (1 if m.group(1) == "下" else (-1 if m.group(1) == "上" else 0))
                year = d.year + (month - 1) // 12
                month = (month - 1) % 12 + 1
                d = datetime.date(year, month, int(m.group(2)))
            except Exception:
                pass
    m = None if handled else (_DELTA_RE.search(arg or "") or _DELTA_RE.search(question or ""))
    if m:
        sign = -1 if m.group(1) in "减-" else 1
        k = int(m.group(2))
        unit = m.group(3)
        days = k * (7 if unit in ("周", "星期") else 1)
        if unit in ("个月", "月"):
            days = k * 30
        d = d + datetime.timedelta(days=sign * days)
    return "%d年%d月%d日 星期%s" % (d.year, d.month, d.day, _WEEK[d.weekday()])


_LAST_SKILL = {}      # who -> 刚用过/刚学成的技能名（用户反馈打到它身上）


def _learn_bg(need, who=""):
    """后台真去学：探测接口 → 让模型写配置 → 真跑一遍验 → 复验 3 次 → 通过就上岗。

    不上等人点头：能不能用由复验结果说话（自证），用户反馈只负责"下岗"。
    电话里等不起十几秒，所以当场只说「我去学」，学完发消息。
    """
    def work():
        t0 = time.time()
        r = {}
        try:
            r = learn.learn(need) or {}
        except Exception as e:
            r = {"ok": False, "why": str(e)}
        say = ""
        if r.get("ok"):
            name = str(r.get("name") or "")
            sample = str(r.get("say") or "")[:60]
            pr = {}
            try:
                pr = learn.promote(name, min_ok=3) or {}
            except Exception as e:
                pr = {"ok": False, "why": str(e)}
            if pr.get("ok"):
                _LAST_SKILL[str(who or "")] = name
                say = ("学会了，已经装上：以后您问这个，我就这么答——%s 不对您说一声，我撤下来。"
                       % sample)
            else:
                say = ("学会了，但复验没过（%s），先搁着没装。回头我再看。"
                       % str(pr.get("why") or "")[:30])
        else:
            say = "您让我学的那个没学会：%s。换个说法再让我试试？" % (str(r.get("why") or "")[:30])
        num = identity.digits_of(str(who or "")) or ""
        try:
            add_task(need, source="skill",
                     extra={"to": num, "say": say, "channel": "sms",
                            "learn_name": r.get("name") or ""})
        except Exception as e:
            log("学完落待办失败：", e)
        log("学完 %.1fs %s -> %s（草稿 %s）" % (time.time() - t0, need[:20], say[:36],
                                              r.get("draft") or "无"))
    threading.Thread(target=work, daemon=True).start()


def _disable(name, why=""):
    """把一项本事撤下来（用户说不对、或连续出错）。撤的是启用位，不是删文件。"""
    name = (name or "").strip()
    if not name:
        return "没说撤哪个"
    p = os.path.join(store.ensure("skills") or "", "%s.json" % name)
    if not os.path.exists(p):
        return "没有 %s 这项本事" % name
    try:
        cfg = json.load(open(p, encoding="utf-8"))
        cfg["enabled"] = False
        cfg["disabled_at"] = store.now_str()
        cfg["disabled_why"] = str(why or "")[:80]
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("撤技能失败：", e)
        return "撤不下来：%s" % e
    log("撤下技能 %s（%s）" % (name, why))
    return "撤下来了，以后不再拿它答"


def _feedback(name, kind):
    """用户反馈不是开关：不同说法扣不同的分，让分数说话，不直接判死。"""
    name = (name or "").strip()
    if not name:
        return "没说哪一项"
    cut = {"很准": 0.0, "还行": 0.0, "不太准": 0.6, "不准": 0.6, "有点偏": 0.6,
           "不对": 0.35, "答错": 0.35, "错": 0.35}.get(kind)
    if cut is None:
        return "不知道这条反馈算轻还是重"
    try:
        store.append_jsonl("skills/_stats.jsonl", {
            "at": store.now_str(), "skill": name, "mode": "feedback",
            "ms": None, "score": cut, "by": "user", "words": kind,
        })
    except Exception as e:
        log("记反馈失败：", e)
    log("用户反馈 %s：%s -> %.2f" % (name, kind, cut))
    # 分数要等下次真跑才重算；这里只回话
    return "记下了（%s，%s），下次查的时候按这个标准重新评" % (kind, name)


_LAST_ASK = {}       # who -> 上一句完整的问题
# 半句话：短、以「呢」收尾、或者只有一个时间词（「那明天呢」「中秋呢」「晚上呢」）
_FRAG = re.compile(r"^(那|那么|还有)?[^，。！？?]{0,8}呢[？?。！!]*$|"
                   r"^(那)?(明天|后天|今天|今晚|明早|下周|上午|下午|晚上)[？?。！!]*$")


def _carry(question, who):
    """「那明天呢」「今天呢」这种半句，接回上一句问的事，别当成新话题。
    小模型看不出省略了什么，只能我们替它补上。"""
    q = (question or "").strip()
    if not q or len(q) > 10:
        return question
    if not re.search(r"呢|怎么样|如何", q):
        return question
    last = _LAST_ASK.get(str(who or ""), "")
    if not last:
        return question
    return "%s（接着问：%s）" % (last, q)


_LAST_SKILL = {}      # who -> 上一项真跑起来的本事，用来接「那明天呢」


def _run_skill(arg, question="", who=""):
    """「技能」工具：模型说「技能 天气 上海」，就去技能库里真查一次。"""
    arg = (arg or "").strip()
    idx = _skill_index()
    if not idx:
        return "现在没装别的本事，能现学"
    word = arg.split()[0] if arg.split() else ""
    target = None
    for nm, title in idx:
        if word and (word == nm or word == title or word in title or title.startswith(word)):
            target = nm
            break
    if target is None:
        # 模型可能只说了要查的事，没说技能名，按关键词让技能库自己认
        hit = None
        try:
            hit = skills.match(question or arg)
        except Exception:
            hit = None
        if hit is None:
            return "没有这项本事：%s（现成的有 %s）" % (word or arg, "、".join(n for n, _ in idx))
        target = hit.name
    sk = None
    for s in skills.load():
        if s.name == target:
            sk = s
            break
    if sk is None:
        return "没有这项本事：%s" % word
    # 这项本事的数据源钉死在某个地方（aqi 只有上海的经纬度），模型却带上「北京」，
    # 就会出现「北京空气质量」念上海的数。它不能换地方，就别把城市名喂给它。
    _LAST_SKILL[str(who or "")] = target
    call_arg = arg or question
    try:
        fixed_city = str((getattr(sk, "vars", {}) or {}).get("city") or
                         (getattr(sk, "vars", {}) or {}).get("city_cn") or "")
        if fixed_city and not re.search(r"\{\s*(city|城市)\s*\}", str(getattr(sk, "url", ""))):
            cities = globals().get("_CITYS") or getattr(skills, "_CITYS", {}) or {}
            asked = [c for c in cities if c in (question or call_arg)]
            if asked and fixed_city not in asked:
                log("技能 %s 只查 %s，问了 %s" % (target, fixed_city, asked[0]))
                return "这项本事只连了%s的数据，%s的我查不到，也不拿%s的数糊弄你。" % (
                    fixed_city, asked[0], fixed_city)
    except Exception:
        pass
    try:
        fixed = not re.search(r"\{\s*(city|城市|name)\s*\}", str(getattr(sk, "url", "")))
        if fixed:
            for c in ("北京", "上海", "广州", "深圳", "杭州", "成都", "南京", "武汉",
                      "西安", "重庆", "天津", "苏州", "青岛", "长沙", "郑州", "厦门"):
                if c not in str(getattr(sk, "vars", {}) or {}).values():
                    call_arg = call_arg.replace(c, " ")
            call_arg = " ".join(call_arg.split())
    except Exception:
        pass
    try:
        out = sk.run(call_arg, pid=None) or {}
    except Exception as e:
        log("技能执行失败 %s：%s" % (target, e))
        return "这项本事这会儿用不了"
    txt = (out.get("text") or "").strip()
    mode = out.get("mode")
    lvl = out.get("level") or ""
    score = out.get("score")
    log("技能 %s(%s) -> [%s] %s%s" % (target, arg[:30], mode, txt[:60],
                                     ("（%.2f %s）" % (score, lvl)) if isinstance(score, float) else ""))
    _LAST_SKILL[str(who or "")] = target
    if mode == "async":
        return txt or "这个得查一会儿，查完回电"
    # 问后天，今明两天的不顶用
    if re.search(r"后天", question or "") and "后天" not in txt:
        return "我只查到今明两天，后天的没有，不敢把明天的说成后天。"
    # 用户问明天，本事只给到今天的，就别拿今天的数冒充明天的
    if re.search(r"明天|明日|后天", question or "") and "今天" in txt \
            and not re.search(r"明天|明日|后天", txt):
        txt = "我只查到今天的：%s 明天的我这儿没有。" % txt
        log("问明天只有今天的数据，已说清")
    return txt or "没查到"


def _date_in(t):
    """句子里明写的日期，统一成 2027-01-01。没写年份就按今年。"""
    t = str(t or "")
    m = re.search(r"(\d{4})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})", t)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})", t)
    if m:
        return "%04d-%02d-%02d" % (store.local_now().year, int(m.group(1)), int(m.group(2)))
    return ""


def _tool_result(name, arg, question="", call_llm=None, who=""):
    """执行一次工具调用，返回给模型看的纯结果。"""
    name = (name or "").strip()
    arg = (arg or "").strip()
    # 模型有时会把工具行写两遍，取第一段
    for cut in ("工具：", "工具:", "工具", "TOOL"):
        if cut in arg:
            arg = arg.split(cut)[0].strip()
    if name in ("现在", "几点"):
        return _now_line()
    if name in ("日期", "几号"):
        # 用户问的是"2027年1月1日是星期几"，模型却自己折算成"加 37 天"（还折错了）。
        # 句子里明写了日期，就直接拿那个日期算，不让它中间转一道手。
        qd = _date_in(question)
        if qd and qd != _date_in(arg) and re.search(r"星期|周几|礼拜", question):
            return _date_calc(qd, question)
        return _date_calc(arg, question)
    if name in ("技能列表", "技能列表。"):
        idx = _skill_index()
        if not idx:
            return "现在没装别的本事"
        return "、".join("%s（%s）" % (t, n) if t != n else n for n, t in idx[:10])
    if name in ("技能", "查"):
        return _run_skill(arg, question, who)
    if name in ("学", "学习"):
        need = (arg or question or "").strip()
        if not need:
            return "没说要学什么"
        idx = _skill_index()
        for nm, title in idx:
            if nm in need or title in need:
                return "这个已经有现成的本事了：%s，不用再学" % title
        _learn_bg(need, who)
        return "只是去学了，还没学会；学完会发消息。别跟用户说已经会用"
    if name in ("用", "装上"):
        nm = (arg or "").split()[0] if (arg or "").split() else ""
        if not nm:
            return "没说装哪个"
        try:
            r = learn.promote(nm) or {}
        except Exception as e:
            log("转正失败：", e)
            r = {"ok": False, "why": str(e)}
        if r.get("ok"):
            return "装上了，以后问这个直接就能答"
        return "没装上：%s" % str(r.get("why") or "")[:40]
    # 用户这句话里根本没有评价的意思，模型却自己去记反馈——这不是它的判断，是不许记
    if name in ("不准", "不太准", "有点偏", "不对", "说错", "答错", "错了", "撤", "下架", "别用") \
            and not _FB_ASK.search(question or ""):
        log("用户没在评价，模型却写了反馈行 %s，忽略" % name)
        return "用户这句话不是在评价本事，不要记反馈，也不要提评分。直接用一句人话回答。"
    if name in ("不准", "不太准", "有点偏"):
        nm = (arg or "").split()[0] if (arg or "").split() else ""
        return _feedback(nm or _LAST_SKILL.get(str(who or ""), ""), "不太准")
    if name in ("不对", "说错", "答错", "错了"):
        nm = (arg or "").split()[0] if (arg or "").split() else ""
        return _feedback(nm or _LAST_SKILL.get(str(who or ""), ""), "不对")
    if name in ("撤", "下架", "别用"):
        nm = (arg or "").split()[0] if (arg or "").split() else ""
        nm = nm or _LAST_SKILL.get(str(who or ""), "")
        return _disable(nm, "用户明确不要了")
    if name == "草稿":
        try:
            ds = learn.drafts() or []
        except Exception:
            ds = []
        return ("有这些还没装的本事：%s" % "、".join(ds[:8])) if ds else "手里没有待装的草稿"
    expr, suspicious = _expr_of(arg)
    if (not expr or suspicious) and call_llm is not None:
        # 模型常把中文数字、答案、单位一起写进算式（"1200 15/100 …是180"），
        # 拿原问题让它重写一遍，只给算式，不要它自己算。
        fixed = call_llm([{"role": "user", "content": (
            "把下面这句话要算的东西写成一行算式，只输出算式本身，用阿拉伯数字和 + - * / ( )，"
            "不要空格、不要文字、不要答案。\n这句话：%s\n算式：" % (question[:120] or arg[:120]))}])
        expr2, bad2 = _expr_of(fixed or "")
        if expr2 and not bad2:
            expr, suspicious = expr2, False
            log("算式重写：%r -> %s" % ((fixed or "")[:40], expr))
    if not expr or suspicious:
        return "算不出来（模型没给出干净算式）"
    val = _eval_expr(expr)
    return val or "算不出来"


def _needs_tool(question):
    """这道题是不是必须走工具（模型偶尔会自己猜，猜错比慢更糟）。

    只在"没调工具就开口"的时候用来补一刀，不是靠它抢答。
    """
    q = question or ""
    if re.search(r"学一下|学学|帮我学|教你学|学会|学个本事|学.*本事|现学", q):
        return "学"
    if re.search(r"天后|日后|周后|星期后|个月后|前.*(天|周)|往后|往前|再过|星期几|周几|礼拜几", q):
        return "日期"
    if re.search(r"下周|下个?星期|上周|上个?星期|下个?月|上个?月|哪天|几号|初几", q):
        return "日期"
    if re.search(r"[0-9]\s*[\+\-\*/×÷%]", q):
        return "算了"
    if re.search(r"[0-9一二三四五六七八九十百千]{1,6}\s*(乘|除以|加|减|的百分之|百分之)", q):
        return "算了"
    if re.search(r"算一下|算算|计算", q):
        return "算了"
    try:
        if skills.match(q):
            return "技能"
    except Exception:
        pass
    return ""


def _force_hint(kind, question):
    """逼它用工具时给的一行示例，照着写就行。"""
    if kind == "日期":
        return "日期 加 20 天"
    if kind == "学":
        return "学 查快递"
    if kind == "技能":
        try:
            s = skills.match(question)
            if s:
                return "技能 %s %s" % (s.name, question[:20])
        except Exception:
            pass
        return "技能 技能名 关键词"
    return "算了 0"


_FB_ASK = re.compile(r"不对|不准|错了|说错|答错|有点偏|别用|不要了|撤")
_FB_HINT = ("用户是在评价刚才那项本事。要处理只能写一行（说错了/答错了用「不对」，"
            "只是有点偏才用「不太准」）：\n"
            "工具：不太准 %s\n或\n工具：不对 %s\n或（用户明说以后别用）\n工具：撤 %s\n"
            "不许口头说「撤了」「记下了」，也不许说「不再提供」。")


def _nums(t):
    return set(re.findall(r"\d+(?:\.\d+)?", str(t or "")))


def _num_drift(res, answer, extra=""):
    """答话里冒出结果里没有的数字 = 它自己编的，拦一道。
    extra 放用户原话和工具参数：这些数本来就该出现，不能算编。"""
    have = [float(x) for x in (_nums(res) | _nums(extra)) if x]
    for x in _nums(answer):
        try:
            v = float(x)
        except Exception:
            continue
        if not any(abs(v - h) <= max(0.6, abs(h) * 0.05) for h in have):
            return True
    return False


def _speakable(res):
    """模型不肯改口时的兜底：工具结果本身就是一句人话，直接说。"""
    r = str(res or "").strip()
    if not r:
        return "没查到。"
    if r.startswith("记下了"):
        return "记下了，下次我按这个标准重新评。"
    if re.fullmatch(r"[-\d\.,]{1,16}", r):
        return "算出来是%s。" % r
    return r


def _agent_reply(call_llm, messages, who=""):
    """让模型读懂了再决定用不用工具：最多三轮（调用→结果→再说）。"""
    msgs = list(messages)
    question = ""
    for m in reversed(msgs):
        if m.get("role") != "user":
            continue
        c = m.get("content") or ""
        # 循环里自己塞的提示和工具结果也算 user，别把它们当"用户这句话"（1005 就因为
        # 抓到了历史里一条旧消息，把「大盘」派给了天气）
        if c.startswith("【工具结果】") or "不要再写工具行" in c or "这题要用工具" in c:
            continue
        question = c
        break
    if question and not _FRAG.match(question.strip()) and len(question.strip()) > 2:
        _LAST_ASK[str(who or "")] = question.strip()[:40]
    _frag = bool(question and _FRAG.match(question.strip()))
    question = _carry(question, who)
    must = _needs_tool(question)
    if _frag:
        # 半句追问：接着上一项本事查；上一项没记上（走的是直答路径），就按关键词认一项
        nm = _LAST_SKILL.get(str(who or ""))
        if not nm:
            try:
                hit = skills.match(question)
                nm = hit.name if hit else ""
            except Exception:
                nm = ""
        if nm:
            # 半句追问直接先查，别让它再自己挑工具（「那明天呢」上一句问下雨，
            # 它却去调「日期」，答成「明天是 12 月 5 日」）
            must = ""
            try:
                pre = _tool_result("技能", nm, question, None, who)
                if pre:
                    # 结果本身就是一句人话，直接说。半句追问让小模型再转述一次，
                    # 它就会跑偏（「明天照常」）。数字也不会被改。
                    log("半句追问先查了 %s：%s" % (nm, str(pre)[:30]))
                    return str(pre)
            except Exception:
                must = "技能 %s" % nm
    forced = False
    used = False
    fb_done = False
    last_tool = ""
    last_name = last_arg = last_res = ""
    repeat = 0
    num_done = False
    for _ in range(3):
        out = call_llm(msgs)
        if not out:
            return None
        head = out.strip().splitlines()[0] if out.strip() else ""
        m = _TOOL_LINE.match(head)
        if not m:
            if must and not forced and not used:
                # 该用工具的题它直接开口了：按一次，逼它写工具行
                forced = True
                log("该用工具没用（%s），重来一次" % must)
                msgs = msgs + [
                    {"role": "assistant", "content": out},
                    {"role": "user", "content":
                        "这题要用工具，不能自己猜。只回一行，例如「工具：%s」，"
                        "不要写答案。" % _force_hint(must, question)},
                ]
                continue
            # 小模型看不见"还没学会"这几个字：学到草稿就敢说"已经会了"。
            # 这句不许它说——不会就是不会，电话里说错收不回来。
            if used and last_res and _num_drift(last_res, out, question + " " + last_arg):
                # 结果里没有的数冒出来了：给它一次机会照实说，第二次还编就直接念结果
                if not num_done:
                    num_done = True
                    log("答话里有结果里没有的数：%r" % out[:40])
                    msgs = msgs + [
                        {"role": "assistant", "content": out},
                        {"role": "user", "content":
                            "你刚才的结果里只有这些数：%s。只许用这些数，别的数一个都不许出现；"
                            "结果里没有的就直接说不知道。" % "、".join(sorted(_nums(last_res)))},
                    ]
                    continue
                log("还在编数，改成直接念结果")
                return _speakable(last_res)
            if (not fb_done and len(question) <= 30
                    and _FB_ASK.search(question)
                    and last_tool not in ("不太准", "不对", "撤", "别用")):
                last = _LAST_SKILL.get(str(who or ""), "")
                if last:
                    fb_done = True
                    log("反馈没走工具（%r），让它按反馈处理" % out[:30])
                    msgs = msgs + [
                        {"role": "assistant", "content": out},
                        {"role": "user", "content": _FB_HINT % (last, last, last)},
                    ]
                    continue
            if last_tool in ("学", "学习") and \
                    re.search(r"学会了|已经会|会用了|可以(帮|替|给)您(查|办)|已经能", out):
                log("学没说成：%r -> 改口" % out[:40])
                return "我去学了，学完给您发消息。"
            return out
        name, arg = m.group(1), m.group(2).strip()
        if name == "技能":
            # 小模型会把「大盘」派给「天气」：谁匹配得最准由技能库裁决，不听它瞎猜
            want = None
            try:
                want = skills.match(question)
            except Exception:
                want = None
            got = (arg or "").split()[0] if (arg or "").split() else ""
            log("技能路由：问%r want=%s got=%s" % (question[:30], getattr(want, "name", None), got))
            if want is not None and got and got != want.name:
                log("派错技能：问%r 给的是%r，改成%s" % (question[:16], got, want.name))
                arg = "%s %s" % (want.name, arg)
            elif want is not None and not got:
                arg = "%s %s" % (want.name, arg)
        if used and (name, arg) == (last_name, last_arg):
            # 拿到结果还写同一条工具行：不能再跑一遍（反馈会被记三次），要么提醒它，要么直接说结果
            repeat += 1
            log("工具重复 %s，第%d次" % (name, repeat))
            if repeat >= 2:
                if last_name in ("不太准", "不对", "撤", "别用"):
                    return "记下了，下次我按这个标准重新评。"
                return _speakable(last_res)
            msgs = msgs + [
                {"role": "assistant", "content": out},
                {"role": "user", "content": "结果已经拿到了，不要再写工具行，直接用一句人话说出来。"},
            ]
            continue
        res = _tool_result(name, arg, question, call_llm, who)
        used = True
        last_tool = name
        last_name, last_arg, last_res = name, arg, res
        log("工具 %s(%s) -> %s" % (name, arg, res))
        msgs = msgs + [
            {"role": "assistant", "content": out},
            {"role": "user", "content": (
                "【工具结果】" + res + "。用户是在给反馈，只回一句「记下了，下次按这个标准」，"
                "不要把数据再念一遍。") if name in ("不太准", "不对", "撤", "别用") else (
                "【工具结果】" + res
                                       + "。用这个结果直接回答，说完整一句话，别只回一个数字；"
                                         "只说结果里真有的，结果里没有的（比如明天的预报）就说不知道，别推；"
                                         "别把「正在学」说成「已经会了」，也别答应办了没办的事；"
                                         "不要再写工具行，也不要自己另算一遍。")},
        ]
    # 三轮用完后的最后一句话也要过一遍：这里以前是漏网的（1005 编出「日出6点18分」，
    # 还有一次把「工具：不太准」原样念给用户）
    tail = call_llm(msgs) or ""
    head = tail.strip().splitlines()[0] if tail.strip() else ""
    if head and _TOOL_LINE.match(head):
        log("末轮吐工具行，改成结果原话：%r" % head[:30])
        return _speakable(last_res) if used else "我记下了。"
    if used and last_res and _num_drift(last_res, tail, question + " " + last_arg):
        log("末轮还在编数：%r -> 念结果" % tail[:40])
        return _speakable(last_res)
    # 模型把"只许用这些数"这类提示原样念出来了——这不是答案
    if used and last_res and re.fullmatch(r"[\d\.,，]{1,12}", (tail or "").strip()):
        log("末轮只吐了个数：%r -> 念结果" % tail[:20])
        return _speakable(last_res)
    if re.fullmatch(r"[-\d\.,]{1,16}", (tail or "").strip()):
        return "算出来是%s。" % (tail or "").strip()
    if re.search(r"只许用|不许出现|不要再写工具|这题要用工具", tail or ""):
        log("末轮念了提示语，改成念结果")
        return _speakable(last_res) if used and last_res else "这个我算不准，换个说法再问一次？"
    return tail


def scripted_reply(text):
    t = text.strip()
    # 小模型常见听错，先做一轮纠正再判断意图
    for wrong, right in (("级点", "几点"), ("祭点", "几点"), ("姬点", "几点"),
                         ("几碘", "几点"), ("时间了", "时间")):
        t = t.replace(wrong, right)
    if not t:
        return "我没听清，请再说一遍。"
    hit = _time_answer(t)
    if hit:
        return hit
    if re.search(r"你是谁|干什么|什么用|什么系统|哪位", t):
        return "我是%s，能记事、到点提醒、发消息传话，有事交给我就行。" % VOICE_NAME
    if re.search(r"有什么本事|会什么|有什么技能|有没有技能|会不会学|能不能学|"
                 r"能干什么|都能干啥|有什么能力|有没有学习|学习能力", t):
        return "我能%s。" % _ability_line()
    if re.search(r"分机|注册|状态|正常吗", t):
        return "我这边一切正常，已经作为分机 %s 注册在交换机上。" % EXT
    if re.search(r"再见|拜拜|挂了|没事了", t):
        return "好，再见。"
    return "你说的是：" + t + "。"


class MediaPort(pj.AudioMediaPort):
    """和呼叫对接的音频端口：收对方说话，发我们合成的语音。"""

    def __init__(self):
        pj.AudioMediaPort.__init__(self)
        self.lock = threading.Lock()
        self.rx = bytearray()
        self.tx = bytearray()
        self.closed = False
        self.last_rx_ts = time.time()
        # 原声留一份：识别一定会错，错了总得有东西能回去听
        self.rec = bytearray()          # 收到的（对方）
        self.rec_tx = bytearray()       # 发出去的（我们自己），挂断时跟上面混成一条
        self.rec_max = SR * 2 * 60 * 15      # 15 分钟封顶，防止磁盘被写爆
        fmt = pj.MediaFormatAudio()
        fmt.type = pj.PJMEDIA_TYPE_AUDIO
        fmt.clockRate = SR
        fmt.channelCount = 1
        fmt.frameTimeUsec = 20000        # 20ms 一帧 = 320 字节
        fmt.bitsPerSample = 16
        self.createPort("voice-port-%d" % id(self), fmt)
        self.created = True

    def push_tx(self, pcm):
        with self.lock:
            self.tx += pcm

    def clear_tx(self):
        with self.lock:
            self.tx = bytearray()

    def tx_len(self):
        with self.lock:
            return len(self.tx)

    def take_rx(self, n):
        with self.lock:
            chunk = bytes(self.rx[:n])
            del self.rx[:n]
            return chunk

    def clear_rx(self):
        with self.lock:
            self.rx = bytearray()

    def onFrameReceived(self, frame):
        data = frame.buf
        if data is None:
            return
        pcm = bytes(data)          # pjsua2 里 buf 是 ByteVector，转成 bytes 再处理
        if not pcm:
            return
        pcm = db_gain(pcm, TUNE.get("rx_db") or 0.0)   # 收话增益：模型定的值，见 load_tune()
        self.last_rx_ts = time.time()
        self._got = getattr(self, "_got", 0) + 1
        with self.lock:
            self.rx += pcm
            if len(self.rec) < self.rec_max:
                self.rec += pcm

    def onFrameRequested(self, frame):
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        n = frame.size or FRAME
        with self.lock:
            chunk = bytes(self.tx[:n])
            del self.tx[:n]
            chunk = db_gain(chunk, TUNE.get("tx_db") or 0.0)   # 说话增益
            if chunk and len(self.rec_tx) < self.rec_max:
                self.rec_tx += chunk
        if len(chunk) < n:
            chunk += b"\x00" * (n - len(chunk))
        frame.buf = pj.ByteVector(list(chunk))
        frame.size = n
        self._pulled = getattr(self, "_pulled", 0) + 1


class DTMFDetect:
    """带内按键：对方那台话机/网关要是把按键变成声音送过来，只能自己听。

    真机实测 pjsua 的 onDtmfDigit 一次都没响过——要么网关没转 RFC2833，
    要么转成了带内双音。这里按标准频率表认双音：两路音同时占优、连着三帧
    才算一个键，说完话就要求松开再按，防连发。
    """

    PAIRS = [(697, 1209, "1"), (697, 1336, "2"), (697, 1477, "3"),
             (770, 1209, "4"), (770, 1336, "5"), (770, 1477, "6"),
             (852, 1209, "7"), (852, 1336, "8"), (852, 1477, "9"),
             (941, 1209, "*"), (941, 1336, "0"), (941, 1477, "#")]

    def __init__(self):
        self.lo_fs = None
        self.hi_fs = None
        self.run = 0
        self.held = None
        # 这一帧像不像按键音（含差一点被挡下的）。按键态里靠它把双音从
        # 语音通路里剔出去——不然按一下键就被当成"他说了句听不清的话"。
        self.tone = False

    def _g(self, buf, f):
        w = 2.0 * 3.141592653589793 * f / SR
        c = 2.0 * __import__("math").cos(w)
        s1 = s2 = 0.0
        for x in buf:
            s0 = x + c * s1 - s2
            s2 = s1
            s1 = s0
        return (s1 * s1 + s2 * s2 - c * s1 * s2) / len(buf)

    def feed(self, pcm, strict=False):
        """喂一帧（20ms），认出来就返回那个键。

        strict=True 用在按键态：那时说话不算数，只等键，所以可以更松一点
        （连着两帧就算），反应快些；代价是偶尔把一段乐音认成键，但按键态
        本来就要求对面别放音乐。
        """
        n = len(pcm) // 2
        self.tone = False
        if n < 80:
            return None
        import struct as _st
        buf = _st.unpack("<%dh" % n, pcm[:n * 2])
        rms = (sum(x * x for x in buf) / n) ** 0.5
        if rms < 1200:                     # 真机按键 rms 在两万上下，说话一千多

            self.run = 0
            return None
        if self.lo_fs is None:
            self.lo_fs = sorted({p[0] for p in self.PAIRS})
            self.hi_fs = sorted({p[1] for p in self.PAIRS})
        e = {}
        for f in self.lo_fs + self.hi_fs:
            e[f] = self._g(buf, f)
        tot = sum(e.values()) or 1e-9
        lo = max(self.lo_fs, key=lambda f: e[f])
        hi = max(self.hi_fs, key=lambda f: e[f])
        rl, rh = e[lo] / tot, e[hi] / tot
        # 真机量出来的样子：697/1209 时低音 0.32、高音 0.62——低音的能量会漏到谐波上，
        # 所以低音门槛放宽到 0.25，再要求这两个音合起来占掉大半能量，别的频率没有戏。
        if rl < 0.25 or rh < 0.42 or (e[lo] + e[hi]) / tot < 0.55:
            # 差一点点的那些也报一句，好知道到底是没声音、还是频率不对
            if rl > 0.18 and rh > 0.18:
                self.tone = True          # 像按键音，但没把握：别当说话
                if not getattr(self, "quiet", 0):
                    import time as _t
                    _now = _t.time()
                    if _now - getattr(self, "last_dbg", 0) > 1.0:
                        self.last_dbg = _now
                        log("按键候选：%d/%d rms=%d r=%.2f/%.2f"
                            % (lo, hi, int(rms), rl, rh))
            self.run = 0
            return None
        self.tone = True
        k = None
        for a, b, d in self.PAIRS:
            if a == lo and b == hi:
                k = d
                break
        if k is None:
            self.run = 0
            return None
        if k == self.held:                 # 还按着，别重复报
            self.run = 0
            return None
        self.run += 1
        if self.run >= (2 if strict else 3):
            self.held = k
            return k
        return None

    def release(self):
        self.held = None


class Talker(threading.Thread):
    """一句一轮的对话线程：VAD 切句 -> 识别 -> 回复 -> 合成 -> 播放。"""

    def __init__(self, port, on_idle=None, greet=None, engine=None):
        threading.Thread.__init__(self, daemon=True)
        self.port = port
        self.alive = True
        self.on_idle = on_idle
        self.greet = greet
        self.engine = engine
        self.dtmf = queue.Queue()
        # 这一通允许按哪些键：呼出时由调用方给，谁给的谁收事件
        self.on_key = None
        # 切成一句就丢这里，识别放到别的线程做。
        # 采集循环一堵，用户说完这半句、接着说下半句，下半句就全丢了。
        self.jobs = queue.Queue(maxsize=2)
        self.speaking = False
        self.history = []
        # 等待模型时的"我还活着"信号：1.2 秒后才起底噪，别抢答
        self.waiting = False
        self.wait_since = 0.0
        self.hold_on = False
        self.hold_frames = 0
        self.hold_prompted = False
        self.call = None          # 挂了要能真发 BYE，光不吭声对方听不出来
        # 这两个字段 handle/run/_hold_loop 一直在用，但以前没人赋值：
        # 对方号码（判是不是机器人、记流水都要）和"这通是不是我打出去的"。
        # 2026-12-09 实测：1004 打 1005，第一次"没听清"就
        # AttributeError: 'Talker' object has no attribute 'peer'，通话停在那儿。
        self.peer = ""
        self.outbound_text = ""
        self.miss = 0
        self.early = None         # 早转写的结果，稍纵即逝，只对得上长度才用
        self.announce = False     # 同事打来通报：听完就挂，别你来我往
        self.hangup_requested = False
        # TTS 兜底提示音：这通里合成了几次失败的、有没有正常说出过一句、
        # 兜底收场句播完要不要挂（见 say / _tts_fallback）
        self._tts_fail = 0
        self._spoke = False
        self._hangup_when_done = ""
        # 这通的电平事实：结束交给模型看，增益它自己定
        self.audio = {"frames": 0, "loud": 0, "lv": 0.0, "lv2": 0.0,
                      "peak": 0, "asr": 0, "empty": 0}
        # 按键态：一进来就只认键、不听话（见 enter_keys）。None 就是正常语音态。
        self.key_mode = None
        self.keys = DTMFDetect()   # 带内双音检测，按键态和正常态都用它
        # 外呼就带菜单的通话：接通直接进按键态，不先寒暄再让人按键（旧通道，留字段兼容）
        self.key_phase_preset = None
        # 2026-12-24 外呼新流程：先语音播报 → 静候 → 没声没键才进按键态催确认
        self.menu_wait = None
        self.menu_since = time.time()
        self._key_wrong = 0       # 按键态里连续按错次数（按对清零）
        self._pending_confirm = None   # 来电复述确认：{"text": 原话, "readback": 复述}
        self._flush = False       # 要清缓冲（切态时置上，采集循环看到就清）
        self.tone_frames = 0      # 这一段里像按键音的帧数

    # ---------- 按键态：只认键，不听话 ----------

    def enter_keys(self, prompt, spec=None, on_digit=None, on_timeout=None,
                   replay="9", timeout=8.0, max_replay=1, say_replay=True,
                   max_wrong=KEY_MAX_WRONG):
        """进入按键态：先挂键、再念提示，然后只听双音。

        进去以后说话一概不算数——不进 VAD、不切句、不识别，也就不会再有
        "你按了键它说你没听清"这种事（2026-12-13 用户真机踩到）。
        2026-12-24：菜单外的键不再静默无视——提示"按键不正确，请重新输入"，
        连续按错 max_wrong 次自动挂断。
        """
        # 排队等着识别的那半句要丢掉，别等会儿插一句"没听清"
        try:
            while True:
                self.jobs.get_nowait()
        except Exception:
            pass
        if self.speaking or self.port.tx_len() > 0:
            self.port.clear_tx()      # 提示要重念，别叠在旧话后面
        self.early = None
        self._flush = True
        self.tone_frames = 0
        self.miss = 0
        self._key_wrong = 0
        self.key_mode = {"prompt": str(prompt or ""), "spec": spec or {},
                         "on_digit": on_digit, "on_timeout": on_timeout,
                         "replay": str(replay or ""), "timeout": float(timeout or 8.0),
                         "max_replay": int(max_replay), "say_replay": say_replay,
                         "max_wrong": int(max_wrong or KEY_MAX_WRONG),
                         "tries": 0, "said": False, "spoke_at": 0.0,
                         "drained_at": 0.0, "dead": False}
        log("进按键态：%s" % ("、".join(sorted((spec or {}).keys())) or "-"))

    def exit_keys(self, cut=False):
        """回语音态。cut=True 表示把还没播完的提示掐掉。"""
        if cut:
            self.port.clear_tx()
        self.key_mode = None
        self._flush = True
        self.tone_frames = 0
        self.miss = 0
        # 刚说出去的回执还在放，别急着把 speaking 清掉去听自己的回声
        self.speaking = self.port.tx_len() > 0
        log("回语音态")

    def _push_text(self, text):
        """只为按键态用：把一句提示合成好塞进播放缓冲，不阻塞等播完。"""
        text = _clean_speech(text)
        if not text:
            return
        try:
            wav = vc.synthesize(text, rate=SR)
            pcm, _ = vc.pcm_of_wav(wav) if wav else (b"", None)
        except Exception as e:
            log("按键提示合成失败：%s" % str(e)[:60])
            return
        if pcm:
            self.port.push_tx(pcm)
            self.speaking = True

    def _hangup_after_text(self, wait=10.0):
        """一句话推完再举手挂断（别提前挂掉，对方一个字没听见）。"""
        def go():
            t0 = time.time()
            while self.alive and self.port.tx_len() > 0 and time.time() - t0 < wait:
                time.sleep(0.05)
            time.sleep(0.35)
            self.hangup_requested = True
        threading.Thread(target=go, daemon=True).start()

    def _wrong_digit(self, kp):
        """按键态按错：提示重输、计数；连续 3 次说一句就挂断（2026-12-24 用户定）。"""
        self._key_wrong = int(getattr(self, "_key_wrong", 0)) + 1
        kp["drained_at"] = 0.0
        self.port.clear_tx()
        if self._key_wrong >= int(kp.get("max_wrong") or KEY_MAX_WRONG):
            log("按键错误累计 %d 次，挂断" % self._key_wrong)
            kp["dead"] = True
            self._push_text(KEY_WRONG_HANGUP)
            self._hangup_after_text()
            return
        log("按键错误（第 %d 次）" % self._key_wrong)
        self._push_text(KEY_WRONG_TEXT)

    # ---------- 外呼确认菜单（先语音，静候无响应再进按键态） ----------

    def set_menu_wait(self, prompt, spec=None, on_digit=None, on_timeout=None,
                      replay="9", timeout=8.0, max_replay=1, wait=MENU_WAIT_SEC):
        """记下这通外呼的确认菜单：先正常说话，静候 wait 秒没人应再进按键态。"""
        self.menu_wait = {"prompt": str(prompt or ""), "spec": spec or {},
                          "on_digit": on_digit, "on_timeout": on_timeout,
                          "replay": str(replay or ""),
                          "timeout": float(timeout or 8.0),
                          "max_replay": int(max_replay),
                          "wait": float(wait or MENU_WAIT_SEC)}
        self.menu_since = time.time()
        self._key_wrong = 0

    def _enter_menu_keys(self):
        """把挂着的确认菜单落成按键态：念菜单提示，只等键。"""
        m = getattr(self, "menu_wait", None)
        if not m:
            return
        self.menu_wait = None
        self.enter_keys(prompt=m["prompt"], spec=m["spec"], on_digit=m["on_digit"],
                        on_timeout=m.get("on_timeout"), replay=m["replay"],
                        timeout=m["timeout"], max_replay=m["max_replay"])

    # ---------- 来电复述确认（1 确认 / 2 取消 / 3 重新设置一条） ----------

    def _maybe_readback(self, text, peer_is_bot=False):
        """来电先复述确认：把要办 / 要记的话回读一遍（人称换成您），
        进按键态等 1 确认 / 2 取消 / 3 重新设置一条。
        返回 True 表示已接管这一句。闲聊、查询、寒暄、机器人互打、外呼不拦（模型 SKIP 即放行）。"""
        if peer_is_bot or self.outbound_text or self.key_mode:
            return False
        eng = self.engine
        if eng is None or getattr(eng, "state", "") != "idle":
            return False
        ag = getattr(eng, "agent", None)
        rb = ""
        if ag is not None and hasattr(ag, "readback"):
            try:
                rb = ag.readback(text) or ""
            except Exception as e:
                log("复述确认生成出错：", e)
                rb = ""
        if not rb:
            return False
        log("复述确认：", rb)
        self.waiting = False
        self._pending_confirm = {"text": str(text), "readback": rb}
        prompt = rb + "确认请按 1，取消按 2，重新设置一条请按 3，重听请按 9。"
        self.enter_keys(prompt=prompt, spec={"1": 1, "2": 1, "3": 1},
                        on_digit=self._confirm_digit,
                        on_timeout=self._confirm_timeout,
                        replay="9", timeout=READBACK_WAIT_SEC, max_replay=1)
        return True

    def _confirm_digit(self, d):
        """复述确认的按键：1 确认去办 / 2 取消 / 3 重新设置一条。"""
        p = getattr(self, "_pending_confirm", None)
        if not p:
            return False
        if d == "1":
            self._pending_confirm = None
            self._push_text("好的，这就给您办。")
            threading.Thread(target=self._exec_confirmed, args=(p,), daemon=True).start()
            return True
        if d == "2":
            self._pending_confirm = None
            self._push_text("好，这条不办了。")
            self.history.append({"role": "assistant", "content": "好，这条不办了。"})
            return True
        if d == "3":
            self._pending_confirm = None
            self._push_text("好，您重新说，我听着。")
            self.history.append({"role": "assistant", "content": "好，您重新说，我听着。"})
            return True
        return False

    def _confirm_timeout(self):
        """复述确认等不到按键：说一句再收线，别默认成确认。"""
        self._pending_confirm = None
        log("复述确认等到顶也没按键，收线")
        self._push_text("没听到您的确认，我先挂了，回头您再打来。")
        self._hangup_after_text()

    def _exec_confirmed(self, p):
        """按 1 确认后，真正把这句话交给脑子去办（后台线程，别堵采集）。"""
        text = str((p or {}).get("text") or "")
        ag = getattr(self.engine, "agent", None) if self.engine is not None else None
        try:
            self.waiting = True
            self.wait_since = time.time()
            if ag is not None:
                try:
                    ag.confirmed = True
                except Exception:
                    pass
            try:
                reply = self.engine.handle(text) or ""
            except Exception as e:
                log("确认后对话出错：", e)
                reply = "嗯，我记下了。您接着说。"
            finally:
                if ag is not None:
                    try:
                        ag.confirmed = False
                    except Exception:
                        pass
            self.waiting = False
            log("确认后回复：", reply)
            if reply:
                self.history.append({"role": "assistant", "content": reply})
                _remember(getattr(self.engine, "number", ""), reply, "call",
                          direction="out")
                self.say(reply)
            while self.alive and self.port.tx_len() > 0:
                time.sleep(0.05)
            time.sleep(0.25)
            self.menu_since = time.time()
            if getattr(self.engine, "state", "") == "ending":
                self._hangup("说完再见")
                return
            if self.on_idle:
                self.on_idle()
        except Exception as e:
            log("确认后执行出错：", e)
            self.waiting = False

    def _keys_tick(self):
        """按键态的心跳：没播完不管，播完开始数超时；重听次数到顶当超时。"""
        kp = self.key_mode
        if not kp:
            return
        if kp.get("dead"):
            return
        if not kp["said"]:
            kp["said"] = True
            kp["spoke_at"] = time.time()
            self._push_text(kp["prompt"])
            return
        if self.port.tx_len() > 0:
            kp["drained_at"] = 0.0
            return
        if not kp["drained_at"]:
            kp["drained_at"] = time.time()
            return
        if time.time() - kp["drained_at"] < kp["timeout"]:
            return
        if kp["tries"] < kp["max_replay"]:
            kp["tries"] += 1
            kp["drained_at"] = 0.0
            kp["said"] = False
            log("按键态没等到键，重放一遍（第 %d 次）" % kp["tries"])
            return
        log("按键态等到顶也没按键，按超时处理")
        cb = kp.get("on_timeout")
        self.exit_keys(cut=True)
        if cb:
            try:
                cb()
            except Exception as e:
                log("按键超时回调出错：", e)
            return
        # 引擎请的键（比如撤一条提醒）等不到人按：不能就这么收线。
        # 2026-12-13 用户真机：「我让他帮我取消，我还没按键就挂了」。
        # 撤掉这个等待，回到语音态补一句，让他有话还能接着说。
        if self.engine is not None and getattr(self.engine, "keys_wait", None):
            try:
                self.engine.keys_wait = None
            except Exception:
                pass
        try:
            self._push_text("没收到按键，这条先没动。你要撤的话，说一句“取消”我再办。")
        except Exception as e:
            log("按键超时补一句失败：", e)

    def _on_digit(self, d, at=None, src=""):
        """一个键到了。按键态里由这一档的菜单说了算，语音态里走老路。

        不管走哪条路，先给这一通的 job 记一笔事实：键 + 收到时间（2026-12-21）。
        唯一例外：对话引擎正在收授权码（await_code）时不记——那几位键拼起来就是
        查询码/支付码，不能明文落进 jobs.json 和接口（红线 8：DTMF 码不落明文）。
        """
        try:
            if at is None:
                at = time.time()
            _call = getattr(self, "call", None)
            _jid = str(getattr(_call, "job_id", "") or "") if _call else ""
            if _jid:
                _state = str(getattr(self.engine, "state", "") or "")
                if _state != "await_code":
                    _last = getattr(self, "_dtmf_rec", None)
                    _dup = bool(_last and _last[0] == str(d) and _last[2] and src
                                and _last[2] != src and float(at) - float(_last[1]) < 0.3)
                    if not _dup:
                        jobstore.add_dtmf(_jid, str(d), at)
                    self._dtmf_rec = (str(d), float(at), src)
        except Exception as e:
            log("按键记账失败：", e)
        kp = self.key_mode
        if kp:
            log("按键态收到 %s" % d)
            if kp.get("dead"):
                return
            if kp["replay"] and str(d) == kp["replay"]:
                kp["tries"] += 1
                if kp["tries"] > kp["max_replay"]:
                    log("重听次数到顶，当超时")
                    cb = kp.get("on_timeout")
                    self.exit_keys(cut=True)
                    if cb:
                        try:
                            cb()
                        except Exception as e:
                            log("按键超时回调出错：", e)
                    return
                self.port.clear_tx()
                kp["drained_at"] = 0.0
                kp["said"] = False
                log("重听（第 %d 次）" % kp["tries"])
                self._push_text(kp["prompt"])
                return
            # 2026-12-24：菜单外的键不再静默无视——提示 + 计数 + 3 次挂断
            spec = kp.get("spec") or {}
            if str(d) not in spec:
                self._wrong_digit(kp)
                return
            self._key_wrong = 0       # 按对一次，连续错计数清零
            cb = kp.get("on_digit")
            if cb:
                self.port.clear_tx()      # 按了就停：提示别念完
                try:
                    if cb(d):
                        self.exit_keys(cut=False)   # 回执已经塞进去了，别清
                except Exception as e:
                    log("按键回调出错：", e)
                return
            log("按键 %s 不在这档菜单里" % d)
            return
        # 语音态：先给这一通自己的按键规格，再给对话引擎
        if self.on_key is not None:
            try:
                if self.on_key(d):
                    return
            except Exception as e:
                log("按键处理出错：", e)
        if self.engine is not None:
            r = self.engine.handle_dtmf(d)
            if r:
                self.say(r)

    def _engine_key(self, d):
        """对话引擎请的按键：交给它办；它消化掉了（keys_wait 清空）这档就算完。"""
        r = ""
        try:
            r = self.engine.handle_dtmf(d) or ""
        except Exception as e:
            log("引擎按键出错：", e)
        if r:
            self._push_text(r)
        return getattr(self.engine, "keys_wait", None) is None

    def stop(self):
        self.alive = False
        # 挂了就是挂了：把排队等着识别的半句全倒掉，_work 也跟着退。
        # 2026-12-13 真机：电话 00:20:45 就 DISCONNECTED 了，它还在 00:20:46、
        # 00:21:30 出识别结果——线路早空了，程序还在那头自言自语。
        self._dead = True
        try:
            while True:
                self.jobs.get_nowait()
        except Exception:
            pass

    def say(self, text):
        text = _clean_speech(text)
        if not text:
            log("这句是协议残渣，不念")
            return
        # 合成靠隔壁的 TTS 服务：它挂了不许把说话线程带走，宁可这句不吭声，
        # 也得让这通电话还能继续（挂断、收话都由别的线程兜着）。
        try:
            wav = vc.synthesize(text, rate=SR)
        except Exception as e:
            log("合成失败，这句不说了：%s" % str(e)[:60])
            self._tts_fallback()
            return
        if not wav:
            self._tts_fallback()
            return
        pcm, _ = vc.pcm_of_wav(wav)
        self.port.push_tx(pcm)
        self.speaking = True
        self._tts_fail = 0
        self._spoke = True
        # TTS 这会是通的：顺手看一眼兜底提示音齐不齐，缺了后台补做
        ttsfallback.heal_async(VOICE_NAME, DATA_DIR)

    def _tts_fallback(self):
        """TTS 没合成出来：放提前存好的提示音，别让对方干等。

        同一通里连着两次合成不出来，第二次改放收场句、播完挂断——
        一直"卡"下去没意义。兜底音文件也没有就维持原样（这句空着）。
        """
        self._tts_fail = getattr(self, "_tts_fail", 0) + 1
        if self._tts_fail >= 2:
            key, end = "bye", "TTS 连续失败"
        elif not getattr(self, "_spoke", False):
            key, end = "open", ""
        else:
            key, end = "busy", ""
        pcm = ttsfallback.get(DATA_DIR, key)
        if not pcm:
            log("TTS 兜底音也没有（%s），这句只能空着" % key)
            if end:
                self._hangup(end)
            return
        self.port.push_tx(pcm)
        self.speaking = True
        log("TTS 兜底：放预录提示音 %s（第 %d 次）" % (key, self._tts_fail))
        if end:
            self._hangup_when_done = end

    def _hangup(self, why=""):
        """要挂电话：这里只举手，真发 BYE 交给 watch 线程。

        实测在说话线程里直接调 pjsua 挂断，会把媒体线程一起卡死——
        日志停住、电话在对方那头一直不断。watch 线程本来就在做这件事，交给它。
        """
        log("请求挂断：%s" % (why or "-"))
        self.hangup_requested = True
        self.alive = False

    def _early_asr(self, pcm):
        """人刚停半秒先转一遍。转错了没关系，长度对不上就重转。"""
        text = ""
        try:
            text = vc.transcribe(wav_bytes(pcm))
        except Exception as e:
            log("[early] 转写出错：", e)
        if self.early is not None:
            self.early["text"] = text or ""
            self.early["done"] = True

    def _take_early(self, pcm):
        """早转的结果只在「后面一个字没再多说」时才算数。"""
        if self.early is None:
            return None
        t0 = time.time()
        while time.time() - t0 < 0.6 and self.early is not None \
                and not self.early.get("done"):
            time.sleep(0.02)
        e = self.early
        if not e or not e.get("done") or e.get("n") != len(pcm):
            return None
        return e.get("text") or None

    def _hold_loop(self):
        """模型在想的时候，给一点点底噪。轻到不打扰，重到能听出线没断。"""
        while self.alive:
            # 对面也是机器人时不要垫场话：它会把「我查一下，稍等」当成我说的话录进去，
            # 然后回一句「没听清，您贵姓」（本轮真踩到）。人需要这点安抚，机器不需要。
            try:
                peer_is_bot = identity.digits_of(self.peer) in _robot_exts()
            except Exception:
                peer_is_bot = False
            if peer_is_bot:
                self.hold_on = False
                time.sleep(0.05)
                continue
            try:
                if self.waiting and not self.speaking and not self.key_mode:
                    el = time.time() - self.wait_since
                    if el >= hold.DELAY and self.port.tx_len() <= FRAME * 2:
                        # 攒够 40ms 就让出，别把缓冲顶满造成延迟
                        if hold.PROMPT_AT > 0 and el >= hold.PROMPT_AT and not self.hold_prompted \
                                and hold.PROMPT_PCM:
                            self.port.push_tx(hold.PROMPT_PCM)
                            self.hold_prompted = True
                        else:
                            self.port.push_tx(hold.frame(self.hold_frames))
                            self.hold_frames += 1
                        self.hold_on = True
                else:
                    if self.hold_on:
                        log("等待结束，底噪停（等了 %0.1fs）" % (time.time() - self.wait_since))
                    self.hold_on = False
                    self.hold_frames = 0
                    self.hold_prompted = False
            except Exception as e:
                log("底噪出错：", e)
            time.sleep(0.02)

    def _work(self):
        """识别与合成都在这里跑，跟采集分开——说话的时候不能堵着耳朵。"""
        while self.alive:
            try:
                pcm = self.jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            if getattr(self, "_dead", False):
                return
            try:
                self.handle(pcm[0], pcm[1])
            except Exception as e:
                log("处理出错：", e)

    def run(self):
        # 打招呼前先丢掉接通瞬间攒下的音频，免得把接通噪声当成人说话
        load_tune()
        self.port.clear_rx()
        greet = self.greet
        # 对面是机器人就不抢先开口：两边同时打招呼，声音叠在一起，
        # 自己的话被对方捡走录进识别（实测 1005 把 1004 的招呼和自己的招呼串成一句，
        # 然后一路「没听清，您贵姓」）。机器人之间由打的那一方先说。
        try:
            peer_is_bot = identity.digits_of(self.peer) in _robot_exts()
        except Exception:
            peer_is_bot = False
        if peer_is_bot and not self.outbound_text:
            greet = ""
            log("对方是机器人，先听完再说")
        if peer_is_bot and self.menu_wait:
            # 机器人互打带菜单：对面靠 X-Voice-Menu 定时自己按键，仍直接进按键态
            greet = ""
        if peer_is_bot and self.engine is not None:
            try:
                self.engine.peer_bot = True
            except Exception:
                pass
        # 机器人之间要"听完再回"：合成语音在逗号处会停一下，
        # 按人那套 0.96 秒静音判尾会把一句话切两半，于是互相都只听到半句。
        end_silence = 80 if peer_is_bot else END_SILENCE
        if self.announce:
            greet = "收到，我看看啊。"
        elif greet and self.engine is not None:
            try:
                greet = self.engine.opening()
            except Exception as e:
                log("开场失败：", e)
        if greet:
            self.say(greet)
            time.sleep(0.2)
            self.port.clear_rx()
        if peer_is_bot and self.menu_wait:
            # 机器人互打：保持老路——不先寒暄，接通直接进按键态，
            # 把播报内容并进按键提示里一起念（对面靠 X-Voice-Menu 定时自己按键）
            try:
                _m = self.menu_wait
                _base = str(self.outbound_text or "").rstrip("。，！ ")
                _mp = str(_m.get("prompt") or "")
                if _base:
                    _m["prompt"] = _base + "。" + _mp
            except Exception:
                pass
            self._enter_menu_keys()
            self.port.clear_rx()
        if self.announce:
            while self.port.tx_len() > 0:
                time.sleep(0.05)
            time.sleep(0.6)
            self._hangup("同事通报，听完就挂")
            return
        buf = bytearray()
        speech = 0
        silence = 0
        started = False
        barge_hist = []          # 播报中最近 BARGE_WINDOW 帧的"够响"记录（1/0）
        barge_pre = bytearray()  # 播报中滚动的预录，打断时拼回识别缓冲
        threading.Thread(target=self._hold_loop, daemon=True).start()
        threading.Thread(target=self._work, daemon=True).start()
        peer_fuse = float(behave.get("peer_max_sec"))
        t_conn = time.time()
        self._last_voice = time.time()
        peer_idle = 8.0
        try:
            peer_idle = float(behave.get("peer_idle_sec") or peer_idle)
        except Exception:
            pass
        while self.alive:
            # 互打收线：两边都"好的、那我先挂吧"客气着，谁都不真挂，一通能挂五分钟。
            # 谁说完、两边都没声 8 秒就收线——不等对方回话，也不陪聊。
            try:
                if identity.digits_of(self.peer) in _robot_exts() and not self.key_mode \
                        and not self.speaking and not getattr(self, "waiting", False) \
                        and self.port.tx_len() <= FRAME \
                        and time.time() - getattr(self, "_last_voice", 0) > peer_idle:
                    log("互打静音 %d 秒，收线" % int(peer_idle))
                    self._hangup("互打静音")
                    break
            except Exception:
                pass
            # 两个机器人客气起来能一直聊：只给一根时间保险丝，不是规矩，是防跑飞
            try:
                if time.time() - t_conn > peer_fuse and \
                        identity.digits_of(self.peer) in _robot_exts():
                    log("机器人通话超过 %d 秒，收线" % int(peer_fuse))
                    self._hangup("机器人通话超时")
                    break
            except Exception:
                pass
            # 按键：pjsip 线程塞进队列，这里按顺序处理，不和其他回调抢资源
            try:
                while not self.dtmf.empty():
                    item = self.dtmf.get_nowait()
                    if isinstance(item, tuple):
                        self._on_digit(item[0], item[1] if len(item) > 1 else None,
                                       item[2] if len(item) > 2 else "")
                    else:
                        self._on_digit(item)
            except Exception as e:
                log("按键处理出错：", e)

            # 对话引擎请了按键（ask_keys）：也进按键态，别一边等键一边听他说
            if not self.key_mode and self.engine is not None:
                w = getattr(self.engine, "keys_wait", None)
                if w and time.time() - float(w.get("at") or 0) < 120:
                    _do, _no = str(w.get("do_digit") or "1"), str(w.get("no_digit") or "0")
                    self.enter_keys(
                        str(w.get("say") or ""),
                        spec={_do: 1, _no: 1, "2": 1},
                        on_digit=lambda d: self._engine_key(d),
                        replay="9", timeout=20.0, max_replay=1)

            # 按键态：只认键，一句话都不听
            if self.key_mode:
                self._keys_tick()
                buf = bytearray()
                started = False
                speech = 0
                silence = 0
                self.early = None
                chunk = self.port.take_rx(FRAME)
                if not chunk:
                    time.sleep(0.01)
                    continue
                try:
                    k = self.keys.feed(chunk, strict=True)
                    if k:
                        log("按键（带内）：", k)
                        self.dtmf.put((k, time.time(), "inband"))
                    if pcm_rms(chunk) < 200 and getattr(self.keys, "held", None):
                        self.keys.release()
                except Exception as e:
                    log("按键检测出错：", e)
                continue

            # 切态（进按键态/回语音态）时清干净：半句残留不许带进新态，
            # 否则你进按键前说的半句话，会在提示播完时突然冒出来被识别
            if self._flush:
                self._flush = False
                buf = bytearray()
                started = False
                speech = 0
                silence = 0
                self.early = None
                barge_hist = []
                barge_pre = bytearray()
                self.port.clear_rx()

            # 播完了就该重新听：speaking 只在 say() 里置 True，
            # 过去没有任何地方清它，机器人对机器人时这一通就永远听不进去。
            if self.speaking and self.port.tx_len() <= FRAME:
                self.speaking = False
                barge_hist = []
                barge_pre = bytearray()
                self.menu_since = time.time()
                log("播完了，开始听")
                # 兜底收场句播完了：该挂了（_tts_fallback 里立的口令）
                if getattr(self, "_hangup_when_done", ""):
                    _why = self._hangup_when_done
                    self._hangup_when_done = ""
                    self._hangup(_why)

            # 2026-12-24 外呼新流程：先语音播报 → 静候 wait 秒没人说话也没按键
            # → 才进按键态，念"请按键确认：…"催一下。打断、接话都走正常语音对话。
            if self.menu_wait and not self.key_mode and not self.speaking \
                    and not started and not self.waiting and not self.hold_on \
                    and time.time() - self.menu_since >= float(self.menu_wait.get("wait") or MENU_WAIT_SEC):
                log("外呼没等到回应，进按键态催确认")
                self._enter_menu_keys()
                continue

            chunk = self.port.take_rx(FRAME)
            if not chunk:
                time.sleep(0.01)
                continue
            # 带内按键：认出来就当一次按键，和 RFC2833 那条路并到同一个队列
            try:
                if not hasattr(self, "keys"):
                    self.keys = DTMFDetect()
                _armed = bool(getattr(self.engine, "keys_wait", None))
                k = self.keys.feed(chunk, strict=_armed)
                if k:
                    log("按键（带内）：", k)
                    self.dtmf.put((k, time.time(), "inband"))
                    self.keys.release()
                if pcm_rms(chunk) < 200 and getattr(self.keys, "held", None):
                    self.keys.release()
                # 按键音不许进语音通路：进了就会被识别成空，记一次"没听清"，
                # 按三次就自动挂断（2026-12-13 真机：按 1 被说听不清，最后自己挂了）
                if getattr(self.keys, "tone", False):
                    self.tone_frames += 1
                    continue
            except Exception as e:
                log("按键检测出错：", e)
            level = pcm_rms(chunk)
            # 播报期间自己的声音会从对方扬声器跑回来（免提尤其明显），
            # 跟真人插话在波形上分不出来，只能把门槛抬高：真人大声插话照样够得着，
            # 回声一般够不着。2026-12-24：2.6x 太聋（用户说一句得重复好几遍），降到 1.8x。
            _vm = TUNE.get("vad_mult") or 1.0
            if self.speaking:
                thresh = SPEECH_RMS * 1.8 * _vm
            elif self.hold_on:
                thresh = SPEECH_RMS * 1.6 * _vm
            else:
                thresh = SPEECH_RMS * 1.0 * _vm
            loud = level > thresh
            try:
                a = self.audio
                a["frames"] += 1
                if loud:
                    a["loud"] += 1
                    a["lv"] += level
                    a["lv2"] += level * level
                    if level > a["peak"]:
                        a["peak"] = level
            except Exception:
                pass

            # 播放中被打断（只限真人；机器人不插话）
            if self.speaking:
                if peer_is_bot:
                    # 机器人不插话：我在说的时候，对方的话一概不进缓冲，
                    # 免得说完回头再处理一堆叠在一起的半句。
                    speech = 0
                    self.port.clear_rx()
                    buf = bytearray()
                    continue
                # 2026-12-24：旧逻辑要连续 0.3s 每帧都够响、掉一帧就清零，用户说一句
                # 要重复好几遍才被听见。改成滑窗：最近 0.5s 里 ≥12 帧够响就打断
                # （字间停顿、轻微掉帧不再清零）；同时滚动留 0.5s 预录，打断时
                # 拼回识别缓冲，开口头几个字不会再丢。停播后直接安静听，不垫"你先说"。
                barge_pre += chunk
                _pre_n = BARGE_PREROLL * FRAME
                if len(barge_pre) > _pre_n:
                    barge_pre = barge_pre[-_pre_n:]
                barge_hist.append(1 if loud else 0)
                if len(barge_hist) > BARGE_WINDOW:
                    barge_hist = barge_hist[-BARGE_WINDOW:]
                if sum(barge_hist) >= BARGE_LOUD_MIN:
                    self.port.clear_tx()
                    self.speaking = False
                    buf = bytearray(barge_pre)
                    started = True
                    silence = 0
                    speech = 0
                    self.early = None
                    barge_hist = []
                    barge_pre = bytearray()
                    log("对方插话，停止播放")
                    continue
                # 还在播：这帧只进预录，不进识别缓冲，等播完 / 被打断再说
                continue

            buf += chunk
            if loud:
                speech += 1
                silence = 0
                self._last_voice = time.time()
                self.menu_since = time.time()
                if started and self.early is not None:
                    self.early = None      # 又接着说，早转的那份不算了
                if not started and speech >= START_FRAMES:
                    started = True
                    log("检测到说话")
            else:
                speech = 0
                if started:
                    silence += 1

            if started and silence == EARLY_SILENCE and self.early is None \
                    and len(buf) >= MIN_SPEECH * FRAME:
                self.early = {"n": len(buf), "text": None, "done": False}
                threading.Thread(target=self._early_asr, args=(bytes(buf),),
                                 daemon=True).start()

            if started and (silence >= end_silence or len(buf) >= MAX_UTTER * FRAME):
                if len(buf) >= MIN_SPEECH * FRAME:
                    pcm1 = bytes(buf)
                    pre = self._take_early(pcm1)
                    try:
                        self.jobs.put_nowait((pcm1, pre))
                    except queue.Full:
                        log("上一句还没处理完，这句先丢")
                self.early = None
                buf = bytearray()
                started = False
                silence = 0
                speech = 0

    def handle(self, pcm, pre=None):
        t0 = time.time()
        self.waiting = True
        self.wait_since = t0
        text = pre if pre is not None else vc.transcribe(wav_bytes(pcm))
        log("识别：", text, "(%0.1fs)" % (time.time() - t0))
        try:
            self.audio["asr"] += 1
            if not text:
                self.audio["empty"] += 1
        except Exception:
            pass
        if not text:
            self.waiting = False
            # 连着几次都听不出来，就别一直"请您再说一遍"了——对方会以为电话坏了，
            # 而且这通会永远挂不掉。说清楚再挂，比耗着强。
            self.miss = getattr(self, "miss", 0) + 1
            if self.miss >= 3:
                self.say("这边一直听不太清，我先挂了，您回头再打给我。")
                while self.alive and self.port.tx_len() > 0:
                    time.sleep(0.05)
                self._hangup("连续三次没听清")
                return
            # 对方也是机器人时别互相"请你再说一遍"，那是刷屏不是对话；
            # 安静等它说完，实在听不见就安静收线。
            if identity.digits_of(self.peer) in _robot_exts():
                return
            self.say("我没听清，请再说一遍。")
            return
        self.miss = 0
        try:
            peer_is_bot = identity.digits_of(self.peer) in _robot_exts()
        except Exception:
            peer_is_bot = False
        if peer_is_bot and self.engine is not None:
            try:
                self.engine.peer_bot = True
            except Exception:
                pass
        if peer_is_bot:
            # 对面是机器人：它说「我查一下」不是问我事，别接
            if _is_filler(text):
                log("机器人之间的垫场话（%s），不回" % text[:12])
                self.waiting = False
                return
            # 互打是验线，不是陪聊：来回够数就自己收线
            self.bot_turns = getattr(self, "bot_turns", 0) + 1
            cap = int(behave.get("peer_max_turns"))
            log("机器人互答第 %d 轮（上限 %d）" % (self.bot_turns, cap))
            if self.bot_turns > cap:
                self.say("好，这边都清楚了，先挂了啊。")
                while self.alive and self.port.tx_len() > 0:
                    time.sleep(0.05)
                time.sleep(0.2)
                self._hangup("机器人互答已够")
                return
        if self.engine is not None:
            # 记下来：外呼回执的 transcript 全靠这段，不记就等于这通没说过话
            self.history.append({"role": "user", "content": text})
            if len(self.history) > 16:
                self.history = self.history[-16:]
            _remember(getattr(self.engine, "number", ""), text, "call")
            hard = _capability_reply(text)
            if hard:
                reply = hard
            elif getattr(self.engine, "state", "") == "idle" and _is_lookup(text):
                # 不再垫「我查一下，稍等」：查完直接说结论。用户 2026-12-09 定的。
                # 外面查不到时别甩那句"没找到可靠的说法"——先交给脑子（它有工具，
                # 待办、任务这类根本不归外面查）。真机踩过：「帮我查一下我待办」
                # 被判成外部检索，外面搜不到，用户听到的就是那句莫名其妙的话。
                got = _lookup_answer(text)
                if got:
                    reply = got
                else:
                    try:
                        reply = self.engine.handle(text) or _no_data_line(text)
                    except Exception as e:
                        log("对话出错：", e)
                        reply = _no_data_line(text)
            else:
                # 2026-12-24 来电复述确认：要办事 / 要记 / 涉时间数字的话先把
                # 人称换好复述一遍，等按 1 确认才真办（闲聊查询模型给 SKIP 直接答）
                if self._maybe_readback(text, peer_is_bot):
                    _p = getattr(self, "_pending_confirm", None) or {}
                    _h = str(_p.get("readback") or "")
                    if _h:
                        self.history.append({"role": "assistant", "content": _h})
                    self.waiting = False
                    return
                try:
                    # 对面是机器人就别说垫场话：它会把「我看一眼行情」当成我的问题，
                    # 于是又去查一遍，两边互相喂（真机踩到过）
                    pre = "" if peer_is_bot else self.engine.preface(text)
                    if pre:
                        self.say(pre)
                    reply = self.engine.handle(text)
                except Exception as e:
                    log("对话出错：", e)
                    reply = "嗯，我记下了。您接着说。"
            self.waiting = False
            log("回复：", reply)
            if reply:
                self.history.append({"role": "assistant", "content": reply})
                _remember(getattr(self.engine, "number", ""), reply, "call", direction="out")
                self.say(reply)
            while self.alive and self.port.tx_len() > 0:
                time.sleep(0.05)
            time.sleep(0.25)
            self.menu_since = time.time()
            if getattr(self.engine, "state", "") == "ending":
                self._hangup("说完再见")
                return
            if self.on_idle:
                self.on_idle()
            return
        self.history.append({"role": "user", "content": text})
        if TASK_HINT.search(text) and len(text) >= 6:
            try:
                t = add_task(text, source="call",
                             requester=identity.digits_of(getattr(self, "peer", "") or "") or "")
                log("记下任务 %s：%s" % (t["id"], text))
            except Exception as e:
                log("记任务失败：", e)
        reply = (_time_answer(text) or _capability_reply(text)
                 or _agent_reply(llm_reply, self.history, who=getattr(self, "peer", ""))
                 or scripted_reply(text))
        self.history.append({"role": "assistant", "content": reply})
        if len(self.history) > 8:
            self.history = self.history[-8:]
        log("回复：", reply)
        self.say(reply)
        # 等播完再继续听，避免自己的声音被当成人声
        while self.alive and self.port.tx_len() > 0:
            time.sleep(0.05)
        time.sleep(0.25)
        if self.on_idle:
            self.on_idle()



_KEY_PLEDGE = re.compile(r"按\s*[0-9０-９一二三四五六七八九零?#*]")


def _strip_key_pledge(say):
    """播报里说了"按X"却没真挂按键，就把这几句剪掉——宁可不说，不许许空诺。

    2026-12-13 真机：播报念了"吃了按一，退订请按零"，可这通根本没挂按键，
    他按了 1 没人接，还把按键音喂给识别，三次"没听清"自己挂断了。
    """
    s = str(say or "").strip()
    if not s or not _KEY_PLEDGE.search(s):
        return s
    parts = re.split(r"(?<=[。！？；\n])|(?<=，)", s)
    keep = [p for p in parts if not _KEY_PLEDGE.search(p)]
    out = "".join(keep).strip()
    return out or s


def _menu_line(menu):
    """{"1":"吃了","2":"没吃"} → "吃了按 1，没吃按 2，重听请按 9。" """
    seg = []
    for k in sorted(menu.keys(), key=lambda x: str(x)):
        if str(k) == "9":
            continue
        seg.append("%s按 %s" % (str(menu[k]), k))
    seg.append("重听请按 9")
    return "，".join(seg) + "。"


def _menu_keys(menu, about=""):
    """菜单变成这通电话的按键规格：按了就是"办"，不是"证据"。"""
    spec = {}
    for k, label in (menu or {}).items():
        k = str(k).strip()
        if not k or k == "9":
            continue
        spec[k] = {"event": "menu", "tag": str(label),
                   "say": "谢谢确认，记下了：%s。" % str(label),
                   "remember": "到点提醒「%s」，他按了 %s：%s" % (
                       str(about)[:30], k, str(label)),
                   "hangup": True}
    return spec


def _menu_phase(prompt, timeout=8.0):
    # 2026-12-24：先语音播报，静候 wait 秒无响应才进按键态；prompt 是菜单提示
    return {"prompt": str(prompt), "replay": "9",
            "timeout": float(timeout), "max_replay": 1,
            "wait": MENU_WAIT_SEC}


def _due_line(text):
    """到点提醒开口那句话：由模型按事由现说，模板只兜底。"""
    try:
        sys_p = ("你是%s。这通电话是你自己排的提醒，现在到点了，电话接通了。\n"
                 "要提醒他的事：「%s」\n"
                 "说一句开口的话：点明是你要提醒他这件事，简短自然，别念稿子，"
                 "四十字以内，只输出这一句。"
                 % (VOICE_NAME, str(text)[:80]))
        got = (llm_chat([{"role": "user", "content": "到点了。"}], sys_p,
                        timeout=6, max_tokens=60) or "").strip().replace("\n", " ")
        got = got.strip("“”\"' ")
        if 6 <= len(got) <= 80:
            return got
    except Exception as e:
        log("到点开口出错：", e)
    return "到点儿了，提醒您：%s" % str(text)[:40]


def _density_verdict(to, text, n):
    """一小时里已经打了几通，还该不该再打——这问题归模型，不归计数表。

    返回 True 打 / False 先别打 / None 问不出来（那就照打，别因为模型抽风误事）。
    """
    try:
        who = identity.digits_of(to) or to
        sys_p = ("你是%s，正要打电话。现在 %s。\n这通要打给 %s，事由：%s\n"
                 "过去一小时你已经给他打了 %d 通电话。\n"
                 "只判断这一件事：现在这通该不该打。\n"
                 "掂量这两头：约好几点、到点必须兑的（他说了\"半小时后回电\"、"
                 "约了会议、误了会误事），不能拖，照样打；"
                 "只是提醒、汇报、可早可晚的小事，而他已经连着接了你几通，"
                 "再打就是招人烦——那就 NO，等他缓过来再说。\n"
                 "只回一行：YES 或 NO，后面一句话理由。"
                 % (VOICE_NAME, time.strftime("%H:%M"), who, str(text)[:60], n))
        got = (llm_chat([{"role": "user", "content": "该不该打？"}], sys_p,
                        timeout=6, max_tokens=60) or "").strip()
        log("密度判断（%d 通）：%s" % (n, got[:60]))
        up = got.upper()
        if up.startswith("YES") or up.startswith("Y"):
            return True
        if up.startswith("NO") or up.startswith("N"):
            return False
    except Exception as e:
        log("密度判断出错：", e)
    return None


class BotCall(pj.Call):
    def __init__(self, acc, call_id=pj.PJSUA_INVALID_ID, outbound_text=None, job_id=None,
                 brief=None, keys=None, callback=None, phase=None):
        pj.Call.__init__(self, acc, call_id)
        self.talker = None
        self.engine = None
        self.brief = brief or {}
        self.outbound_text = outbound_text
        self.job_id = job_id
        self.connected_at = None
        self.peer = ""
        self._media_ready = False
        self._greeted = False
        self.created_at = time.time()
        self.keys_spec = keys or {}   # {"0": {"event": "unsub", "tag": "...", "say": "..."}}
        self.phase = phase or None    # 带菜单的通话：{"prompt":..., "replay":"9", "timeout":8}
        # 被叫方专用：对面机器人发了按键菜单（INVITE 头 X-Voice-Menu 带键位）。
        # 机器人之间靠"听懂"传菜单不可靠——8k 电话音过 TTS+ASR 出来是"亲亲的阿姨"，
        # 所以菜单键位走 SIP 头这条确定通道，声音只负责给人听。
        self.bot_menu = ""
        self.key_cb = callback or ""  # 按了之后 POST 给谁
        if self.keys_spec:
            log("这通收按键：%s%s" % (list(self.keys_spec), "（有回传地址）" if self.key_cb else ""))
        self.new_tasks = []          # 这通电话里新起的待办，挂机后要发回执
        self.port = MediaPort()

    # ---- 达令：认人、记事件、留原声 ----

    def _on_event(self, kind, payload):
        log("事件 %s：%s" % (kind, json.dumps(payload, ensure_ascii=False)[:200]))
        report(kind, payload)
        # 电话里交代的事，光进 ticket 不够：ticket 的 done 只表示"问清楚了"，
        # 不代表"事办了"。这里同时落一条待办，主 Agent 查 /tasks 就能接手。
        if kind == "task_new":
            try:
                text = str(payload.get("summary") or payload.get("text") or "").strip()
                if text:
                    t = add_task(text, source="call",
                                 extra={"ticket": payload.get("id"),
                                        "person": payload.get("person")},
                                 requester=identity.digits_of(self.peer) or "")
                    self.new_tasks.append(t)
                    log("任务已落待办：%s" % t.get("id"))
            except Exception as e:
                log("落待办失败：", e)

    def _on_key(self, digit):
        """这一通允许的键，按了就算数：记事件、回传调用方、照说的那句播出来。"""
        # 一通里同一件事只认一次：菜单按键按了之后对方可能连按两下（机器人补按），
        # 账不能记两遍，回执也不该说两遍。只对"到点菜单"这一类去重——
        # 对话里的按键（比如按 0 撤账）可以按多次，第二次是真的第二件事。
        _is_menu = str((self.keys_spec or {}).get(str(digit), {}).get("event") or "") == "menu"
        if _is_menu and getattr(self, "_key_done", False):
            log("按键 %s 忽略：这通菜单已经确认过了" % digit)
            return True
        spec = (self.keys_spec or {}).get(str(digit))
        if not spec:
            return False
        if _is_menu:
            self._key_done = True
        if self.talker:
            try:
                # 按了就停：还没念完的播报 / 菜单提示掐掉，直接回执
                self.talker.menu_wait = None
                self.talker.port.clear_tx()
            except Exception:
                pass
        _peer = identity.digits_of(self.peer) or str(self.peer or "")
        ev = {"at": store.now_str(), "digit": str(digit), "peer": _peer,
              "job": str(self.job_id or ""), "event": str(spec.get("event") or ""),
              "tag": str(spec.get("tag") or ""), "spec": spec}
        try:
            store.append_jsonl("keyevents.jsonl", ev)
        except Exception as e:
            log("按键留痕失败：", e)
        log("按键 %s -> %s" % (digit, json.dumps(spec, ensure_ascii=False)[:120]))
        report("key_pressed", ev)
        if self.key_cb:
            threading.Thread(target=_post_json, args=(self.key_cb, ev),
                             daemon=True).start()
        say = str(spec.get("say") or "")
        if say and self.talker:
            self.talker.say(say)
        note = str(spec.get("remember") or "")
        if note:
            try:
                _remember(identity.digits_of(self.peer) or "", note, "call")
            except Exception as e:
                log("按键记忆失败：", e)
        if spec.get("hangup") and self.talker:
            # 不能马上挂：那句话还没播完，对方一个字都听不见就掉线了（真机踩到）
            threading.Thread(target=self._hangup_after_say, daemon=True).start()
        return True

    def dtmf_send(self, digit):
        """我这个机器人真按一下键发给对面。

        对面是别的机器人、它在电话里念"按 1 确认"的时候，这一下就是我的回答。
        以前只会听不会按：它念完菜单等着，我这边干听着，八秒过去记成"未确认"。
        """
        d = str(digit or "").strip()[:1]
        if d not in "0123456789*#":
            raise ValueError("键只能是 0-9、*、#")
        self.dialDtmf(d)
        log("已发按键 %s -> %s" % (d, self.peer))
        try:
            store.append_jsonl("keyevents.jsonl", {
                "at": store.now_str(), "digit": d, "event": "sent",
                "peer": identity.digits_of(self.peer) or str(self.peer or ""),
                "job": str(self.job_id or ""), "tag": "机器人自己按的", "spec": {}})
        except Exception as e:
            log("按键留痕失败：", e)
        return d

    def _auto_press_menu(self):
        """对面机器人给了按键菜单：我这边听完就按它列的第一位（约定 1＝收到）。

        菜单键位是从 INVITE 头 X-Voice-Menu 来的，不靠听声音——8k 电话音过
        TTS 再进 ASR，出来常是"亲亲的阿姨"，靠它认菜单必输。
        太早按会把它播报截断，所以先让它念两三秒；没按上再补一次。
        """
        d = next((ch for ch in str(self.bot_menu or "") if ch in "0123456789*#"), "")
        if not d:
            log("菜单头里没有可按键位：%r" % self.bot_menu)
            return

        def go():
            time.sleep(3.0)
            for i in range(2):
                try:
                    if not self.isActive():
                        return
                except Exception:
                    pass
                try:
                    self.dtmf_send(d)
                    log("按了对面菜单：第 %d 次按 %s" % (i + 1, d))
                except Exception as e:
                    log("按菜单失败：", e)
                    return
                time.sleep(3.5)

        threading.Thread(target=go, daemon=True).start()

    def _key_timeout(self):
        """按键菜单等到顶也没按键：记一笔未确认，说一句就收线。

        宁可记"未确认"，也不能默认成"他做了"——这通电话的全部意义就在这一位上。
        """
        ev = {"at": store.now_str(), "digit": "", "event": "no_key",
              "peer": identity.digits_of(self.peer) or str(self.peer or ""),
              "job": str(self.job_id or ""), "tag": "未确认", "spec": {}}
        try:
            store.append_jsonl("keyevents.jsonl", ev)
        except Exception as e:
            log("按键留痕失败：", e)
        log("按键菜单没等到按键，记未确认")
        report("key_timeout", ev)
        if self.key_cb:
            threading.Thread(target=_post_json, args=(self.key_cb, ev),
                             daemon=True).start()
        try:
            if self.talker:
                self.talker.menu_wait = None
                self.talker._pending_confirm = None
                self.talker._push_text("没听到您的确认，我先挂了，回头再联系您。")
        except Exception:
            pass
        threading.Thread(target=self._hangup_after_say, daemon=True).start()

    def _hangup_after_say(self):
        t = self.talker
        try:
            for _ in range(200):          # 最多等 10 秒
                if not t or not t.alive or t.port.tx_len() <= FRAME:
                    break
                time.sleep(0.05)
            time.sleep(0.35)
        except Exception:
            pass
        if t:
            t.hangup_requested = True

    def _agent_task(self, body, due=None, to=None):
        """脑子决定记一件事：落待办，挂机后照发回执。

        to 是「这件事该打给谁」：同事让你通知第三个人时，默认值（来电号）是错的。
        """
        num = identity.digits_of(self.peer) or ""
        tgt = identity.digits_of(str(to or "")) or num
        t = add_task(body, source="call", requester=num,
                     extra={"to": tgt, "for": tgt})
        self.new_tasks.append(t)
        log("脑子记事：%s" % t.get("id"))
        return t

    def _agent_callback(self, body, due=None):
        num = identity.digits_of(self.peer) or ""
        t = add_task(body, source="call", requester=num,
                     extra={"to": num, "kind": "callback",
                            "say": "喂，我是%s，刚才您让我回个电话，现在方便说吗？" % VOICE_NAME})
        self.new_tasks.append(t)
        log("脑子约回电：%s -> %s" % (t.get("id"), t.get("due_at")))
        return t

    def _agent_delegate(self, ext, what, due=""):
        """把事托付给另一个机器人：打过去，用一句它听得懂的话交代。"""
        ext = identity.digits_of(str(ext or ""))
        if not ext or ext not in _robot_exts():
            log("托付目标不认：%r" % ext)
            return False
        who = identity.digits_of(self.peer) or ""
        line = "%s，我这边是%s。帮我记一下：%s给%s打个电话，说「%s」。" % (
            _peer_names().get(ext, ""), who or VOICE_NAME,
            (due or ""), who, what[:40])
        try:
            r = BOT.call_out(ext, line, "normal")
            log("托付 %s：%s -> %s" % (ext, line[:60], r))
            return not r.get("queued")
        except Exception as e:
            log("托付失败：", e)
            return False

    def _mk_agent(self, num):
        # 把这一通本身交进去：机器人之间要按键确认时，它得能真发一个 DTMF 出去
        ag = kg_agent(num, brief_dict=self.brief, channel="call",
                      ctx_extra={"call": self})
        # 这通带确认菜单时告诉脑子有哪些键：口头说结果不算数，得请对方按键
        try:
            menu = {str(k): str((v or {}).get("tag") or "")
                    for k, v in (self.keys_spec or {}).items()
                    if isinstance(v, dict) and v.get("event") == "menu"}
            if menu and ag is not None:
                ag.call_menu = menu
        except Exception as e:
            log("挂菜单给脑子出错：", e)
        return ag

    def _mk_engine(self):
        try:
            self.peer = self.getInfo().remoteUri or ""
        except Exception:
            self.peer = ""
        num = identity.digits_of(self.peer)
        if not self.brief:
            # 来电、以及没走 _call_out 的通话：临场备课，至少知道对方是谁、账上有什么事
            try:
                self.brief = build_brief(num, incoming=not self.outbound_text)
            except Exception as e:
                log("临场备课失败：", e)
                self.brief = {}
        self.engine = dialogue.Engine(
            num, VOICE_NAME,
            # 电话里不给工具表：查数据是 _try_skill 的活，它排在这里前面。
            # 9B 一旦看见技能清单就乱点——实测「你怎么才打过来」被它派去查深证成指，
            # 「机票买了吗」被派去查空气质量，还得把这堆当话念出来。
            llm=lambda h: llm_reply(h, brief=getattr(self, "brief", None), tools=False),
            on_event=self._on_event,
            outbound={"text": self.outbound_text} if self.outbound_text else {},
            on_async=self._on_skill_async,
            on_learn=self._on_learn,
            on_lookup=lambda t: _lookup_answer(t, fetch_timeout=5, llm_timeout=12, bodies=1)
                             or _no_data_line(t),
            on_share=share.share_by_words,
            on_callback=self._on_callback,
            on_status=self._on_status,
        )
        self.engine.number = num
        if AGENT_LOOP:
            try:
                self.engine.agent = self._mk_agent(num)
                log("这台电话交给脑子开：%s" % VOICE_NAME)
            except Exception as e:
                log("装脑子失败，走老路：", e)
        # 机器人同事不是客人：别给它建档、别问「您贵姓」。
        # 它打过来一句「我是小丽，明天九点开会」，被当成新客人就会回「没听清，您贵姓」，
        # 两个机器人就此互相客套到挂机。
        try:
            if str(num) in _robot_exts():
                p = identity.get_person(self.engine.pid) or {}
                if not p.get("onboarded"):
                    _nm = _peer_names().get(str(num), "")
                    if _nm:
                        identity.upsert_person(self.engine.pid, {**p, "name": _nm,
                                                                 "onboarded": True,
                                                                 "kind": "agent"})
                        log("同事 %s 按熟人对待：%s" % (num, _nm))
                self.engine.state = "idle"
                self.engine.peer_agent = True
        except Exception as e:
            log("给同事建档失败：", e)
        log("来电号码 %s，身份 %s（%s）" % (num, self.engine.pid, self.engine.why))
        return self.engine

    def _on_status(self, text):
        """问"让你办的那事怎么样了"：翻账本如实说，别糊一句「我记下了」。"""
        q = text or ""
        tasks = []
        try:
            tasks = tasks_all()[-40:]
        except Exception as e:
            log("查待办失败：", e)
            return ""
        best, score = None, 0
        for t in tasks:
            tt = str(t.get("text") or "")
            if not tt:
                continue
            s = 0
            for i in range(len(tt) - 1):
                bg = tt[i:i + 2]
                if bg in q:
                    s += 1
            if s > score:
                best, score = t, s
        if not best or score < 2:
            # 「我让你查的快递呢」和「查一下快递到哪了」只重上一个词，两字切分常常不够；
            # 他名下只有一件没办完的，那就是这件，别硬说没翻到。
            mine = identity.digits_of(self.peer) or ""
            pend = [t for t in tasks if str(t.get("status")) == "pending"
                    and str(t.get("requester") or t.get("to") or "") == mine]
            if len(pend) == 1:
                best, score = pend[0], 2
        if not best or score < 2:
            return "我这儿没翻到这件，您再说一句让我办的是什么。"
        what = str(best.get("text") or "")[:24]
        st = str(best.get("status") or "")
        if st == "done":
            res = str(best.get("result") or "").strip()
            return ("您问的这件我办了：%s。" % (res[:60] if res else what))
        if st == "cancelled":
            return "这件撤了：%s。要重新办您说一声。" % what
        due = best.get("due_at")
        if due:
            return "记着呢，%s 到点：%s。" % (str(due)[5:16], what)
        return "记着呢，还没办完：%s。" % what

    def _on_callback(self, text):
        """约回电：落成一条 call 待办，到点由巡检线程打回去。

        以前这儿什么都没有，模型嘴上答应「半小时后打给您」，账上一件事都没记，
        到点自然什么也不会发生（2026-12-05 用户实测）。
        时间读不出来就反问，不猜。
        """
        num = identity.digits_of(self.peer) or ""
        if not num:
            return ""
        due, hint = due_or_default(text)
        if not due:
            log("回电没读出时间：%s" % (text or "")[:30])
            return "行，您说几点？我到点打过来。"
        t = add_task(text, source="call", requester=num,
                     extra={"to": num, "say": "喂，我是小丽，刚才您让我回个电话，您现在方便说吗？",
                            "kind": "callback"})
        self.new_tasks.append(t)
        log("回电已记：%s -> %s" % (t.get("id"), fmt_due(due)))
        return "好，%s给您打过来。" % due_speak(due)

    def _on_learn(self, text):
        """电话里说要学：落一条 source=learn 的待办，巡检线程会真的去学。"""
        try:
            num = identity.digits_of(self.peer) or ""
            t = add_task("学习：%s" % text, source="learn",
                         extra={"to": num, "say": ""}, requester=num)
            log("学习转待办：%s" % t.get("id"))
        except Exception as e:
            log("学习转待办失败：", e)

    def _on_skill_async(self, skill, text, result):
        """技能太慢，电话里已经说了「查完回电」。落成待办，由主 Agent 打回来。"""
        try:
            num = identity.digits_of(self.peer) or ""
            body = "回电 %s：%s" % (num, text)
            if result:
                body += " —— %s" % result
            t = add_task(body,
                         source="skill",
                         extra={"to": num, "skill": getattr(skill, "name", "") or "",
                                "say": result or ""},
                         requester=num)
            log("技能转待办：%s" % t.get("id"))
        except Exception as e:
            log("技能转待办失败：", e)

    def _save_rec(self):
        try:
            pcm = mix2way(bytes(self.port.rec), bytes(self.port.rec_tx))
            if len(pcm) < SR * 2:       # 不到 1 秒的当噪声
                return ""
            d = store.ensure("rec")
            name = "%s_%s.wav" % (store.local_now().strftime("%Y%m%d-%H%M%S"),
                                  identity.digits_of(self.peer) or "unknown")
            fp = os.path.join(d, name)
            with open(fp, "wb") as f:
                f.write(wav_bytes(pcm))
            log("原声存到", fp)
            return fp
        except Exception as e:
            log("存原声失败：", e)
            return ""

    def _finish_job(self, ci, rec):
        """通话结束就把结果写进任务台账，调用方靠这个拿回执。"""
        if not self.job_id:
            return
        try:
            BOT.last_call_at = time.time()
            secs = int(time.time() - self.connected_at) if self.connected_at else 0
            status = getattr(ci, "lastStatusCode", 0)
            hist = list(getattr(self.talker, "history", []) or []) if self.talker else []
            said = [h.get("content", "") for h in hist
                    if h.get("role") == "user" and h.get("content")]
            audio_url = ""
            if rec:
                try:
                    dst = store.ensure("jobs")
                    with open(rec, "rb") as fr:
                        body = fr.read()
                    with open(os.path.join(dst, "%s.wav" % self.job_id), "wb") as fw:
                        fw.write(body)
                    audio_url = "/jobs/%s/audio" % self.job_id
                except Exception as e:
                    log("搬录音失败：", e)
            # 只有 200 才算真通了。480/404 是对方根本没应答，媒体从头到尾没起来
            if status == 200 and self.connected_at:
                jobstore.mark_done(self.job_id, transcript="\n".join(said)[-2000:],
                                   audio_url=audio_url, duration=secs)
                # 接通不等于通知到：谁接的（人／自动播报／语音信箱）交给模型判
                try:
                    _turns = [("other" if h.get("role") == "user" else "me",
                               str(h.get("content") or "")) for h in hist]
                    _to = str((getattr(self, "brief", {}) or {}).get("num") or "")
                    _sp = str(getattr(self, "outbound_text", "") or "")
                    threading.Thread(target=_judge_answered,
                                     args=(self.job_id, _to, _turns, secs, _sp),
                                     daemon=True).start()
                except Exception as e:
                    log("判接待方失败：", e)
            else:
                if status in (403, 486, 603):
                    reason = "rejected"
                elif status in (404, 484):
                    reason = "bad_target"
                else:
                    reason = "no_answer"
                jobstore.mark_failed(self.job_id, reason)
                # 没接通不是这通就完了：记下来，问它自己要不要换个号再打
                try:
                    _to = str((getattr(self, "brief", {}) or {}).get("num") or "")
                    _txt = str(getattr(self, "outbound_text", "") or "")
                    if not _txt:
                        _txt = str((getattr(self, "brief", {}) or {}).get("why") or "")
                    _after_unreachable(_to, reason, _txt, self.job_id, secs)
                except Exception as e:
                    log("未接后续失败：", e)
        except Exception as e:
            log("任务收尾失败：", e)

    def onDtmfDigit(self, prm):
        try:
            d = str(getattr(prm, "digit", "") or "")
            log("按键：", d)
            if self.talker and d:
                self.talker.dtmf.put((d, time.time(), "rfc"))
        except Exception as e:
            log("收按键失败：", e)

    def onCallState(self, prm):
        ci = self.getInfo()
        log("呼叫状态：", ci.stateText, ci.lastStatusCode)
        # 早期媒体那会儿没开口（见 onCallMediaState），对方接了才轮到我们说话。
        if ci.state == pj.PJSIP_INV_STATE_CONFIRMED:
            self._arm_start()
        if ci.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            if self.talker:
                self.talker.stop()
            rec = self._save_rec()
            try:
                threading.Thread(target=_tune_audio,
                                 args=(dict(getattr(self.talker, "audio", {}) or {}),),
                                 daemon=True).start()
            except Exception as e:
                log("音量复盘没起来：%r" % e)
            ending = {}
            try:
                if self.engine:
                    ending = self.engine.closing_event() or {}
            except Exception as e:
                log("收尾失败：", e)
            # 回调：这通结束了，把结果推给登记过的人（没登记就什么都不发）
            try:
                _hist = list(getattr(self.talker, "history", []) or []) if self.talker else []
                d_hooks.emit("call.ended", {
                    "robot": VOICE_NAME,
                    "to": identity.digits_of(getattr(self.engine, "peer", "") or "") or "",
                    "call_id": self.job_id or "",
                    "reason": "对方挂断" if ci.lastStatusCode == 200 else "未接通",
                    "duration": int(time.time() - self.connected_at) if self.connected_at else 0,
                    "transcript": [{"who": "对方" if h.get("role") == "user" else VOICE_NAME,
                                    "text": str(h.get("content") or "")[:200]}
                                   for h in _hist[-12:] if h.get("content")],
                })
            except Exception as e:
                log("回调事件失败：", e)
            # 通话结束把这一段记下来回传：谁打的、聊了什么、我自己认领了什么
            try:
                hist = list(getattr(self.talker, "history", []) or []) if self.talker else []
                turns = [h.get("content", "") for h in hist if h.get("role") == "user"]
                report("call_end", {
                    "peer": ci.remoteUri if hasattr(ci, "remoteUri") else "",
                    "person": getattr(self.engine, "pid", None),
                    "status": ci.lastStatusCode,
                    "seconds": int(time.time() - self.connected_at) if self.connected_at else 0,
                    "user_said": turns[-6:],
                    "audio": rec,
                    "unfinished": ending,
                })
            except Exception as e:
                log("回传通话记录失败：", e)
            try:
                self._finish_job(ci, rec)
            except Exception as e:
                log("收尾任务失败：", e)
            # 挂了电话就把"我听成什么"发一条短信过去。发送本身在巡检线程里做，
            # 这里只排队，别把这通电话的收尾拖住。
            try:
                _open_confirms(self)
            except Exception as e:
                log("排回执失败：", e)
            try:
                self.port.deletePort()
            except Exception:
                pass
            # 上面哪一步出错都不能把这通留在账上，否则 /status 永远 busy
            for k, v in list(BOT.calls.items()):
                if v is self:
                    BOT.calls.pop(k, None)

    def _hangup_watch(self):
        """说完了就挂，来电话也管。

        外呼那条路有自己的 watch()；电话打进来的没有，于是「请求挂断」只是举手，
        没人真发 BYE——对方那头就一直占着线，/status 也一直显示忙。
        """
        while True:
            time.sleep(0.4)
            try:
                if self.talker and getattr(self.talker, "hangup_requested", False):
                    log("按对话结束主动挂断（来电话兜底）")
                    try:
                        self.hangup(pj.CallOpParam())
                    except Exception as e:
                        log("挂断失败：", e)
                    return
                if self.getInfo().state == pj.PJSIP_INV_STATE_DISCONNECTED:
                    return
            except Exception:
                return

    def onCallMediaState(self, prm):
        ci = self.getInfo()
        for mi in ci.media:
            if mi.type == pj.PJMEDIA_TYPE_AUDIO and mi.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                am = self.getAudioMedia(mi.index)
                self.port.startTransmit(am)   # 我们 -> 对方
                am.startTransmit(self.port)   # 对方 -> 我们
                log("音频已接通（媒体 %d）" % mi.index)
                self._media_ready = True
                # 外呼时 183 带早期媒体也会走到这里：那会儿对方手机还在响，
                # 现在就开播等于对着铃音念，人一接起来只听到后半截、前面全丢。
                # 所以外呼一律等 CONFIRMED（对方真接了）再开口。
                if self.outbound_text and ci.state != pj.PJSIP_INV_STATE_CONFIRMED:
                    log("媒体已就绪（%s），等对方接起来再播" % ci.stateText)
                    break
                self._start_talker()
                break

    def _arm_start(self):
        """接通了就开始说话。媒体通道可能比 CONFIRMED 晚到几毫秒到几秒，
        所以这里等一会儿再开，别因为时序错过整通电话。"""
        def go():
            for _ in range(50):          # 最多等 5 秒
                if self.talker is not None:
                    return
                if getattr(self, "_media_ready", False):
                    try:
                        self._start_talker()
                    except Exception as e:
                        log("接通后开口失败：", e)
                    return
                time.sleep(0.1)
            log("接通 5 秒还没媒体通道，这通先不说话")
        threading.Thread(target=go, daemon=True).start()

    def _start_talker(self):
        """开口说话：建引擎、起对话线程。幂等——重复调用不会说两遍。"""
        if self.talker is not None:
            return
        if self.engine is None:
            self._mk_engine()
        # greet 必须传：Talker.run 只在这个字段为真时才会去要开场白。
        # 一直传 None 的后果是「接通了但一句话不说」——外呼的播报、来电的
        # 「您好，我是小丽」全都不会出现，对方听到的是一片静音。
        # 机器人互打的被叫方例外：run() 里判到对面是机器人会把它清空。
        self.talker = Talker(self.port, greet=(self.outbound_text or "auto"),
                             engine=self.engine)
        self.talker.call = self
        if self.keys_spec:
            self.talker.on_key = self._on_key
        if self.phase:
            # 2026-12-24 新流程：先语音播报（可被打断、可对话），静候 wait 秒
            # 没人说话也没按键，才进按键态念菜单催确认
            self.talker.set_menu_wait(
                prompt=str(self.phase.get("prompt") or self.outbound_text or ""),
                spec=self.keys_spec or {},
                on_digit=self._on_key,
                on_timeout=self._key_timeout,
                replay=str(self.phase.get("replay") or "9"),
                timeout=float(self.phase.get("timeout") or 8.0),
                max_replay=int(self.phase.get("max_replay") if
                               self.phase.get("max_replay") is not None else 1),
                wait=float(self.phase.get("wait") or MENU_WAIT_SEC))
            log("这通带确认菜单：先语音播报，无响应再进按键态")
        self.talker.peer = self.peer
        self.talker.outbound_text = self.outbound_text or ""
        try:
            if identity.digits_of(self.peer) in share._peers():
                # 机器人之间正常对话：不预设「听完就挂」，也不限他们说几句。
                # 只留一根保险丝——单向通报仍然走 announce（外部显式设置的才走）。
                log("同事 %s 来电，正常对话（不预设挂断）" % self.peer)
        except Exception as e:
            log("同事判定出错：", e)
        log("接通，开始对话（%s）" % (self.outbound_text[:20] if self.outbound_text else "来电"))
        self.talker.start()
        if self.bot_menu and "".join(self.bot_menu) :
            self._auto_press_menu()
        if not getattr(self, "_closer_on", False):
            self._closer_on = True
            threading.Thread(target=self._hangup_watch, daemon=True).start()
        self.connected_at = time.time()
        if self.job_id:
            try:
                jobstore.mark_talking(self.job_id)
            except Exception as e:
                log("推进任务状态失败：", e)


def _sms_reply(to, text):
    """回短信。走自己的账号 + digest，失败只记日志，不打扰通话。"""
    try:
        sent, code, _note = _sms_out(to, text, why="call")
        log("回短信 %s：%s -> %s"
            % (to, text[:30], "没发（%s）" % code if not sent else (code or "无响应")))
    except Exception as e:
        log("回短信失败：", e)


# ---------- SIP 注册自愈 ----------
# 2026-12-20：小丽的进程被 docker 拉起后重新 REGISTER，PBX 回 403（旧绑定还占着，
# 一号一终端），pjsua 收到 403 就不再重试 → 只能外呼、接不到来电。
# 这里让它自己清旧绑定再重注册，不成就退避重试直到 OK 200；另起看门狗兜底。
_PUB_IP = ""
_reg_heal_state = {"busy": False}
_reg_heal_mu = threading.Lock()


def _sip_reg_target():
    host = (REGISTRAR or DOMAIN or "").strip()
    if not host:
        return None, 5060
    if ":" in host:
        h, p = host.rsplit(":", 1)
        try:
            return h, int(p)
        except Exception:
            return h, 5060
    return host, 5060


def _sip_md5(s):
    import hashlib
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _sip_digest_hdr(chal, method, uri):
    try:
        realm = re.search(r'realm="([^"]+)"', chal).group(1)
        nonce = re.search(r'nonce="([^"]+)"', chal).group(1)
        ha1 = _sip_md5("%s:%s:%s" % (EXT, realm, PASS))
        ha2 = _sip_md5("%s:%s" % (method, uri))
        if "qop" in chal:
            resp = _sip_md5("%s:%s:%s:%s:%s:%s" % (ha1, nonce, "00000001", "regheal", "auth", ha2))
            return ('Authorization: Digest username="%s", realm="%s", nonce="%s", uri="%s", '
                    'response="%s", algorithm=MD5, cnonce="regheal", qop=auth, nc=00000001'
                    % (EXT, realm, nonce, uri, resp))
        resp = _sip_md5("%s:%s:%s" % (ha1, nonce, ha2))
        return ('Authorization: Digest username="%s", realm="%s", nonce="%s", uri="%s", '
                'response="%s", algorithm=MD5' % (EXT, realm, nonce, uri, resp))
    except Exception:
        return ""


def _sip_register_raw(contact, expires, timeout=4.0):
    """裸发一条 REGISTER（401 就带 digest 再发一次），返回 (code, 首行)。"""
    host, port = _sip_reg_target()
    if not host:
        return 0, "no registrar"
    try:
        ip = socket.gethostbyname(host)
    except Exception as e:
        return 0, "resolve:%s" % e
    uri = "sip:%s:%d" % (host, port)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("0.0.0.0", 0))
    except Exception as e:
        sock.close()
        return 0, "bind:%s" % e
    local = sock.getsockname()[1]

    def pkt(cseq, auth=""):
        L = ["REGISTER %s SIP/2.0" % uri,
             "Via: SIP/2.0/UDP 0.0.0.0:%d;rport;branch=z9hG4bKr%d" % (
                 local, (int(time.time() * 1000) % 1000000000) + cseq),
             "Max-Forwards: 70",
             "From: <sip:%s@%s>;tag=rh%d" % (EXT, DOMAIN, int(time.time())),
             "To: <sip:%s@%s>" % (EXT, DOMAIN),
             "Call-ID: regheal-%s-%d@%s" % (EXT, int(time.time()), DOMAIN),
             "CSeq: %d REGISTER" % cseq,
             contact,
             "Expires: %d" % expires,
             "User-Agent: sipbot-regheal"]
        if auth:
            L.append(auth)
        L += ["Content-Length: 0", "", ""]
        return "\r\n".join(L).encode()

    def recv_sip():
        sock.settimeout(timeout)
        while True:
            data = sock.recv(4096).decode("utf-8", "replace")
            head = data.split("\r\n", 1)[0].strip()
            if head.startswith("SIP/2.0"):
                return head, data

    try:
        sock.sendto(pkt(1), (ip, port))
        try:
            head, data = recv_sip()
        except socket.timeout:
            return 0, "timeout"
        try:
            code = int(head.split()[1])
        except Exception:
            return 0, head
        if code == 401:
            auth = _sip_digest_hdr(data, "REGISTER", uri)
            if not auth:
                return code, head
            sock.sendto(pkt(2, auth), (ip, port))
            try:
                head2, _ = recv_sip()
            except socket.timeout:
                return 0, "timeout2"
            try:
                return int(head2.split()[1]), head2
            except Exception:
                return 0, head2
        return code, head
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _sip_clear_old_reg():
    """清 PBX 上本分机的旧注册绑定：先 Contact:* 全清，没清掉再点名清 FS 记的那条 ;ob。"""
    global _PUB_IP
    if not _PUB_IP:
        try:
            _PUB_IP = resolve_public_ip() or ""
        except Exception:
            pass
    out = []
    for line in ("Contact: *",
                 ("Contact: <sip:%s@%s:9518;ob>;expires=0" % (EXT, _PUB_IP)) if _PUB_IP else ""):
        if not line:
            continue
        code, head = _sip_register_raw(line, 0)
        out.append("%s->%s" % ("all" if line == "Contact: *" else "ob", code or head))
        if code == 200 and line == "Contact: *":
            break
    return " ".join(out) or "none"


def _reg_heal_kick(why, delay=0.0):
    """注册失败了：起一个后台自愈线程（同一时间只跑一个）。"""
    with _reg_heal_mu:
        if _reg_heal_state.get("busy"):
            return
        _reg_heal_state["busy"] = True

    def _go():
        try:
            if delay:
                time.sleep(delay)
            try:
                if getattr(BOT, "ep", None):
                    BOT.ep.libRegisterThread("regheal")
            except Exception:
                pass
            log("注册自愈开始：%s" % why)
            waits = (5, 15, 30, 60, 120, 300)
            i = 0
            while True:
                i += 1
                acc = getattr(BOT, "acc", None)
                try:
                    info = acc.getInfo() if acc else None
                    if info and info.regStatus == 200 and info.regIsActive:
                        log("注册自愈：已经 OK 200，收工")
                        return
                except Exception:
                    pass
                try:
                    clr = _sip_clear_old_reg()
                except Exception as e:
                    clr = "出错:%s" % str(e)[:60]
                try:
                    if acc:
                        acc.setRegistration(True)
                        kick = "已触发重注册"
                    else:
                        kick = "还没账号"
                except Exception as e:
                    kick = "重注册出错:%s" % str(e)[:60]
                log("注册自愈第 %d 轮：清旧绑定 %s；%s" % (i, clr, kick))
                ok = False
                for _ in range(10):
                    time.sleep(1)
                    try:
                        info = acc.getInfo() if acc else None
                        if info and info.regStatus == 200 and info.regIsActive:
                            ok = True
                            break
                    except Exception:
                        pass
                if ok:
                    log("注册自愈成功：第 %d 轮恢复 OK 200" % i)
                    try:
                        report("reg_healed", {"ext": EXT, "why": why, "round": i})
                    except Exception:
                        pass
                    return
                time.sleep(waits[min(i - 1, len(waits) - 1)])
        except Exception as e:
            log("注册自愈线程出错：%r" % e)
        finally:
            with _reg_heal_mu:
                _reg_heal_state["busy"] = False

    threading.Thread(target=_go, name="reg-heal", daemon=True).start()


def _reg_watch_loop():
    """注册看门狗：每 60 秒看一眼，注册不在 OK 200 就叫自愈。"""
    time.sleep(30)
    while True:
        try:
            acc = getattr(BOT, "acc", None)
            info = acc.getInfo() if acc else None
            if info is not None and (info.regStatus != 200 or not info.regIsActive):
                _reg_heal_kick("看门狗：%s %s" % (info.regStatus, info.regStatusText))
        except Exception as e:
            log("注册看门狗出错：", e)
        time.sleep(60)


class BotAccount(pj.Account):
    def __init__(self, bot):
        pj.Account.__init__(self)
        self.bot = bot

    def onRegState(self, prm):
        ai = self.getInfo()
        log("注册状态：", ai.regStatusText, ai.regStatus)
        try:
            if int(ai.regStatus) >= 400:
                _reg_heal_kick("注册失败 %s %s" % (ai.regStatus, ai.regStatusText), delay=2.0)
        except Exception as e:
            log("排注册自愈失败：", e)

    def _on_rcs(self, num, body):
        """取回附件。取不到就说取不到，绝不假装看见了。"""
        def tell(t):
            try:
                sipmsg.send_text(num, t)
                smsstore.add(SMS_DB, EXT, "out", peer=num, ctype="text/plain", body=t)
            except Exception as e:
                log("回附件消息失败：", e)

        info = rcs.parse(body)
        if not info:
            tell("这个附件我没认出来，您用文字说一句吧。")
            return
        kind = rcs.kind_of(info)
        log("附件：%s %s %s 字节" % (info.get("name"), kind, info.get("size")))
        if kind == "other":
            tell("发来的东西我这儿打不开，您直接说内容吧。")
            return

        raw, why = rcs.fetch(info["url"])
        if not raw:
            tell("附件没能取下来（%s），您重发一次或者用文字说。" % why)
            return

        if kind == "audio":
            wav, why = rcs.to_wav(raw)
            if not wav:
                tell("语音收到了，可解不开（%s）。" % why)
                return
            txt = vc.transcribe(wav)
            if not txt:
                tell("语音听不清，您再说一遍？")
                return
            # 不再回"我听到的是…对吗"这种反问：用户明确说多余。
            # 收到就认，回一句"收到，XXX"；这条语音本身仍照常落库、进档案，
            # 后面说的「对/是」也不会再被当成对转写的确认。
            _SMS_PENDING.pop(num, None)
            pid, _why = identity.resolve(num)
            _remember(num, txt, "voice", pid=pid)
            if pid:
                identity.add_entry(pid, "event", "voice", txt[:200],
                                   source="rcs:%s" % num)
            smsstore.add(SMS_DB, EXT, "in", peer=num, ctype="audio/voice",
                         body=txt[:4000], nbytes=len(txt.encode("utf-8")))
            log("语音消息：", txt[:40])
            # 怎么回不写死：交给跟文字短信同一套模型回复去发挥。
            # 一句确认、接着办事、反问细节都行，只要不是模板。
            self._sms_answer(num, txt, "text/plain", voice=True)
            return

        p = rcs.save(raw, info.get("name"), "inbox")
        log("图片存到", p)
        # 视觉模型是可插拔的：data/vision_cfg.json 里 url/model 填了才启用。
        # 没配就走下面那句老实话——看不了就看不了，绝不假装看过。
        if vision.available():
            # 模型自己会看图：把图原样递过去，别再我先写一份"我看到的"——
            # 那样它拿到的是一份汇报，真机上就回过"好的，明白了""好的，收到"。
            mm = image_message(p)
            if mm:
                pid, _why = identity.resolve(num)
                if pid:
                    identity.add_entry(pid, "event", "image", "（收到一张图片）",
                                       source="rcs:%s" % num)
                self._sms_answer(num, mm, "text/plain")
                return
            d = vision.describe(
                p)
            if d:
                log("看图：", d[:60])
                pid, _why = identity.resolve(num)
                if pid:
                    identity.add_entry(pid, "event", "image", d[:300],
                                       source="rcs:%s" % num)
                # 看没看见由模型说，看到之后怎么办也交给同一个脑子：
                # 它可以直接回一句、可以记账、可以回电话，不写死。
                self._sms_answer(num, image_body(d), "text/plain")
                return
            tell("图收到了，可我没看清。您用一句话说说图里是什么？")
            return
        tell("图我收到了。看图这本事还没接上，您先说一句图里是什么，我照着办。")

    def _sms_answer(self, num, body, ctype, voice=False):
        """在独立线程里跑，别把 pjsua 的回调线程堵住。"""
        try:
            if not num:
                return
            if isinstance(body, str) and _sms_binary(body, ctype):
                reply = ("图我收到了，但短信这条道只把开头几个字节送过来，看不全。"
                         "你拿文字说一句图里是啥，或者从电脑上传给我。")
            else:
                reply = sms_answer_text(num, body, voice=voice)
            if not reply:
                return
            sent, code, _note = _sms_out(num, reply, why="reply")
            if not sent:
                return
            log("回短信 %s：%s -> %s" % (num, reply[:40], code or "无响应"))
            _remember(num, reply, "sms", direction="out")
        except Exception as e:
            log("短信回复出错：", e)

    def onInstantMessage(self, prm):
        """收短信（SIP MESSAGE）：落库、认人、留档案，再让模型回一句人话。"""
        try:
            frm = prm.fromUri or ""
            num = identity.digits_of(frm)
            body = prm.msgBody or ""
            # 同一条消息重发两遍是常事（真机日志里一模一样的收了两条），
            # 不挡的话会回两条短信、调两遍模型。
            try:
                _k = (num, hash(body[:400]))
                _now = time.time()
                if _now - _SMS_SEEN.get(_k, 0) < float(behave.get("sms_dedupe_sec")):
                    log("重复消息，忽略：", num)
                    return
                _SMS_SEEN[_k] = _now
                for _kk in [x for x in _SMS_SEEN if _now - _SMS_SEEN[x] > 600]:
                    _SMS_SEEN.pop(_kk, None)
            except Exception:
                pass
            ctype = (prm.contentType or "").strip()
            binary = _sms_binary(body, ctype)
            receipt = _sms_is_receipt(ctype, body)
            if share.is_share(body):
                # 同事寄来的技能分片：不进闲聊、不进模型、不落普通短信表
                log("收到技能分片", num, body[:28])
                def _acc(num=num, body=body):
                    try:
                        say = share.accept(body, num)
                        if say:
                            code, _ = sipmsg.send_text(num, say)
                            smsstore.add(SMS_DB, EXT, "out", peer=num,
                                         ctype="text/plain", body=say, status=code or "")
                            log("技能回执 %s：%s -> %s" % (num, say[:30], code or "无响应"))
                    except Exception as e:
                        log("收技能分片出错：", e)
                threading.Thread(target=_acc, daemon=True).start()
                return
            if receipt:
                # 送达回执 / 正在输入这类协议消息，进来就扔：不落库、不回、不进上下文
                log("丢弃回执：", num, ctype)
                return
            if rcs.is_rcs(ctype, body):
                # 语音条和图片走这条：SIP 里只有一个 XML，真文件在链接后面
                log("收到文件传输消息", num, ctype)
                smsstore.add(SMS_DB, EXT, "in", peer=num, from_uri=frm, ctype=ctype,
                             body=body[:2000], nbytes=len(body.encode("utf-8")))
                threading.Thread(target=self._on_rcs, args=(num, body),
                                 daemon=True).start()
                return
            log("收到短信", num, ctype, ("<二进制 %d 字节>" % len(body)) if binary else body[:60])
            raw = body.encode("utf-8", "surrogateescape") if binary else None
            smsstore.add(SMS_DB, EXT, "in", peer=num, from_uri=frm, ctype=ctype,
                         body=("" if binary else body[:4000]), media=raw,
                         nbytes=len(raw) if binary else len(body.encode("utf-8")))
            if body and not binary:
                # 上一句是语音转的，等在确认。说「对」才把它当真的内容往下走
                pend = _SMS_PENDING.pop(num, "")
                if pend and re.match(r"^(对|是|嗯|没错|可以|确认|就这样|正确)", body.strip()):
                    log("语音转写已确认：", pend[:30])
                    body = pend
            if body and not binary and _sms_dup(num, body):
                log("同一条消息重复投递，跳过：", num, body[:30])
                return
            if body and not binary:
                pid, _why = identity.resolve(num)
                if pid:
                    identity.add_entry(pid, "event", "sms", body[:200], source="sms:%s" % num)
                _remember(num, body, "sms", pid=pid)
            if num in BOT_EXTS:
                # 机器人之间只留痕，不自动回，避免两边把"消息有点密"来回滚成死循环
                log("机器人之间不发短信，只留痕：", num, body[:30])
                return
            if body and not binary:
                try:
                    if _confirm_reply(num, body):
                        return
                except Exception as e:
                    log("回执处理出错：", e)
            threading.Thread(target=self._sms_answer, args=(num, body, ctype),
                             daemon=True).start()
        except Exception as e:
            log("短信处理出错：", e)

    def onIncomingCall(self, prm):
        log("来电：", prm.callId)
        # 手上已经有一通就不接第二通（回 486 忙）：
        # 2026-12-13 实测，1005 还在跟 1004 聊的时候第二通打进来，两个 talker 抢
        # 同一个媒体口——旧的挂不掉、两边的话串在一起、/status 一直 busy。
        try:
            _busy = any(
                c.getInfo().state != pj.PJSIP_INV_STATE_DISCONNECTED
                for c in list(self.bot.calls.values()))
        except Exception:
            _busy = False
        if _busy:
            log("正在通话中，第二通回 486 忙")
            try:
                _c = pj.Call(self, prm.callId)
                _op = pj.CallOpParam()
                _op.statusCode = 486
                _c.answer(_op)
            except Exception as e:
                log("回 486 失败：", e)
            return
        call = BotCall(self, prm.callId)
        # 对面机器人是不是发了按键菜单：只在 INVITE 头里认，别拿声音猜。
        try:
            raw = str(getattr(prm.rdata, "wholeMsg", "") or "")
            m = re.search(r"(?im)^\s*x-voice-menu\s*:\s*([0-9*#, ]+)\s*$", raw)
            if m:
                call.bot_menu = "".join(ch for ch in m.group(1) if not ch.isspace())
                log("对面发了按键菜单：%s" % call.bot_menu)
        except Exception as e:
            log("读菜单头失败：", e)
        op = pj.CallOpParam()
        op.statusCode = 200
        op.opt.audioCount = 1
        op.opt.videoCount = 0
        call.answer(op)
        self.bot.calls[prm.callId] = call


class Bot:
    def __init__(self):
        self.ep = None
        self.acc = None
        self.calls = {}
        self.lock = threading.Lock()
        self.jobs = queue.Queue()
        self.last_call_at = 0

    def start(self):
        ep = pj.Endpoint()
        ep.libCreate()
        cfg = pj.EpConfig()
        lvl = int(os.environ.get("SIP_LOG_LEVEL", "3"))
        cfg.logConfig.level = lvl
        cfg.logConfig.consoleLevel = lvl
        cfg.uaConfig.maxCalls = 4
        cfg.uaConfig.threadCnt = 2
        # RTP 端口段必须赶在 libInit 之前定，晚了就改不动了。
        # 只写在 account 的 mediaConfig 上不生效：两个实例都会退回 pjsua 默认的
        # 4000 段，后起的那个 bind 失败——电话能接起来，但一点声音都没有。
        # pjsua2 各版本这层名字不一样：2.16 叫 medConfig，老绑定叫 mediaConfig。
        # 只认一个，换个基础镜像就整台起不来——两个都试，起得来比叫得对重要。
        for _attr in ("mediaConfig", "medConfig"):
            _o = getattr(cfg, _attr, None)
            _tc = getattr(_o, "transportConfig", None) if _o is not None else None
            if _tc is not None:
                _tc.portRange = RTP_START
                _tc.portRangeSize = RTP_COUNT
                break
        cfg.medConfig.noVad = True
        cfg.medConfig.clockRate = SR
        cfg.medConfig.sndClockRate = SR
        cfg.medConfig.channelCount = 1
        # 免提时播报会从扬声器出来又被麦克风收回去，VAD 再当成人说话，
        # 就变成它跟自己聊、还永远挂不断。200ms 尾长覆盖话机/手机的这圈回声。
        cfg.medConfig.ecTailLen = 200
        ep.libInit(cfg)

        tcfg = pj.TransportConfig()
        tcfg.port = SIP_PORT
        pub = resolve_public_ip()
        global _PUB_IP
        if pub:
            _PUB_IP = pub
            # 让 Contact / SDP 里出现公网地址（pjsua2 的 TransportConfig.publicAddress）
            try:
                tcfg.publicAddress = pub
                log("公网地址通告：", pub)
            except Exception as e:
                log("设置 publicAddress 失败（升 pjsip?）：", e)
        ep.transportCreate(pj.PJSIP_TRANSPORT_UDP, tcfg)
        ep.libStart()
        ep.audDevManager().setNullDev()

        # 电话场景只用 8k 的 G.711，48k 的 opus/G722 一开就白白多一层重采样
        try:
            for c in ep.codecEnum2():
                keep = c.codecId.startswith("PCMU/8000") or c.codecId.startswith("PCMA/8000")
                opus = c.codecId.startswith("opus/48000")
                ep.codecSetPriority(c.codecId, 255 if keep else (254 if opus else 0))
            log("编解码：", ", ".join("%s=%d" % (c.codecId, c.priority) for c in ep.codecEnum2()))
        except Exception as e:
            log("设置编解码优先级失败：", e)

        acfg = pj.AccountConfig()
        acfg.idUri = "sip:%s@%s" % (EXT, DOMAIN)
        reg_host = REGISTRAR or DOMAIN
        reg_uri = reg_host if ":" in reg_host else "%s:5060" % reg_host
        acfg.regConfig.registrarUri = "sip:%s" % reg_uri
        acfg.sipConfig.authCreds.append(pj.AuthCredInfo("digest", "*", EXT, 0, PASS))
        for _attr in ("mediaTransportConfig", "mediaConfig"):
            _o = getattr(acfg, _attr, None)
            _tc = _o if _attr == "mediaTransportConfig" else getattr(_o, "transportConfig", None)
            if _tc is not None:
                try:
                    # 关键：只写 portRange 不顶用。port=0 时 pjsua 认为"随便挑"，
                    # 实测直接落到默认 4004/4010 那一段。起始端口也得写。
                    _tc.port = RTP_START
                    for _k, _v in (("portRange", RTP_COUNT), ("portRangeSize", RTP_COUNT)):
                        try:
                            setattr(_tc, _k, _v)
                        except Exception:
                            pass
                    log("RTP 端口段：%d-%d（%s）" % (RTP_START, RTP_START + RTP_COUNT - 1, _attr))
                    break
                except Exception as e:
                    log("设置 RTP 段失败（%s）：%s" % (_attr, e))
        acfg.mediaConfig.srtpUse = pj.PJMEDIA_SRTP_DISABLED
        acc = BotAccount(self)
        acc.create(acfg)
        self.ep = ep
        self.acc = acc

        # 机器人在同一台机器上互打，得有一个 Contact 写死本机地址的账号。
        # 主账号为了穿 NAT 会把 Contact 改写成 100.x:随机端口（ob），
        # 对方回的 ACK 就永远到不了——主叫侧 CONFIRMED，被叫侧 32 秒后 408，
        # 一通电话两本账。这个账号只拿来互相打，不注册、不走公网。
        self.peer_acc = None
        try:
            if bool(behave.get("peer_local")):
                _local = "127.0.0.1:%s" % os.environ.get("SIP_PORT", "5070")
                acfg2 = pj.AccountConfig()
                acfg2.idUri = "sip:%s@%s" % (EXT, _local)
                acfg2.regConfig.registrarUri = ""
                acfg2.regConfig.registerOnAdd = False
                acfg2.sipConfig.contactForced = "sip:%s@%s" % (EXT, _local)
                acfg2.natConfig.contactRewriteUse = 0
                acfg2.natConfig.viaRewriteUse = 0
                try:
                    acfg2.mediaConfig.srtpUse = pj.PJMEDIA_SRTP_DISABLED
                except Exception:
                    pass
                _peer = BotAccount(self)
                _peer.create(acfg2)
                self.peer_acc = _peer
                log("互打账号就绪：", acfg2.idUri)
        except Exception as e:
            log("建互打账号失败（不影响正常通话）：", e)
        # 达令：把主人号码和初始码对上（可选，靠环境变量）
        try:
            owner = identity.seed_from_env()
            if owner:
                d_auth.set_from_env(owner)
                log("档案就绪，主人 =", owner)
        except Exception as e:
            log("初始化档案失败：", e)
        # 外呼由专门的线程干：pjsua 的接口不能随便在 HTTP 线程里直接调
        threading.Thread(target=self._worker, daemon=True).start()
        # 请示到点没批的，按最保守的默认动作处理，并明确回报
        threading.Thread(target=self._org_loop, daemon=True).start()
        # 等待用的口播先合成好：等真要用时再 TTS 就晚了
        threading.Thread(target=self._prewarm_hold, daemon=True).start()
        log("已启动，SIP 监听 %d，账号 %s@%s" % (SIP_PORT, EXT, DOMAIN))

    def _prewarm_hold(self):
        """把"我查一下，稍等"提前合成进内存，等到 6 秒也没出结果时直接播。

        顺带把 ASR 也预热一遍：whisper-cli 是独立进程，每通电话第一次调用要现读模型，
        冷启实测能吃掉十几秒，对方就听到一大段空白。拿一秒静音先跑一趟，把路踩热。
        """
        # TTS 兜底提示音：趁着刚起来 TTS 肯定是通的，提前合成好存盘
        # （<data>/tts_fallback/，镜像里不带音频）。单独开线程，别耽误下面
        try:
            threading.Thread(target=ttsfallback.ensure,
                             args=(VOICE_NAME, DATA_DIR), daemon=True).start()
        except Exception as e:
            log("预热 TTS 兜底音失败：", e)
        try:
            if hold.PROMPT_AT <= 0 or not hold.PROMPT_TEXT:
                return
            hold.table()
            wav = vc.synthesize(hold.PROMPT_TEXT, rate=SR)
            if wav:
                pcm, _ = vc.pcm_of_wav(wav)
                hold.PROMPT_PCM = pcm
                log("等待口播已预热：%s（%d 字节）" % (hold.PROMPT_TEXT, len(pcm)))
        except Exception as e:
            log("预热等待口播失败：", e)
        try:
            t0 = time.time()
            vc.transcribe(_silence_wav(1.0))
            log("ASR 已预热：%0.1fs" % (time.time() - t0))
        except Exception as e:
            log("预热 ASR 失败：", e)

    def _groom_maybe(self):
        """闲下来才自省：一天最多一次，没电话、没待办在等着才做。"""
        try:
            if BOT.calls or not BOT.jobs.empty():
                return
            mark = store.read_json("groom_day.json", {}) or {}
            today = time.strftime("%Y-%m-%d")
            if mark.get("day") == today:
                return
            _h = int(time.strftime("%H"))
            if _h < 9 or _h > 21:
                return
            res = d_groom.run(MEM_DB, "p_1001",
                              ask=lambda m, sy: llm_chat(m, sy, timeout=20, max_tokens=400))
            store.write_json("groom_day.json", {"day": today, "at": store.now_str(),
                                                "demote": len(res.get("demote") or []),
                                                "discard": len(res.get("discard") or [])})
            try:
                _tg = _tasks_groom()
                if _tg.get("merged"):
                    log("待办自净：看 %d 条，并掉 %d 条"
                        % (_tg.get("checked") or 0, len(_tg["merged"])))
            except Exception as e:
                log("待办自净出错：", e)
            try:
                rec_groom()
            except Exception as e:
                log("录音自净出错：", e)
            if res.get("demote") or res.get("discard"):
                log("记忆自净：看 %d 条，降级 %d，丢弃 %d"
                    % (res.get("checked") or 0, len(res.get("demote") or []),
                       len(res.get("discard") or [])))
        except Exception as e:
            log("记忆自净出错：", e)

    def _org_loop(self):
        _ticks = 0
        while True:
            _ticks += 1
            if _ticks % 10 == 1:            # 十分钟看一次"闲不闲"
                self._groom_maybe()
            try:
                for r in org.sweep():
                    report("approval_expired", {
                        "approval": r.get("id"), "ticket": r.get("ticket_id"),
                        "applied": r.get("applied_default"),
                        "reason": "到点没等到上级回话，按默认动作处理"})
                    log("请示超时，按默认处理：", r.get("id"), r.get("applied_default"))
            except Exception as e:
                log("审批巡检出错：", e)
            time.sleep(60)

    def _worker(self):
        try:
            self.ep.libRegisterThread("caller")
        except Exception:
            pass
        while True:
            _item = self.jobs.get()
            to, text, job_id = _item[:3]
            keys, callback = (_item[3], _item[4]) if len(_item) > 3 else (None, "")
            phase = _item[5] if len(_item) > 5 else None
            try:
                self._call_out(to, text, job_id, keys, callback, phase)
            except Exception as e:
                log("外呼失败：", e)
                try:
                    jobstore.mark_failed(job_id, "error")
                except Exception:
                    pass

    def call_out(self, to, text, priority="normal", job_id=None, keys=None, callback=None,
                 phase=None):
        # 拨之前先看能不能打：免打扰、日上限。不能打就排队，不硬打。
        num = identity.digits_of(to)
        _ = priority
        # 机器人之间互打不受免打扰约束：那头是机器，不会吵到人。
        # 免打扰是对人定的规矩，别套在自己人身上（用户 2026-12-04 明确指出）。
        if str(num) in _robot_exts():
            log("机器人互打 %s，不看免打扰" % to)
            log("外呼参数：%s keys=%s cb=%s" % (to, list((keys or {}).keys()) or "无", bool(callback)))
            self.jobs.put((to, text, job_id, keys, callback, phase))
            return {"queued": False}
        pid, _why = identity.resolve(num)
        if pid:
            # 免打扰不再拦任何人交代的事（主人自己定的时辰优先）。
            # 打得多不多也不由代码定：一小时超过三通就把这件事摆给他自己掂量
            # （2026-12-06 用户：上限也交给 AI 判断，别写死）。
            try:
                n = policy.count_in(pid, 3600)
            except Exception:
                n = 0
            if n >= 8:                      # 保险丝，不是判断：防它自己抽风连拨
                policy.enqueue(pid, "", time.time() + 10 * 60, "一小时八通，先停")
                log("一小时第 %d 通，保险丝先停一下" % (n + 1))
                return {"queued": True, "reason": "这一小时打得太多，我先停一刻钟"}
            if n >= 3:
                verdict = _density_verdict(to, text, n)
                if verdict is False:
                    policy.enqueue(pid, "", time.time() + 10 * 60, "打得太密，自己缓一缓")
                    report("call_deferred", {"to": to, "person": pid, "reason": "density"})
                    log("这通先不打：一小时第 %d 通，我自己觉得该等等" % (n + 1))
                    return {"queued": True, "reason": "这一小时打得有点密，我等一会儿再打"}
            policy.bump_attempts(pid)
        log("外呼参数：%s keys=%s cb=%s" % (to, list((keys or {}).keys()) or "无", bool(callback)))
        self.jobs.put((to, text, job_id, keys, callback, phase))
        return {"queued": False}

    def _call_out(self, to, text, job_id=None, keys=None, callback=None, phase=None):
        prm = pj.CallOpParam(True)
        prm.opt.audioCount = 1
        prm.opt.videoCount = 0
        _acc = self.acc
        try:
            if str(identity.digits_of(to)) in _robot_exts() and getattr(self, "peer_acc", None):
                _acc = self.peer_acc
        except Exception:
            _acc = self.acc
        _b = {}
        try:
            _b = build_brief(to, text=text, job_id=job_id)
            _o = str(_b.get("opening") or "")
            if _o and phase:
                # 按键菜单的一通：开场白由菜单拼，不能被备课的开口话顶掉，
                # 否则播报里少了"按几"，人按了没人接
                log("这一通带按键菜单，备课开场不覆盖播报")
            elif _o:
                log("开场按备课改：%s" % _o)
                text = _o
        except Exception as e:
            log("外呼备课失败：", e)
        try:
            if job_id:
                jobstore.mark_spoken(job_id, text)
        except Exception as e:
            log("记播报原文失败：", e)
        call = BotCall(_acc, outbound_text=text, job_id=job_id, brief=_b,
                       keys=keys, callback=callback, phase=phase)
        self.calls[id(call)] = call
        log("外呼 %s，播报：%s" % (to, text))
        # 对面是机器人又带菜单：键位挂 SIP 头过去，它不必靠听辨我们的 TTS。
        try:
            if phase and str(identity.digits_of(to)) in _robot_exts():
                digits = "".join(str(k) for k in sorted(keys or {}) if str(k) in "0123456789*#")
                if digits:
                    _h = pj.SipHeader()
                    _h.hName = "X-Voice-Menu"
                    _h.hValue = digits
                    prm.txOption.headers.append(_h)
                    log("菜单键位随 INVITE 发出：%s" % digits)
        except Exception as e:
            log("挂菜单头失败：", e)
        call.makeCall(_target_uri(to), prm)
        # 播完之后留一段时间给对方说话（对方可能要交代事情），
        # 连续 HANGUP_SILENCE 秒完全没声音才挂断，避免"念完就掐线"
        HANGUP_SILENCE = float(behave.get("hangup_silence_sec"))

        def watch():
            t0 = time.time()
            # 对方挂断的 BYE 可能根本收不到：NAT 换过公网地址时，PBX 还往旧地址发。
            # 信令断了媒体必停，所以按"多久没收到 RTP 包"兜底，别等到 180 秒上限。
            RTP_SILENCE = float(behave.get("rtp_timeout_sec"))
            while time.time() - t0 < 180:
                if call.talker and getattr(call.talker, "hangup_requested", False):
                    log("按对话结束主动挂断")
                    try:
                        call.hangup(pj.CallOpParam())
                    except Exception as e:
                        log("挂断失败：", e)
                    return
                if call.talker and call.connected_at:
                    if time.time() - call.connected_at > 6:
                        gap = time.time() - getattr(call.port, "last_rx_ts", 0)
                        if gap > RTP_SILENCE:
                            log("对方 %0.0f 秒没发来一个 RTP 包，判定已挂断" % gap)
                            try:
                                call.hangup(pj.CallOpParam())
                            except Exception:
                                pass
                            return
                    if call.port.tx_len() == 0 and time.time() - call.connected_at > 3:
                        quiet = time.time() - getattr(call.port, "last_rx_ts", 0)
                        if quiet > HANGUP_SILENCE:
                            try:
                                call.hangup(pj.CallOpParam())
                            except Exception:
                                pass
                            return
                try:
                    if call.getInfo().state == pj.PJSIP_INV_STATE_DISCONNECTED:
                        return
                except Exception:
                    return
                time.sleep(0.3)
            # 到点就主动挂断：让 onCallState 走正常收尾，任务才会落成 done，
            # 只改台账不挂电话，这通会一直悬着，最后连 done 都写不进去
            try:
                call.hangup(pj.CallOpParam())
            except Exception:
                pass
        threading.Thread(target=watch, daemon=True).start()


def _file_url_ok(url):
    """只做格式判断，不发请求。

    https 随便；http 只放行内网（局域网里没有证书，不给人添麻烦）；
    带账号口令的、超长的，一律不收。
    """
    u = str(url or "").strip()
    if not u:
        return False, "url 缺了"
    if len(u) > 1000:
        return False, "地址太长"
    try:
        p = urllib.parse.urlsplit(u)
    except Exception:
        return False, "地址解析不了"
    if not p.hostname:
        return False, "没有主机名"
    if p.username or p.password:
        return False, "地址里带账号口令，不收"
    if p.scheme == "https":
        return True, ""
    if p.scheme == "http":
        h = (p.hostname or "").lower()
        if h == "localhost" or h.endswith(".local"):
            return True, ""
        try:
            if ipaddress.ip_address(h).is_private:
                return True, ""
        except Exception:
            pass
        return False, "http 只许内网地址；对外的请用 https"
    return False, "只收 http/https"


def _post_json(url, obj, timeout=6):
    """把一条事件甩给调用方。失败只记日志：按键这件事本身已经落账了。"""
    try:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(200)
        log("按键事件已回传 %s -> %s %s" % (url, r.status, body[:80]))
    except Exception as e:
        log("按键事件回传失败 %s：%s" % (url, e))


def _until_left(until):
    """离过期还有几秒。解析不了返回 None（不知道就别说它过期）。"""
    u = str(until or "").strip()
    if not u:
        return None
    for f in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return calendar.timegm(time.strptime(u[:19], f)) - time.time()
        except Exception:
            continue
    return None


def _file_url_peek(url):
    """验活：HEAD 一次，5 秒超时，不跟随跳转。只有调用方显式要求才做。"""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    op = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, method="HEAD",
                                 headers={"User-Agent": "darling/1.0"})
    try:
        with op.open(req, timeout=5) as r:
            code = int(getattr(r, "status", 0) or 0)
        if 200 <= code < 400:
            return True, str(code)
        return False, "HTTP %d" % code
    except Exception as e:
        return False, str(e)[:60]


def _judge_answered(job_id, to, turns, seconds=0, spoken=""):
    """这通是谁接的、话有没有真的通知到人——由模型看材料判。

    代码只做三件事：把材料递过去、把它判的结论记进台账、按结论决定
    要不要把待办退回去、要不要换号。判断本身一行 if 都不替它做。
    """
    try:
        pid, _ = identity.resolve(to) if to else (None, "")
        who = str(((identity.get_person(pid) or {}).get("name")) or "") if pid else ""
        v = d_answer.verdict(
            ask=lambda m, sy: llm_chat([{"role": "user", "content": "这通是谁接的？"}],
                                       sy + "\n" + m, timeout=25, max_tokens=200),
            turns=turns, seconds=seconds, who=who, spoken=spoken)
        kind = str(v.get("answered_by") or "human")
        log("接待方判定：%s（通知到=%s）%s" % (kind, v.get("notified"), v.get("why")))
        try:
            jobstore.mark_answered(job_id, kind, bool(v.get("notified")))
        except Exception as e:
            log("记接待方失败：", e)
        if kind == "voicemail":
            log("进了语音信箱：话留下了，算通知到，不再换号")
            return
        if kind == "human" and v.get("notified"):
            return
        # 自动播报，或者人接了但没听进去：这不能算交代过
        _reopen_job_task(job_id, v.get("why") or "电话里是自动播报，没通知到人")
        if kind == "announcement":
            _after_unreachable(to, "announcement", spoken, job_id, seconds)
    except Exception as e:
        log("接待方判定出错：", e)


def _reopen_job_task(job_id, why=""):
    """没通知到人，挂在它名下的待办就退回去。播报听完不等于提醒到了。"""
    try:
        ref = str((jobstore.get(job_id) or {}).get("ref") or "")
        if not ref.startswith("task-"):
            return
        tid = ref.split("-", 1)[1]
        tasks = tasks_all()
        hit = None
        for t in tasks:
            if str(t.get("id")) == tid:
                t["status"] = "pending"
                t["result"] = ""
                t["reopened_at"] = store.now_str()
                t["reopen_reason"] = str(why)[:120]
                hit = t
        if not hit:
            return
        with open(store_path("tasks.jsonl"), "w", encoding="utf-8") as f:
            for t in tasks:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
        report("task_reopened", hit)
        log("待办 %s 退回未完成：%s" % (tid, str(why)[:40]))
    except Exception as e:
        log("退回待办失败：", e)


def _after_unreachable(to, reason, text, job_id, seconds=0):
    """没接通之后：记事实，再问它自己要不要换个号。

    换不换、换哪个是它的事；代码只守三件小事：同一件事最多三个人次、
    已经试过的号不再拨、每次拨号仍然走 call_out 那条限流（八通保险丝照旧）。
    """
    try:
        d_reach.record(to=to, reason=reason, seconds=seconds, job_id=job_id, text=text)
    except Exception as e:
        log("记未接失败：", e)
        return

    def _go():
        try:
            tried = d_reach.tried(text)
            if d_reach.bad_streak(to) >= 2:
                log("这个号连着两通都没接到人，不再试它")
                report("call_unreachable", {"to": to, "reason": reason,
                                            "text": str(text)[:120], "why": "该号连续未接通"})
                return
            if len(tried) >= 3:
                log("这件事已经试过 %d 个号，不再自动换" % len(tried))
                report("call_unreachable", {"to": to, "reason": reason,
                                            "tried": tried, "text": str(text)[:120]})
                return
            pid, _ = identity.resolve(to) if to else (None, "")
            facts = memory.prompt_block(MEM_DB, pid) if pid else ""
            who = ""
            if pid:
                who = str(((identity.get_person(pid) or {}).get("name")) or "")
            v = d_reach.verdict(
                ask=lambda m, sy: llm_chat([{"role": "user", "content": "该换号吗？"}], sy + "\n" + m,
                                           timeout=20, max_tokens=200),
                to=to, reason=reason, text=text, tried=tried, who=who, facts=facts)
            nxt = str(v.get("retry_to") or "")
            why = str(v.get("why") or "")
            if not nxt:
                log("它不换号：%s" % why)
                report("call_unreachable", {"to": to, "reason": reason, "tried": tried,
                                            "text": str(text)[:120], "why": why})
                return
            log("它决定换 %s 再打一次：%s" % (nxt, why))
            report("call_retry", {"from": to, "to": nxt, "why": why, "text": str(text)[:120]})
            BOT.call_out(nxt, text)
        except Exception as e:
            log("换号判断失败：", e)

    threading.Thread(target=_go, daemon=True).start()


# ---------- 自己的待办自己办 ----------
# 电话里说过「查完回电」，这句话不能挂在别人的电脑上。
# 每轮自己扫一遍：有现成结果的直接播，有技能的就地查，都没有的标 needs_agent 留给主 Agent。
# 不重写限流：一律打自己的 /notify，免打扰和频率全按那儿算。

TASK_TICK = float(behave.get("task_tick_sec"))
_task_seen = set()


def _self_post(path, payload, timeout=8):
    try:
        key = open(store_path("api_key"), encoding="utf-8").read().strip()
    except Exception:
        key = ""
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (HTTP_PORT, path), data=body, method="POST",
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + key} if key else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()[:200]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]
    except Exception as e:
        return 0, str(e)[:200]


def _do_learn(t, text, num):
    """真去学：探测接口、让模型写配置、跑一遍验、过了才落草稿。

    学不会也回电——说好「学会了跟您说」，没学会就得说没学会。
    """
    tid = t.get("id")
    need = str(text).replace("学习：", "", 1).strip()
    r = {}
    try:
        r = learn.learn(need) or {}
    except Exception as e:
        log("学习出错：", e)
    if r.get("ok"):
        # 学好学坏不由它说，把以后会怎么答念出来，让人自己听
        sample = str(r.get("say") or "")[:70]
        say = ("学会了。以后您问这个，我就这么答：%s "
               "您觉得行我再正式用上，不行就扔。" % sample)
        res = "学会 %s，草稿 %s，等用户定" % (r.get("name"), r.get("draft") or "（未落盘）")
    else:
        why = str(r.get("why") or "")[:60]
        say = "这个我没学会，没找到能查它的地方。"
        res = "没学会：%s" % why
    code, body = _self_post("/notify", {"to": num, "text": say[:200],
                                        "priority": "normal",
                                        "ref": "task-%s" % tid})
    if code == 202:
        done_task(tid, res)
        log("学习待办 %s 收工：%s" % (tid, res[:50]))
    elif code == 409:
        _task_seen.discard(tid)
        log("学习待办 %s 这会儿不能打，留到下一轮" % tid)
    else:
        _task_seen.discard(tid)
        log("学习待办 %s 回电失败 %s" % (tid, code))


def _md_hm(x):
    """2026-12-03 23:10:00 -> 12-03 23:10；认不出返回空串。"""
    x = str(x or "")
    for f, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            d = datetime.datetime.strptime(x[:n], f)
            return "%02d-%02d %02d:%02d" % (d.month, d.day, d.hour, d.minute)
        except Exception:
            continue
    return ""


def _source_note(t):
    """这条提醒是哪来的。
    跨天、或隔了 4 小时以上才补一句；当天随手约的点了就到，不必啰嗦。
    自己约自己写「你 X 说的」，别人代约写「张三 X 让我提醒你」。"""
    if not isinstance(t, dict):
        return ""
    try:
        made = datetime.datetime.strptime(str(t.get("created_at") or ""), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""
    due = None
    raw = str(t.get("due_at") or "")
    for f, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            due = datetime.datetime.strptime(raw[:n], f)
            break
        except Exception:
            continue
    if due is not None and due.date() == made.date() and (due - made) <= datetime.timedelta(hours=4):
        return ""
    span = _md_hm(t.get("created_at"))
    if not span:
        return ""
    who = str(t.get("requester") or "").strip()
    me = str(t.get("to") or "").strip()
    if not who or who == me:
        return "你 %s 说的，" % span
    try:
        pid, _why = identity.resolve(who)
        nm = identity.display_name(pid) if pid else ""
    except Exception:
        nm = ""
    return "%s %s 让我提醒你，" % (nm or who, span)


def _reminder_text(say, t=None):
    """短语补成一句人话，完整句子原样发。
    隔了时段的，前头挂一句来源，人一看就知道这是自己什么时候交代的事。"""
    s = (say or "").strip()
    note = _source_note(t)
    if not s:
        return (note + "到点了。") if note else "到点了。"
    if len(s) >= 14 or "。" in s or "，" in s:
        return (note + s) if note else s
    if note:
        return "%s%s，到点了。" % (note, s)
    return "到点了，提醒你：%s。" % s


def _sms_out(to, text, why="", within=60, mid=None, allow_repeat=False, ledger=True):
    """发一条短信的唯一出口：台账 → 同号同文护栏 → 发送（重传同事务）→ 落库。

    返回 (sent, code, note)：
      sent=False, code="dup"   —— within 秒内同号同文已经发过一条，这次挡下
      sent=False, code="empty" —— 缺号码或内容
      sent=True                —— 真发了一次；code 是状态码，空串表示没等到应答
                                   （没应答≠没送到，只记「不确定」，不重发）

    为什么收口：原来 9 个地方各发各的，只有一处写台账，护栏口径也不一样
    （有 20 秒的、有 60 秒的、还有"第三次才拦"的）。重复短信就是这么漏出去的。
    """
    to = str(to or "")
    text = str(text or "")[:200]
    if not to or not text:
        return False, "empty", "缺号码或内容"
    if not allow_repeat:
        try:
            if d_outbox.count_same(to, text, within) >= 1:
                log("同一条 %d 秒内发过，不再发：%s" % (within, text[:20]))
                return False, "dup", "这一分钟内同号同文已经发过一条"
        except Exception:
            pass
    code, why2 = "", ""
    try:
        code, why2 = sipmsg.send_text(to, text)
    except Exception as e:
        code, why2 = "", str(e)
    ok = str(code or "").startswith("2")
    mid = mid or d_outbox.new_id()
    if ledger:
        try:
            d_outbox.save({"message_id": mid, "to": to, "type": "text", "text": text,
                           "at": store.now_str(), "ts": time.time(),
                           "status": str(code or ""), "ok": ok, "chars": len(text),
                           "via": why})
        except Exception:
            pass
    try:
        smsstore.add(SMS_DB, EXT, "out", peer=to, ctype="text/plain",
                     body=text, status=str(code or ""))
    except Exception:
        pass
    if not ok:
        log("短信没有应答 %s（%s），按已发出处理：%s"
            % (to, (code or why2 or "")[:24], text[:24]))
    return True, code, why2


def _deliver_sms(num, txt):
    """给某个号发一条短信（到点提醒、回执、降级通知都走这里）。

    2026-12-13 改：没有应答不再当成「没送到」另起一条重发。以前这里发一次、
    6 秒没等到 202 就再发一次，而第一条其实已经送到，用户就收到两条一模一样。
    现在重发只在 SIP 事务层做（同一个 Call-ID 原样重传），对方按事务去重；
    仍然没有 202 就记「不确定」，不交给调用方改期再发。
    """
    msg = sms_text(txt or "")[:160]
    if not msg:
        return False
    sent, code, note = _sms_out(num, msg, why="reminder")
    if not sent:
        if code == "dup":
            log("到点短信 %s 一分钟内发过同一条，跳过" % num)
            return True          # 已经发过，算兑现，别再改期重来
        log("到点短信没发出去 %s：%s" % (num, note or code))
        return False
    if str(code or "").startswith("2"):
        log("到点短信 %s：%s" % (num, msg[:40]))
    else:
        log("到点短信 %s 没有应答（%s），按已发出处理，不重发：%s"
            % (num, code or "无", msg[:30]))
    return True


CONFIRM_DB = store_path("confirm.jsonl")


def _confirm_on():
    return bool(behave.get("confirm_sms"))


def _due_clock(d, now=None):
    """回执短信里给人看的时间：今天11:06 / 明天08:00 / 12月21日09:00（写钟点，不写「几分钟后」）。"""
    now = now or now_cn()
    if d.date() == now.date():
        return "今天%02d:%02d" % (d.hour, d.minute)
    if (d.date() - now.date()).days == 1:
        return "明天%02d:%02d" % (d.hour, d.minute)
    return "%d月%d日%02d:%02d" % (d.month, d.day, d.hour, d.minute)


def _open_confirms(call):
    """电话里记下的事，挑出没把握的、要动到别人的，排一条回执短信。"""
    if not _confirm_on():
        return
    for t in getattr(call, "new_tasks", []) or []:
        try:
            if not str(t.get("text") or "").strip():
                continue
            num = identity.digits_of(str(t.get("requester") or t.get("to") or ""))
            if not num:
                continue
            if num in BOT_EXTS:
                continue                      # 同事交代的事不用回执，它自己会记
            due_s = ""
            try:
                if t.get("due_at"):
                    due_s = _due_clock(datetime.datetime.strptime(str(t.get("due_at"))[:16], "%Y-%m-%d %H:%M"))
            except Exception:
                due_s = str(t.get("due_hint") or str(t.get("due_at") or "")[:16])
            rec = confirm.open_rec(CONFIRM_DB, num, t.get("id"), t.get("text"),
                                   "low", voice=VOICE_NAME, due=due_s)
            if not rec:
                continue
            log("回执待发 %s -> %s：%s" % (rec.get("cid"), num, str(t.get("text"))[:24]))
        except Exception as e:
            log("开回执出错：", e)


def _confirm_tick():
    """发底稿（免打扰里攒着）、到期默认生效。巡检线程每轮调一次。"""
    if not _confirm_on():
        return
    qend = quiet_end()
    events = confirm.tick(CONFIRM_DB, _deliver_sms, now=time.time(),
                          quiet=bool(qend),
                          quiet_until=qend.timestamp() if qend else None)
    for ev in events:
        rec = ev.get("rec") or {}
        if ev.get("type") == "sent":
            log("回执已发 %s -> %s" % (rec.get("cid"), rec.get("person")))
        elif ev.get("type") == "defaulted":
            tid = rec.get("task_id")
            if tid:
                mark_task(tid, confirm="default", confirmed_at=store.now_str())
            log("回执 %s 没回音，默认按这个办" % rec.get("cid"))
        elif ev.get("type") == "expired":
            log("回执 %s 改过没下文，过期收掉" % rec.get("cid"))


def _confirm_reply(num, body):
    """这条短信是不是在回某条底稿。是就处理掉，别再交给闲聊模型。"""
    if not _confirm_on():
        return False
    res = confirm.handle_reply(CONFIRM_DB, num, body)
    if not res:
        return False
    kind, reply, upd = res
    if upd and upd.get("task_id"):
        fields = dict(upd.get("fields") or {})
        fields["await_confirm"] = False
        mark_task(upd["task_id"], **fields)
    if reply:
        sent, code, _note = _sms_out(num, reply, why="confirm")
        log("回执回信 %s（%s）：%s -> %s"
            % (num, kind, reply[:30], "没发（%s）" % code if not sent else (code or "无响应")))
    return True


def _defer(tid, minutes=None, end=None):
    """挪到窗口外，别每 60 秒重试一次。"""
    if end is None:
        end = now_cn() + datetime.timedelta(minutes=minutes or 30)
    mark_task(tid, deferred_until=fmt_due(end))
    _task_seen.discard(tid)
    log("待办 %s 挪到 %s" % (tid, fmt_due(end)))


def _task_tick():
    now = time.time()
    cand = []
    for t in tasks_all():
        if t.get("status") != "pending":
            continue
        if str(t.get("source", "")) not in ("call", "skill", "sms", "learn"):
            continue
        if t.get("due_at") and ts_of(t.get("due_at")) > now:
            continue                      # 还没到点，别提前炸
        if t.get("deferred_until") and ts_of(t.get("deferred_until")) > now:
            continue                      # 已经挪到窗外了，等那个点
        cand.append(t)
    if not cand:
        return
    cand.sort(key=lambda x: str(x.get("due_at") or x.get("at", "")))
    t = cand[0]
    tid = t.get("id")
    if not tid or tid in _task_seen:
        return
    _task_seen.add(tid)

    text = str(t.get("text", ""))
    num = identity.digits_of(str(t.get("to") or "")) or "1001"
    src = str(t.get("source", ""))
    channel = str(t.get("channel") or ("call" if src in ("call", "skill", "learn") else "sms"))

    if src == "learn":
        _do_learn(t, text, num)
        return

    say = str(t.get("say") or "")
    if not say and " —— " in text:
        # 电话里已经查好、只是没来得及念完的，别重复查一遍
        say = text.split(" —— ", 1)[1].strip()
    if not say:
        try:
            s = skills.match(text)
            if s:
                out = s.run(text, on_async=None, pid=identity.resolve(num)[0]) or {}
                say = (out.get("text") or "").strip()
        except Exception as e:
            log("待办查技能出错：", e)
    if not say:
        # 到点兑现时先说清这是哪一类事：约好的回电不是查询，别拿"查不了"顶它。
        # 这句话也归模型写（2026-12-06：以前一律"这个我查不了"，两通电话听起来
        # 一模一样，主人以为是复读机）。
        if src in ("skill", "learn"):
            mark_task(tid, needs_agent=True, agent_marked_at=store.now_str())
            say = "这个我查不了，我这儿没这个本事，得您自己看一眼。"
        else:
            say = _due_line(text)

    # 免打扰只拦「系统主动」的通知（回电、汇报、没约过的推送）。
    # 用户自己约的点，说明他醒着，守时兑现，不挪。
    if in_quiet() and not t.get("due_at"):
        _defer(tid, end=quiet_end())
        return

    # 文字来的事：发短信，别打扰
    if channel == "sms":
        if _deliver_sms(num, _reminder_text(say, t)):
            done_task(tid, "已发短信：%s" % say[:60])
        else:
            _defer(tid, minutes=10)
        return

    # 电话来的事：打；打不成就补一条短信，别让它悄悄消失
    # 菜单型待办（吃药这种要他回报结果的）：这通挂按键，播报和按键用同一份菜单生成
    menu = t.get("menu") or (t.get("extra") or {}).get("menu") or {}
    if not isinstance(menu, dict):
        menu = {}
    say = _strip_key_pledge(say)
    payload = {"to": num, "text": say[:200], "priority": "normal",
               "ref": "task-%s" % tid}
    if menu:
        payload["menu"] = {str(k): str(v) for k, v in menu.items()}
    code, body = _self_post("/notify", payload)
    if code == 202:
        done_task(tid, "已回电：%s" % say[:60])
        log("待办 %s 已自办，回电 %s" % (tid, num))
        return
    if code == 409:
        _defer(tid, end=quiet_end(), minutes=30)
        return
    log("待办 %s 回电失败 %s %s，改发短信" % (tid, code, body))
    fb = _source_note(t) + "刚才想打电话跟你说，没通，先发这儿：%s" % say[:100]
    if _deliver_sms(num, fb):
        done_task(tid, "电话未通，已降级短信：%s" % say[:50])
    else:
        _defer(tid, minutes=10)


def _repair_tick():
    """停用待修的技能：每半小时自己复验一次，连着两次过就自动上岗。
    停用不是判死，是让它自己养好再回来。"""
    d = store.ensure("skills") or ""
    if not d:
        return
    for n in sorted(os.listdir(d)):
        if not n.endswith(".json"):
            continue
        p = os.path.join(d, n)
        try:
            cfg = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if cfg.get("enabled", True) or not cfg.get("_repair"):
            continue
        okn = int((cfg.get("_repair") or {}).get("pass", 0))
        why, rendered = [], ""
        try:
            why, rendered = learn.check(cfg, cfg.get("url"))
        except Exception as e:
            why = [str(e)]
        if why:
            cfg["_repair"]["pass"] = 0
            cfg["_repair"]["last"] = "；".join(why)[:80]
        else:
            okn += 1
            cfg["_repair"]["pass"] = okn
            cfg["_repair"]["last"] = str(rendered)[:60]
            if okn >= 2:
                cfg["enabled"] = True
                cfg.pop("_repair", None)
                cfg["recovered_at"] = store.now_str()
                log("技能 %s 复验两次通过，自动恢复上岗" % n[:-5])
        try:
            with open(p, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log("复验写回失败：", e)


def _repair_loop():
    time.sleep(120)
    while True:
        try:
            _repair_tick()
        except Exception as e:
            log("复验循环出错：", e)
        time.sleep(1800)          # 半小时一次


def _self_learn_loop():
    """自学：每 20 分钟看一次需求榜，学一个、顺手给草稿补考。

    为什么放在线程里而不是电话里：学一个要 20–60 秒，电话里等不起；
    而"最近老有人问我什么、我不会"这件事，只有攒着看才看得出来。
    """
    time.sleep(float(behave.get("learn_delay_sec")))
    gap = float(behave.get("learn_gap_sec"))
    while True:
        try:
            r = learn.auto(max_new=1, min_count=3)
            if r.get("learned") or r.get("promoted"):
                try:
                    d_hooks.emit("skill.learned", {
                        "robot": VOICE_NAME, "learned": r.get("learned"),
                        "promoted": r.get("promoted")})
                except Exception:
                    pass
        except Exception as e:
            log("自学线程出错：", e)
        time.sleep(gap)


def _task_watch_loop():
    time.sleep(20)          # 等 HTTP 口起来，头一轮别打空
    while True:
        try:
            _task_tick()
        except Exception as e:
            log("待办巡检出错：", e)
        # 兜一层：已断开的通话不能一直占着"忙"位
        try:
            for k, c in list(BOT.calls.items()):
                try:
                    if c.getInfo().state == pj.PJSIP_INV_STATE_DISCONNECTED:
                        BOT.calls.pop(k, None)
                        log("清掉已断开的通话 %s" % k)
                        continue
                except Exception:
                    pass
                # 408/单边断线这类，本机可能永远收不到 DISCONNECTED，
                # 通话对象就一直挂在 BOT.calls 上，/status 永远 busy、也拨不出去。
                # 按创建时间兜底：超 CAP 秒还没收尾，强制挂断并清位。
                try:
                    CAP = float(behave.get("call_hard_max_sec"))
                    age = time.time() - getattr(c, "created_at", time.time())
                    if age > CAP:
                        log("通话 %0.0f 秒未收尾，强制收线清位" % age)
                        try:
                            c.hangup(pj.CallOpParam())
                        except Exception:
                            pass
                        BOT.calls.pop(k, None)
                except Exception as e:
                    log("强制清位出错：", e)
        except Exception as e:
            log("清通话出错：", e)
        try:
            _confirm_tick()
        except Exception as e:
            log("回执巡检出错：", e)
        try:
            for _num, _text in share.check_stale():
                code, _ = sipmsg.send_text(_num, _text)
                log("补片提醒 %s：%s -> %s" % (_num, _text[:24], code or "无响应"))
        except Exception as e:
            log("补片提醒出错：", e)
        time.sleep(TASK_TICK)


BOT = Bot()


def rec_groom(dry=False):
    """录音自净在 HTTP 处理器里写着，自省循环也要用：借它的手，别复制一份。"""
    return Handler._rec_groom(None, dry=dry)

_http_threads = set()


def _selftest_sms(peer, text):
    """自测：把 peer 当成人，给本机投一条字，走完整链路——
    落流水 → 认提醒/事实 → 生成回复 → 真发回去。
    只在带 api_key 的调用里触发；对方是机器人，收到只留痕不回，不会成环。"""
    ensure_pjsua_thread()
    try:
        log("自测注入：%s 说「%s」" % (peer, text[:40]))
        _remember(peer, text, "sms")
        reply = sms_answer_text(peer, text)
        if not reply:
            log("自测：这条被限流，没有回复")
            return
        sent, code, _note = _sms_out(peer, reply, why="selftest")
        _remember(peer, reply, "sms", direction="out")
        log("自测回复 -> %s：%s -> %s"
            % (peer, reply[:60], "没发（%s）" % code if not sent else (code or "无响应")))
    except Exception as e:
        log("自测出错：", e)


def ensure_pjsua_thread():
    """pjsua 只允许它认识的线程调它的接口，HTTP 线程要先登记，否则会卡死。"""
    tid = threading.get_ident()
    if tid in _http_threads:
        return
    try:
        BOT.ep.libRegisterThread("http")
    except Exception:
        pass
    _http_threads.add(tid)


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _rec_groom(self, dry=False):
        """录音留不留，模型自己定；代码只负责列清单、删文件、留痕。

        清单按“哪天”聚成一组——一通一通列 130 行，9B 会看花眼。模型点名删哪几天，
        代码把那几天的文件删掉。24 小时内的不动（刚聊完的事还得能回听，这层当护栏）。
        """
        try:
            d = store.ensure("rec")
            now = time.time()
            days = {}
            all_mb = 0.0
            for name in sorted(os.listdir(d)):
                if not name.endswith(".wav"):
                    continue
                p = os.path.join(d, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                all_mb += st.st_size / 1048576.0
                if st.st_mtime > now - float(behave.get("rec_keep_hours")) * 3600:
                    continue
                day = time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))
                g = days.setdefault(day, {"day": day, "n": 0, "mb": 0.0, "peers": [],
                                          "paths": [], "age": int((now - st.st_mtime) / 86400)})
                g["n"] += 1
                g["mb"] += st.st_size / 1048576.0
                peer = name[:-4].split("_")[-1]
                if peer not in g["peers"]:
                    g["peers"].append(peer)
                g["paths"].append(p)
            if not days:
                return {"checked": 0, "dropped": [], "why": "没有超过一天的录音"}
            groups = [days[k] for k in sorted(days)]
            lines = ["%d. %s（%d 天前）%d 个，%.0fMB，对方 %s"
                     % (n + 1, g["day"], g["age"], g["n"], g["mb"], "/".join(g["peers"]))
                     for n, g in enumerate(groups)]
            try:
                import shutil
                du = shutil.disk_usage(d)
                disk = "这台机器磁盘共 %.0fG，剩 %.0fG（用了 %d%%）" % (
                    du.total / 1073741824.0, du.free / 1073741824.0,
                    int(100 * du.used / du.total))
            except Exception:
                disk = "磁盘用量没查到"
            q = ("你存着的通话原声（超过一天的那些），按天分好了：\n%s\n\n"
                 "录音目录现在一共 %.0fMB；%s。\n"
                 "这些是别人跟你说话的原声，删了就听不回来了。留哪几天、删哪几天你自己定——"
                 "多旧算旧、谁的话要留、测试通话要不要清，你拿主意。\n"
                 '只回一行 JSON：{"drop":[序号...],"why":"一句话理由"}。一天都不删就 drop 给空数组。'
                 % ("\n".join(lines), all_mb, disk))
            raw = llm_chat([{"role": "user", "content": q}],
                           "你管这台机器的磁盘，只按 JSON 回话，不解释。",
                           timeout=25, max_tokens=300) or ""
            m = re.search(r"\{.*\}", raw, re.S)
            drop, why = [], ""
            if m:
                try:
                    j = json.loads(m.group(0))
                    drop = [int(x) for x in (j.get("drop") or []) if str(x).isdigit()]
                    why = str(j.get("why") or "")[:80]
                except Exception as e:
                    log("录音自净：模型给的不是 JSON：%s" % raw[:80])
            else:
                log("录音自净：模型没按格式回：%s" % raw[:80])
            picked = [groups[n - 1] for n in drop if 1 <= n <= len(groups)]
            gone, failed = [], 0
            if not dry:
                for g in picked:
                    for p in g["paths"]:
                        try:
                            os.remove(p)
                            gone.append(os.path.basename(p))
                        except OSError:
                            failed += 1
            log("录音自净：%d 天 / %.0fMB，%s %d 天 %d 个%s，剩 %.0fMB：%s"
                % (len(groups), sum(g["mb"] for g in groups),
                   "要删" if dry else "删了", len(picked), len(picked) if dry else len(gone),
                   "（干跑）" if dry else ("，%d 个没删成" % failed if failed else ""),
                   all_mb - (0 if dry else sum(os.path.getsize(p) for g in picked for p in g["paths"] if os.path.exists(p)) / 1048576.0),
                   why or "没说理由"))
            return {"checked": len(groups), "days": [g["day"] for g in groups],
                    "picked": [g["day"] for g in picked],
                    "dropped": gone if not dry else [], "why": why}
        except Exception as e:
            log("录音自净出错：", e)
            return {"error": str(e)[:80]}

    def _groom(self):
        """手动让它清一遍记忆。dry=1 只看不动。GET / POST 都能调。"""
        if not self._key_ok():
            self._err(401, "invalid_key", "凭据无效")
            return
        qs = {}
        if "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                _k, _, _v = kv.partition("=")
                qs[_k] = urllib.parse.unquote(_v)
        who = qs.get("id") or "p_1001"
        try:
            res = d_groom.run(MEM_DB, who,
                              ask=lambda m, sy: llm_chat(m, sy, timeout=20, max_tokens=400),
                              dry=(qs.get("dry") == "1"))
            try:
                res["tasks"] = _tasks_groom(dry=(qs.get("dry") == "1"))
            except Exception as e:
                log("待办自净出错：", e)
            try:
                res["rec"] = self._rec_groom(dry=(qs.get("dry") == "1"))
            except Exception as e:
                log("录音自净出错：", e)
        except Exception as e:
            self._err(500, "groom_failed", str(e)[:120])
            return
        self._ok(res)

    def _reload(self):
        """让这台自己退一下，docker 的 restart: unless-stopped 会把它拉回来。

        为什么要有它：改 sip_bot.py / jobs.py 这种结构代码必须换进程，
        以前每次都等人手工 docker restart，一天喊好几遍。
        改 darling 下的提示词不用走这儿（那边本来就热重载）。
        正在通电话时不退——不许把人家的话掐掉，除非显式 ?force=1。
        """
        if not self._key_ok():
            self._err(401, "invalid_key", "凭据无效")
            return
        force = "force=1" in self.path
        try:
            busy = len(getattr(BOT, "calls", {}) or {})
        except Exception:
            busy = 0
        if busy and not force:
            self._err(409, "in_call",
                      "正在通话（%d 路），挂了再来，或者加 ?force=1" % busy)
            return
        self._ok({"restarting": True,
                  "note": "1 秒后退出，restart: unless-stopped 会把它拉起来"}, 202)

        def _bye():
            time.sleep(1.0)
            log("按 /reload 自己退出，等 docker 拉起来")
            try:
                os._exit(0)
            except Exception:
                pass

        threading.Thread(target=_bye, daemon=True).start()

    def _post_message(self, raw):
        """发一条消息：文字、文件地址，或者把库里收到的一条原件转出去。

        为什么不收字节：RCS 的语音条/附件在 SIP 里就是一条几百字节的 XML，
        真文件由收件终端自己去下。所以这里不存、不搬，只把地址写进去。

        不按人限流：发多少是调用方的决定，代码不替它数。只守两条机械护栏——
        同一段内容 60 秒内重复第 3 次（机械循环，不是判断），
        以及整个实例每小时 300 条（防失控，正常碰不到）。
        """
        if not self._key_ok():
            self._err(401, "invalid_key", "凭据无效")
            return
        try:
            d = json.loads(raw.decode() or "{}")
        except Exception:
            self._err(400, "bad_request", "JSON 解析失败")
            return
        if not isinstance(d, dict):
            self._err(400, "bad_request", "要一个 JSON 对象")
            return
        to = identity.digits_of(str(d.get("to", "")))
        if not to:
            self._err(422, "bad_target", "to 缺了或者不是号码")
            return
        row = (identity.load_numbers() or {}).get(to) or {}
        if not row:
            self._err(422, "not_an_extension",
                      "%s 不是这台机器人认得的分机号，发不了" % to)
            return
        if str(row.get("type")) == "landline":
            self._err(422, "landline", "%s 是座机，没有消息功能，发不了" % to)
            return
        kind = str(d.get("type") or "text").strip().lower()
        if kind not in ("text", "file", "forward"):
            self._err(422, "bad_type", "type 只认 text / file / forward")
            return
        ref = str(d.get("ref") or "").strip()
        if ref:
            old = d_outbox.by_ref(ref)
            if old:
                self._ok(old, 202)
                return
        if d_outbox.count_total(3600) >= 300:
            self._err(429, "too_many", "这台机器人这一小时已经发了 300 条，先停一下")
            return

        mid = d_outbox.new_id()
        rec = {"message_id": mid, "to": to, "type": kind, "ref": ref,
               "at": store.now_str(), "ts": time.time(), "parts": 1}

        if kind == "text":
            text = str(d.get("text") or "").strip()
            if not text:
                self._err(422, "bad_text", "text 缺了")
                return
            rec["truncated"] = len(text) > 200
            text = text[:200]
            rec["text"] = text
            rec["chars"] = len(text)
            sent, code, note = _sms_out(to, text, why="api", mid=mid, ledger=False)
            rec["status"] = str(code or "")
            rec["ok"] = str(code or "").startswith("2")
            if not sent:
                self._err(409, "loop_detected", note or "这条刚发过，没再发")
                return
        else:
            url, name, ctype, size, until, playing = "", "", "", 0, "", 0
            if kind == "file":
                url = str(d.get("url") or "").strip()
                ok, why = _file_url_ok(url)
                if not ok:
                    self._err(422, "bad_url", why)
                    return
                name = str(d.get("name") or "").strip() or url.rsplit("/", 1)[-1][:60] or "file"
                ctype = str(d.get("ctype") or "").strip() or \
                    (mimetypes.guess_type(name)[0] or "application/octet-stream")
                try:
                    size = int(d.get("size") or 0)
                except Exception:
                    size = 0
                until = str(d.get("until") or "").strip() or \
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))
                try:
                    playing = int(d.get("playing") or 0)
                except Exception:
                    playing = 0
                if d.get("verify") is True:
                    ok2, why2 = _file_url_peek(url)
                    if not ok2:
                        self._err(422, "url_unreachable",
                                  "先验了一下，这个地址打不开：%s" % why2)
                        return
            else:
                # 转发原件：库里那条收到的消息长什么样，就照它再来一条
                src = str(d.get("from") or "").strip()
                row_src = smsstore.get(SMS_DB, src) if src else None
                if not row_src:
                    self._err(404, "no_source", "库里没这条消息：%s" % src)
                    return
                info = rcs.parse(str(row_src.get("body") or ""))
                if not info:
                    self._err(422, "not_a_file", "那条不是文件消息，没地址可转")
                    return
                url = info.get("url") or ""
                name = info.get("name") or "file"
                ctype = info.get("ctype") or "application/octet-stream"
                try:
                    size = int(info.get("size") or 0)
                except Exception:
                    size = 0
                try:
                    playing = int(info.get("playing") or 0)
                except Exception:
                    playing = 0
                until = str(info.get("until") or "").strip()
                left = _until_left(until)
                if left is not None and left < 3600:
                    self._err(422, "expired_soon",
                              "原件地址%s，转过去对方也打不开，让他重发一次吧"
                              % ("已经过期" if left <= 0 else "只剩 %d 分钟" % int(left // 60)))
                    return
                if d_outbox.count_same(to, url, 60) >= 2:
                    self._err(409, "loop_detected", "同一个原件一分钟里已经转过两次了，先停一下")
                    return

            xml = rcs.build(name=name, ctype=ctype, url=url, size=size,
                            until=until, playing=playing)
            code, why = "", ""
            try:
                code, why = sipmsg.from_env().send(to, xml, ctype=rcs.RCS_CTYPE)
            except Exception as e:
                log("发文件消息失败：", e)
                why = str(e)[:80]
            rec.update({"ok": str(code or "").startswith("2"),
                        "status": str(code or ""), "url": url,
                        "name": name, "ctype": ctype, "size": size,
                        "until": until, "playing": playing})
            if not rec["ok"]:
                _why1 = " ".join(str(why or "").split())[:60]
                d_outbox.save(rec)
                self._err(502, "send_failed",
                          "文件消息没发出去（状态码 %s%s）"
                          % (code or "无响应", ("，" + _why1) if _why1 else ""))
                return

        d_outbox.save(rec)
        try:
            d_hooks.emit("message.sent", {
                "robot": VOICE_NAME, "to": to, "message_id": mid,
                "type": kind, "ok": rec["ok"], "status": rec["status"],
                "text": rec.get("text", ""), "url": rec.get("url", ""),
            })
        except Exception as e:
            log("回调事件失败：", e)
        self._ok(rec, 202)

    def _ok(self, data, code=200):
        self._json(code, {"ok": True, "data": data})

    def _err(self, code, c, msg):
        self._json(code, {"ok": False, "error": {"code": c, "message": msg}})

    def _key_ok(self):
        """写接口的凭据。没配 ROBOT_API_KEY 就不校验，老部署不受影响。"""
        want = (os.environ.get("ROBOT_API_KEY", "") or "").strip()
        if not want:
            # 环境变量没配就看数据目录里的 api_key（一行，权限 600），
            # 这样换 key 只要改文件重启，不必重建容器
            try:
                with open(store.path("api_key"), encoding="utf-8") as f:
                    want = f.read().strip()
            except Exception:
                want = ""
        if not want:
            return True
        h = self.headers.get("Authorization", "") or ""
        tok = h[7:].strip() if h[:7].lower() == "bearer " else ""
        return bool(tok) and secrets.compare_digest(tok, want)

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        ensure_pjsua_thread()
        if self.path.startswith("/docs"):
            # 文档跟服务一起发：谁拿到地址都能先看看这里面有什么
            self._send(200, d_apidoc.page("%s（%s）" % (VOICE_NAME, EXT),
                                          "http://%s" % (self.headers.get("Host") or "")),
                       "text/html; charset=utf-8")
        elif self.path.startswith("/openapi.json"):
            self._send(200, json.dumps(d_apidoc.openapi(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/keyevents"):
            # 调用方自己来取：按了什么、哪一通、哪一类
            try:
                n = int((self.path.split("limit=", 1)[1].split("&")[0])
                        if "limit=" in self.path else "20")
            except Exception:
                n = 20
            self._ok({"events": store.read_jsonl("keyevents.jsonl", limit=max(1, min(n, 200)))})
        elif self.path.startswith("/groom"):
            self._groom()
        elif self.path.startswith("/hooks"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            self._ok(d_hooks.listing())
        elif self.path.startswith("/health"):
            self._send(200, "ok")
        elif self.path.startswith("/status"):
            info = BOT.acc.getInfo() if BOT.acc else None
            self._send(200, json.dumps({
                "voice": VOICE_NAME,
                "ext": EXT,
                "registered": bool(info and info.regIsActive),
                "reg_status": info.regStatusText if info else "n/a",
                "calls": len(BOT.calls),
                "tasks_pending": len([t for t in tasks_all() if t.get("status") == "pending"]),
                "state": "busy" if BOT.calls else "idle",
                "queue": BOT.jobs.qsize(),
                "queue_max": 3,
                "last_call_at": int(BOT.last_call_at or 0),
            }, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path.startswith("/tune"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            self._send(200, json.dumps(behave.report(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/model"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            _register_tools()
            tools = d_toolbox.specs()
            r = d_cap.report(
                lambda m, sp: llm_tools(m, sp, tools=tools), tools, log)
            sp = vc.status()
            out = {"tool_mode": TOOL_MODE, "model": LLM_MODEL,
                   "tools": d_toolbox.names(),
                   "vision": bool(vision.available()),
                   "asr": sp["asr"], "tts": sp["tts"],
                   "tune": behave.report()}
            out.update(r)
            self._send(200, json.dumps(out, ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/tasks"):
            self._send(200, json.dumps(tasks_all(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/confirmations"):
            self._send(200, json.dumps(confirm.pending_for(CONFIRM_DB),
                                       ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/sms"):
            qs = {}
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    k, _, v = kv.partition("=")
                    qs[k] = urllib.parse.unquote(v)
            try:
                lim = max(1, min(500, int(qs.get("limit") or 50)))
            except Exception:
                lim = 50
            rows = smsstore.thread(SMS_DB, peer=qs.get("peer") or None, ext=EXT, limit=lim)
            self._send(200, json.dumps({"ext": EXT, "count": len(rows), "messages": rows},
                                       ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path.startswith("/message/"):
            mid = self.path.split("/message/", 1)[1].split("?", 1)[0]
            row = d_outbox.get(mid)
            if not row:
                self._err(404, "not_found", "没这条消息：%s" % mid)
                return
            self._ok(row)
        elif self.path.startswith("/persons"):
            self._send(200, json.dumps({
                "numbers": identity.load_numbers(),
                "persons": identity.load_persons(),
            }, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path.startswith("/profile"):
            pid = ""
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    k, _, v = kv.partition("=")
                    if k == "id":
                        pid = urllib.parse.unquote(v)
            if not pid:
                self._send(400, "需要 ?id=<person_id>")
                return
            self._send(200, json.dumps({
                "person": identity.get_person(pid),
                "profile": identity.profile(pid),
                "auth": {k: d_auth.has_code(pid, k) for k in ("query", "execute")},
            }, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path.startswith("/tickets"):
            d = store.path("tickets")
            out = []
            try:
                for n in sorted(os.listdir(d)):
                    if n.endswith(".json") and n != "index.jsonl":
                        out.append(store.read_json("tickets/%s" % n, {}))
            except Exception:
                pass
            self._send(200, json.dumps(out, ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/receipts"):
            self._send(200, json.dumps(store.read_jsonl("receipts.jsonl", 100), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/approvals"):
            self._send(200, json.dumps(org.pending(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/jobs"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            qs = {}
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    k, _, v = kv.partition("=")
                    qs[k] = urllib.parse.unquote(v)
            parts = self.path.split("?", 1)[0].strip("/").split("/")
            if len(parts) >= 2 and parts[1]:
                jid = parts[1]
                j = jobstore.get(jid)
                if not j:
                    self._err(404, "job_not_found", "没有这个任务")
                    return
                if len(parts) >= 3 and parts[2] == "audio":
                    fp = store.path("jobs", "%s.wav" % jid)
                    try:
                        with open(fp, "rb") as f:
                            body = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "audio/wav")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except Exception:
                        self._err(404, "audio_not_found", "录音不在了")
                    return
                self._ok(jobstore.public(j))
                return
            self._ok(jobstore.list_jobs(state=qs.get("state") or None,
                                        limit=qs.get("limit") or 20,
                                        offset=qs.get("offset") or 0))
        elif self.path.startswith("/inbox"):
            rows = []
            try:
                with open(store_path("inbox.jsonl"), encoding="utf-8") as f:
                    rows = [json.loads(x) for x in f if x.strip()]
            except FileNotFoundError:
                pass
            self._send(200, json.dumps(rows[-100:], ensure_ascii=False),
                       "application/json; charset=utf-8")
        else:
            self._send(404, "not found")

    def do_POST(self):
        ensure_pjsua_thread()
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if self.path.startswith("/groom"):
            self._groom()
            return
        if self.path.startswith("/hooks"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                self._err(400, "bad_request", "JSON 解析失败")
                return
            if self.path.startswith("/hooks/remove"):
                r = d_hooks.remove(str(d.get("id") or ""))
            else:
                r = d_hooks.add(d.get("url"), d.get("events"), d.get("note"))
            self._send(200 if r.get("ok") else 400,
                       json.dumps({"ok": bool(r.get("ok")), **r},
                                  ensure_ascii=False), "application/json; charset=utf-8")
            return
        if self.path.startswith("/reload"):
            self._reload()
            return
        if self.path.startswith("/message"):
            self._post_message(raw)
            return
        if self.path.startswith("/selftest/sms"):
            if not self._key_ok():
                self._err(401, "unauthorized", "需要 api_key")
                return
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                d = {}
            peer = str(d.get("from") or "1005").strip()
            text = str(d.get("body") or "").strip()
            if not text:
                self._err(400, "bad_request", "缺少 body")
                return
            threading.Thread(target=_selftest_sms, args=(peer, text),
                             daemon=True).start()
            self._ok({"queued": True, "from": peer}, 202)
            return
        if self.path.startswith("/tts"):
            try:
                text = json.loads(raw.decode()).get("text", "").strip()
            except Exception:
                text = ""
            if not text:
                self._send(400, "缺少 text")
                return
            try:
                try:
                    wav = vc.synthesize(text[:500])
                except Exception as e:
                    self._send(503, ("tts 不可用：%s" % str(e)[:60]).encode("utf-8"), "text/plain")
                    return
                self._send(200, wav, "audio/wav")
            except Exception as e:
                self._send(500, "合成失败：%s" % e)
        elif self.path.startswith("/asr"):
            if not raw:
                self._send(400, "缺少音频")
                return
            try:
                self._send(200, vc.transcribe(raw))
            except Exception as e:
                self._send(500, "识别失败：%s" % e)
        elif self.path.startswith("/tasks"):
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                d = {}
            if self.path.startswith("/tasks/done"):
                tid = str(d.get("id", "")).strip()
                t = done_task(tid, str(d.get("result", "")).strip()) if tid else None
                if not t:
                    self._send(404, "没有这个任务：" + tid)
                else:
                    self._send(200, json.dumps(t, ensure_ascii=False),
                               "application/json; charset=utf-8")
                return
            text = str(d.get("text", "")).strip()
            if not text:
                self._send(400, "缺少 text")
                return
            t = add_task(text, source=str(d.get("source", "http")),
                         extra={"to": str(d.get("to") or "").strip()},
                         requester=str(d.get("requester") or "").strip())
            self._send(200, json.dumps(t, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path.startswith("/auth/set"):
            # 改码不走电话，只走后台。码只进哈希。
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                d = {}
            pid = str(d.get("person", "")).strip()
            kind = str(d.get("type", "")).strip()
            code = str(d.get("code", "")).strip()
            if not pid or kind not in ("query", "execute") or not code:
                self._send(400, "需要 person / type(query|execute) / code")
                return
            try:
                d_auth.set_code(pid, kind, code, source="http")
                self._send(200, json.dumps({"ok": True, "person": pid, "type": kind},
                                           ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                self._send(400, "设置失败：%s" % e)
        elif self.path.startswith("/persons"):
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                d = {}
            num = identity.digits_of(str(d.get("number", "")))
            pid = str(d.get("person", "")).strip()
            if not num or not pid:
                self._send(400, "需要 number / person")
                return
            identity.bind(num, pid)
            self._send(200, json.dumps(identity.load_numbers().get(num) or {},
                                       ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path.startswith("/approvals/approve"):
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                d = {}
            aid = str(d.get("id", "")).strip()
            if not aid:
                self._send(400, "需要 id")
                return
            by = str(d.get("by", "")).strip()
            if str(d.get("action", "approve")) == "reject":
                r = org.reject(aid, by, str(d.get("why", "")))
            else:
                r = org.approve(aid, by, bool(d.get("code_ok")))
            self._send(200 if r else 404, json.dumps(r or {"error": "没有这个请示"},
                                                     ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/skills/share"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                self._err(400, "bad_request", "JSON 解析失败")
                return
            r = share.send(str(d.get("name", "") or ""), str(d.get("to", "") or ""))
            self._send(200 if r.get("ok") else 400,
                       json.dumps(r, ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/notify"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            try:
                d = json.loads(raw.decode() or "{}")
            except Exception:
                self._err(400, "bad_request", "JSON 解析失败")
                return
            if not isinstance(d, dict):
                self._err(400, "bad_request", "要一个 JSON 对象")
                return
            to = identity.digits_of(str(d.get("to", "")))
            if not to:
                self._err(422, "bad_target", "to 缺了或者不是号码")
                return
            text = str(d.get("text", "")).strip()
            if not text:
                self._err(422, "bad_text", "text 缺了")
                return
            truncated = len(text) > 200
            text = text[:200]
            priority = str(d.get("priority", "normal"))
            if BOT.jobs.qsize() >= 3:
                self._err(409, "busy", "队列满了，等这一个打完再发")
                return
            _ref = str(d.get("ref", "")).strip()
            if _ref:
                # 同一个事再发一遍，原样把上次的结果还回去：不该再打一次，也不该被时机拦
                old = jobstore.find_by_ref(_ref)
                if old:
                    self._ok(jobstore.public(old), 202)
                    return
            pid, _why = identity.resolve(to)
            # 能不能打交给 call_out 自己掂量（免打扰不拦、密度由模型判），
            # 这里不再用计数表一票否决——2026-12-06 用户要求上限也归 AI。
            job = jobstore.create(to, text, bool(d.get("collect")), _ref,
                                  priority, VOICE_NAME, truncated)
            if job.get("state") != "queued":
                self._ok(jobstore.public(job), 202)
                return
            # 带菜单的一通：2026-12-24 新流程 —— 接通先纯内容播报（不带"按几"，
            # 可被打断可对话），静候 5 秒没人应才进按键态念菜单催确认。
            # 纯通知（没给 menu）默认也补一个最小菜单 {"1":"收到"}，人按 1 才算数；
            # 机器人互打保持老路（直接进按键态，靠 X-Voice-Menu 自己按键）。
            _menu = d.get("menu") if isinstance(d.get("menu"), dict) else {}
            try:
                _is_robot = identity.digits_of(to) in _robot_exts()
            except Exception:
                _is_robot = False
            if not _menu and not _is_robot:
                _menu = {"1": "收到"}
            _base = _strip_key_pledge(text).rstrip("。，！ ") if _menu else text
            _notice = (_base + "。" if _base else "") if _menu else text
            _notice = _notice[:200]
            _keys = _menu_keys(_menu, _base) if _menu else None
            # 对面是机器人：它也有一整套听清→判断→按键的流程，给它多几秒
            _to = 12.0 if _is_robot else 8.0
            _phase = _menu_phase(("请按键确认：" + _menu_line(_menu)) if _menu else "",
                                 _to) if _menu else None
            r = BOT.call_out(to, _notice, priority, job_id=job["job_id"],
                             keys=_keys, phase=_phase)
            if r.get("queued"):
                jobstore.mark_failed(job["job_id"], "quiet_hours")
                self._err(409, "quiet_hours", r.get("reason") or "这会儿不该打扰")
                return
            jobstore.mark_running(job["job_id"])
            self._ok(jobstore.public(jobstore.get(job["job_id"])), 202)
        elif self.path.startswith("/tune"):
            if not self._key_ok():
                self._err(401, "invalid_key", "凭据无效")
                return
            if (self.command or "").upper() == "POST":
                try:
                    d = json.loads(raw.decode() or "{}")
                except Exception as e:
                    self._send(400, "看不懂的 JSON：%s" % e)
                    return
                if not isinstance(d, dict) or not d:
                    self._send(400, "要一个非空对象，比如 {\"hangup_silence_sec\": 15}")
                    return
                try:
                    behave.set_many(d)
                except KeyError as e:
                    self._send(422, str(e).strip("'\""))
                    return
                except Exception as e:
                    self._send(500, "写不进去：%s" % e)
                    return
                log("tune 改了：", json.dumps(d, ensure_ascii=False)[:150])
                self._send(200, json.dumps(behave.report(), ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            self._send(200, json.dumps(behave.report(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/call"):
            try:
                d = json.loads(raw.decode())
                to = str(d.get("to", "")).strip()
                text = str(d.get("text", "")).strip()
            except Exception:
                to, text = "", ""
            if not to or not text:
                self._send(400, "需要 to 和 text")
                return
            _keys = d.get("keys") if isinstance(d.get("keys"), dict) else None
            _cb = str(d.get("callback") or "").strip()
            if _cb:
                ok, why = _file_url_ok(_cb)
                if not ok:
                    self._send(422, "callback 地址不收：%s" % why)
                    return
            try:
                r = BOT.call_out(to, text, str(d.get("priority", "normal")),
                                 keys=_keys, callback=_cb)
                self._send(200, json.dumps(r or {"queued": False}, ensure_ascii=False),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, "外呼失败：%s" % e)
        else:
            self._send(404, "not found")

    def log_message(self, fmt, *args):
        print("[voice] " + fmt % args, flush=True)


def main():
    _ensure_data_dirs()          # 先把数据目录里该有的子目录建齐，再起服务
    # 卡住时给个看现场的入口：docker exec fs-voice kill -USR1 1
    try:
        import faulthandler
        import signal
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    except Exception:
        pass
    _stale = jobstore.fail_stale()
    if _stale:
        log("上次没跑完的任务标为失败：%d 条" % _stale)
    BOT.start()
    time.sleep(1)
    log("HTTP 监听 %d" % HTTP_PORT)
    try:
        report("online", {"msg": "%s 上线（%s@%s）" % (VOICE_NAME, EXT, DOMAIN)})
    except Exception:
        pass
    threading.Thread(target=_task_watch_loop, daemon=True).start()
    threading.Thread(target=_reg_watch_loop, daemon=True).start()
    threading.Thread(target=_self_learn_loop, daemon=True).start()
    threading.Thread(target=_repair_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
