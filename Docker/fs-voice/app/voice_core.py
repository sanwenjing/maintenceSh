#!/usr/bin/env python3
"""voice_core —— 本机离线中文 TTS / ASR 的薄封装。

TTS：piper（huayan 中文音色）合成，再用 sox 转成 8 kHz 单声道 16 bit（电话能直接播）。
ASR：传进来的是 8 kHz wav，先重采样到 16 kHz 再喂 whisper.cpp。

不联网、不需要密钥；每次调用用临时文件，用完就删。
"""
import json
import os
import time
import uuid
import re
import subprocess
import tempfile
import urllib.request
import wave

import zh

# ---------- 数字怎么念 ----------
# MeloTTS 拿到阿拉伯数字会吞字（实测「验证码4729」只剩「验证码」，「85」没声）。
# 合成前一律转成中文读法：年份/号码逐位，数量按习惯（18 -> 十八），小数读「点」。
_D = "零一二三四五六七八九"


def _cn_int(n):
    if n == 0:
        return "零"
    units = ["", "十", "百", "千", "万", "十万", "百万", "千万", "亿"]
    s = str(n)
    if len(s) > 9:
        return "".join(_D[int(x)] for x in s)
    out, zero = [], False
    L = len(s)
    for i, ch in enumerate(s):
        d = int(ch)
        pos = L - i - 1
        if d == 0:
            zero = True
            continue
        if zero and out:
            out.append("零")
        zero = False
        out.append(_D[d] + units[pos])
    t = "".join(out)
    return t[1:] if t.startswith("一十") else t


def _cn_num(txt):
    txt = str(txt or "")
    # 百分数先摘掉百分号，交给后面的小数/整数规则念数字：3.5% -> 百分之三点五
    txt = re.sub(r"(?<!\d)(\d+(?:\.\d+)?)\s*%", lambda m: "百分之" + m.group(1), txt)
    # 验证码/号码/分机这类逐位念
    txt = re.sub(r"(验证码|号码|电话|手机号|工单|订单号|单号|分机|身份证|尾号|号是)\s*([\d\s\-]{3,})",
                 lambda m: m.group(1) + "".join(_D[int(c)] for c in m.group(2) if c.isdigit()), txt)
    # 年份：2026年 -> 二零二六年
    txt = re.sub(r"(?<!\d)(1[89]\d{2}|20\d{2})(?=\s*年)",
                 lambda m: "".join(_D[int(c)] for c in m.group(1)), txt)
    # 月/日：12月4日 -> 十二月四日
    txt = re.sub(r"(?<!\d)(\d{1,2})(?=\s*月)", lambda m: _cn_int(int(m.group(1))), txt)
    txt = re.sub(r"(?<!\d)(\d{1,2})(?=\s*[日号])", lambda m: _cn_int(int(m.group(1))), txt)
    # 时刻：16:20 -> 十六点二十
    txt = re.sub(r"(?<!\d)(\d{1,2})[:：](\d{2})(?!\d)",
                 lambda m: _cn_int(int(m.group(1))) + "点" +
                 (("零" + _cn_int(int(m.group(2)))) if m.group(2).startswith("0")
                  else _cn_int(int(m.group(2)))), txt)
    # 小数：3.5 -> 三点五
    txt = re.sub(r"(?<!\d)(\d+)\.(\d+)",
                 lambda m: _cn_int(int(m.group(1))) + "点" + "".join(_D[int(c)] for c in m.group(2)), txt)

    # 其余整数
    txt = re.sub(r"(?<!\d)(\d+)(?!\d)", lambda m: _cn_int(int(m.group(1))), txt)
    return txt.replace("℃", "度").replace("°C", "度")


def _http_tts(text, out_wav, timeout=8.0):
    """远端 MeloTTS（sherpa-onnx 的 OpenAI 兼容接口），给的是 44.1k wav。"""
    payload = {"input": text, "response_format": "wav"}
    if TTS_REMOTE_MODEL:
        payload["model"] = TTS_REMOTE_MODEL
    if TTS_REMOTE_VOICE:
        payload["voice"] = TTS_REMOTE_VOICE
    hdr = {"Content-Type": "application/json"}
    if TTS_KEY:
        hdr["Authorization"] = "Bearer " + TTS_KEY
    req = urllib.request.Request(
        TTS_URL, method="POST", headers=hdr,
        data=json.dumps(payload).encode("utf-8"))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if len(data) < 1000:
        raise RuntimeError("返回太短 %d" % len(data))
    with open(out_wav, "wb") as f:
        f.write(data)
    return out_wav


MODEL = os.environ.get("FPBX_TTS_MODEL", "/opt/voice/models/piper-zh.onnx")
WHISPER = "/opt/voice/bin/whisper-cli"
# tiny 在电话 8k 上错得没边（"我姓王"能听成"(开拘)"），有 base 就用 base。
# 慢一点没关系，听错等于全盘白干。
_BASE = "/opt/voice/models/ggml-base-q5_1.bin"
_TINY = "/opt/voice/models/ggml-tiny-q5_1.bin"
WHISPER_MODEL = os.environ.get("VOICE_ASR_MODEL", "") or (_BASE if os.path.exists(_BASE) else _TINY)
TMP = os.environ.get("VOICE_TMP", "/opt/voice/tmp")
_HAS_LOCAL_ASR = os.path.exists(WHISPER) and os.path.exists(WHISPER_MODEL)
# 远端 SenseVoice（sherpa-onnx，OpenAI 兼容接口）。电话 8k wav 直接发，服务自己重采样。
# 实测 179 秒通话音 1.9 秒转完（rtf 0.01），而本机 whisper tiny 跑同样东西要 44 秒还听成"开拘"。
# 远端不通/超时就回落本地 whisper，不能让一通电话因为隔壁机器重启就哑掉。
ASR_URL = os.environ.get("VOICE_ASR_URL", "http://192.168.31.33:9100/v1/audio/transcriptions")
ASR_REMOTE_TIMEOUT = float(os.environ.get("VOICE_ASR_REMOTE_TIMEOUT", "5"))
# 远端 MeloTTS（vits-melo-tts-zh_en，44.1k），跟 ASR 同机。单句 200ms~1s，长句 rtf 0.26。
# 不通就回落本机 piper，模型放 data/models 挂着，不进镜像。
TTS_URL = os.environ.get("VOICE_TTS_URL", "http://192.168.31.33:9100/v1/audio/speech")
TTS_TIMEOUT = float(os.environ.get("VOICE_TTS_TIMEOUT", "8"))
# 远端那两个模型名：默认就是 9100 上现成的，改这里不用动代码。
# 注意 VOICE_ASR_MODEL 早有主人了（本地 whisper 的模型文件），所以远端另起名。
ASR_REMOTE_MODEL = os.environ.get("VOICE_ASR_REMOTE_MODEL", "sensevoice-small")
TTS_REMOTE_MODEL = os.environ.get("VOICE_TTS_MODEL", "")
TTS_REMOTE_VOICE = os.environ.get("VOICE_TTS_VOICE", "")
# 云端服务（硅基流动等 OpenAI 兼容接口）要带 Bearer key；自建 9100 不设这个，留空即可。
ASR_KEY = os.environ.get("VOICE_ASR_KEY", "").strip()
TTS_KEY = os.environ.get("VOICE_TTS_KEY", "").strip()
# 最近一次实际走的路：remote 还是 local。降级是静默发生的，得留下痕迹。
_LAST = {"asr": "", "asr_at": 0.0, "tts": "", "tts_at": 0.0}


def status():
    """现在配的是什么、上次实际走的哪条。给 /model 用。"""
    return {
        "asr": {
            "url": ASR_URL or "（未配，只走本机）",
            "model": ASR_REMOTE_MODEL,
            "timeout": ASR_REMOTE_TIMEOUT,
            "local_ready": bool(_HAS_LOCAL_ASR),
            "local_model": os.path.basename(WHISPER_MODEL or ""),
            "last": _LAST["asr"] or "（还没转过）",
        },
        "tts": {
            "url": TTS_URL or "（未配，只走本机）",
            "model": TTS_REMOTE_MODEL or "（用服务端默认）",
            "voice": TTS_REMOTE_VOICE or "（用服务端默认）",
            "timeout": TTS_TIMEOUT,
            "local_ready": bool(os.path.exists(MODEL) and os.path.exists(MODEL + ".json")),
            "local_model": os.path.basename(MODEL or ""),
            "last": _LAST["tts"] or "（还没合成过）",
        },
    }

_PIPER = {}


def _piper_ready():
    """本机 piper 兜底是可选件：镜像里可以不装模型和 onnxruntime。
    第一次真要用时才加载，装不上就返回 None，让上层把话说清楚。"""
    if _PIPER:
        return _PIPER
    if not (os.path.exists(MODEL) and os.path.exists(MODEL + ".json")):
        return None
    try:
        import numpy as np
        import onnxruntime as ort
        cfg = json.load(open(MODEL + ".json"))
        sess = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
        _PIPER.update({
            "np": np, "idmap": cfg["phoneme_id_map"], "pad": cfg["phoneme_id_map"].get("_", [0]),
            "sr": cfg["audio"]["sample_rate"], "sess": sess,
            "names": [i.name for i in sess.get_inputs()],
        })
    except Exception as e:
        print("[voice] 本机 piper 加载失败：%s" % str(e)[:60], flush=True)
        return None
    return _PIPER
_DIGITS = str.maketrans("0123456789", "零一二三四五六七八九")
# whisper 在静音/噪声段会背片尾词。这不是"听错"，这是"凭空造"，必须整句丢掉
HALLUCINATION = re.compile(
    r"点赞|订阅|转发|打赏|按赞|明镜|点点栏目|字幕|字幕组|感谢观看|谢谢观看|下期再见|"
    r"请不吝|支持一下|频道|观看|Amara|MBC|新闻|欢迎收看")


def _tmp(suffix=".wav"):
    os.makedirs(TMP, exist_ok=True)
    return tempfile.NamedTemporaryFile(suffix=suffix, dir=TMP, delete=False).name


def synthesize(text, rate=8000):
    """文本 -> 指定采样率的 wav（单声道 16 bit）。

    首选远端 MeloTTS（音色更自然，模型不占镜像）；远端不通就回落本机 piper，
    宁可声音差一点，也不能因为隔壁机器重启就哑掉。
    """
    text = zh.to_simplified(text or "")
    text = (text or "").strip()
    if not text:
        return b""
    text = _cn_num(text)

    out = _tmp(".out.wav")
    try:
        raw_http = _tmp(".http.wav")
        try:
            _http_tts(text, raw_http, TTS_TIMEOUT)
            subprocess.run(["sox", raw_http, "-r", str(rate), "-c", "1", "-b", "16", out],
                           capture_output=True)
            with open(out, "rb") as f:
                data = f.read()
            if data:
                _LAST.update(tts="remote:%s" % (TTS_REMOTE_MODEL or "服务端默认"),
                             tts_at=time.time())
                return data
        except Exception as e:
            print("[voice] 远端 TTS 不通（%s），回落本机 piper" % str(e)[:60], flush=True)
        finally:
            try:
                os.unlink(raw_http)
            except Exception:
                pass
        if _piper_ready() is None:
            _LAST.update(tts="none:远端不通且本机无 piper", tts_at=time.time())
            raise RuntimeError("远端 TTS 不通，本机没有 piper 兜底")
        _LAST.update(tts="local:piper", tts_at=time.time())
        return _piper(text, rate)
    finally:
        try:
            os.unlink(out)
        except Exception:
            pass


def _piper(text, rate=8000):
    """本机兜底合成（espeak-ng 出 IPA -> piper onnx）。"""
    P = _piper_ready()
    if P is None:
        raise RuntimeError("本机 piper 不可用")
    np, _idmap, _PAD, _SR, _sess, _names = (P["np"], P["idmap"], P["pad"], P["sr"],
                                            P["sess"], P["names"])
    ipa = subprocess.run(["espeak-ng", "-v", "cmn", "-q", "--ipa=1", text],
                         capture_output=True, text=True).stdout
    ipa = ipa.replace("_", "").replace("\u200d", "").replace("\n", " ").strip()

    ids = list(_idmap.get("^", []))
    for ch in ipa:
        if ch in _idmap and ch != "_":
            ids += _idmap[ch]
            ids += _PAD
        elif ch == " ":
            ids += _PAD
    ids += _idmap.get("$", [])

    x = np.array([ids], dtype=np.int64)
    xl = np.array([len(ids)], dtype=np.int64)
    # length_scale 1.2 放慢一点，电话 8k 下更清楚
    scales = np.array([0.667, 0.8, 1.2], dtype=np.float32)
    feed = {k: v for k, v in {"input": x, "input_lengths": xl, "scales": scales}.items() if k in _names}
    audio = np.squeeze(_sess.run(None, feed)[0]).astype(np.float32)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")

    raw = _tmp(".piper.wav")
    out = _tmp(".out.wav")
    try:
        with wave.open(raw, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(_SR)
            w.writeframes(pcm.tobytes())
        subprocess.run(["sox", raw, "-r", str(rate), "-c", "1", "-b", "16", out], capture_output=True)
        with open(out, "rb") as f:
            return f.read()
    finally:
        for p2 in (raw, out):
            try:
                os.unlink(p2)
            except OSError:
                pass


def _tidy(txt):
    """统一收拾识别结果：去字幕幻觉、去括号噪声、去空白、拦掉片尾词幻觉。"""
    txt = re.sub(r"[（(]\s*字幕[^）)]*[）)]", "", txt or "")
    txt = re.sub(r"[（(][A-Za-z\s:：]*[）)]", "", txt)
    txt = re.sub(r"\s+", "", txt).strip()
    txt = txt.strip("。.，, ")
    if HALLUCINATION.search(txt):
        return ""
    # 噪声段会被硬凑成一个字（实测"我.""I.""그."）。一个人的真话不会只有一个字，
    # 除非是这些应答词；其余单字一律当没听见，免得机器人念出一句莫名其妙的话。
    if len(txt) <= 1 and txt not in _ALLOW_SHORT:
        return ""
    return txt


_ALLOW_SHORT = set("嗯喂好是对不行啊哦走停那么有在到")


def _remote_asr(wav, timeout):
    """发给远端 SenseVoice。返回文本；连不上/超时抛异常，让上层回落本地。"""
    boundary = "----vcb%s" % uuid.uuid4().hex
    parts = []
    for k, v in (("model", ASR_REMOTE_MODEL), ("language", "zh"), ("response_format", "json")):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, k, v)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
                  "Content-Type: audio/wav\r\n\r\n" % boundary).encode())
    parts.append(wav)
    parts.append(("\r\n--%s--\r\n" % boundary).encode())
    body = b"".join(parts)
    hdr = {
        "Content-Type": "multipart/form-data; boundary=%s" % boundary,
        "Content-Length": str(len(body)),
    }
    if ASR_KEY:
        hdr["Authorization"] = "Bearer " + ASR_KEY
    req = urllib.request.Request(ASR_URL, data=body, method="POST", headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return data.get("text", "") or ""


def transcribe(wav_bytes):
    """8 kHz wav 字节 -> 文本。远端 SenseVoice 优先，本地 whisper 兜底。"""
    if ASR_URL:
        t0 = time.time()
        try:
            txt = _tidy(_remote_asr(wav_bytes, ASR_REMOTE_TIMEOUT))
            print("[voice] [asr] 远端 %0.2fs -> %r" % (time.time() - t0, txt), flush=True)
            _LAST.update(asr="remote:%s" % ASR_REMOTE_MODEL, asr_at=time.time())
            return txt
        except Exception as e:
            print("[voice] [asr] 远端不可用（%s），回落本地 whisper" % e, flush=True)
    _LAST.update(asr="local:%s" % os.path.basename(WHISPER_MODEL or "无"),
                 asr_at=time.time())
    return _local_transcribe(wav_bytes)


def _local_transcribe(wav_bytes):
    """本地 whisper.cpp 兜底：慢且不准，只在远端挂掉时用。"""
    # 2.11 起默认镜像不带本地 ASR（whisper-cli 和模型都不打）。
    # 没有二进制不是错误，是这一版的设计：老实返回空串，上层按"没听清"处理，
    # 绝不能让一通电话因为找不到 whisper 就抛异常退出。
    if not _HAS_LOCAL_ASR:
        print("[voice] [asr] 本机没装 whisper，这段算没听清", flush=True)
        return ""
    src = _tmp(".in.wav")
    dst = _tmp(".16k.wav")
    try:
        with open(src, "wb") as f:
            f.write(wav_bytes)
        subprocess.run(["sox", src, "-r", "16000", "-c", "1", "-b", "16", dst],
                       capture_output=True)
        # 这台机器是 i3-7100T，两核四线程，没有 AVX2。整段 38 秒录音要 44 秒才转完，
        # 所以：线程 2（物理核数）、单句不超过 10 秒、超时直接当没听清。
        try:
            out = subprocess.run([WHISPER, "-m", WHISPER_MODEL, "-l", "zh",
                                  "--prompt", "以下是普通话的句子，请用简体中文输出。",
                                  "-t", os.environ.get("VOICE_ASR_THREADS", "2"),
                                  "-bs", "1",
                                  "-f", dst, "-nt"],
                                 capture_output=True, text=True,
                                 timeout=float(os.environ.get("VOICE_ASR_TIMEOUT", "8"))).stdout
        except subprocess.TimeoutExpired:
            print("[voice] [asr] 本地转写超时，这段当没听清", flush=True)
            return ""
        return _tidy(out)
    finally:
        for p in (src, dst):
            try:
                os.unlink(p)
            except OSError:
                pass


def pcm_of_wav(wav_bytes):
    """wav 字节 -> (pcm bytes, sample_rate)；只取 data 段。"""
    with wave.open(__import__("io").BytesIO(wav_bytes), "rb") as w:
        return w.readframes(w.getnframes()), w.getframerate()
