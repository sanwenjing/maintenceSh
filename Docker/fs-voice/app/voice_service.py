#!/usr/bin/env python3
"""fs-voice —— 中文 ASR + TTS 的独立服务（全部本机，不联网）。

接口：
  GET  /health                     -> "ok"
  POST /tts   {"text":"..."}       -> audio/wav
  POST /asr   <wav 原始字节>        -> text/plain

设计原则：
  * 不依赖任何云服务、密钥；
  * 每个请求用临时文件，处理完立刻删，不攒垃圾；
  * 单进程串行处理（这台机器只有 4 核，并发只会互相拖慢）。
"""
import json
import os
import re
import subprocess
import tempfile
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np
import onnxruntime as ort

MODEL = os.environ.get("FPBX_TTS_MODEL", "/opt/voice/models/piper-zh.onnx")
WHISPER = "/opt/voice/bin/whisper-cli"
WHISPER_MODEL = "/opt/voice/models/ggml-tiny-q5_1.bin"
# 老入口：原来读 VOICE_PORT，跟 HTTP_PORT 是两个名字一回事，现在统一认 HTTP_PORT。
PORT = int(os.environ.get("HTTP_PORT") or os.environ.get("VOICE_PORT") or "18090")
TMP = os.environ.get("VOICE_TMP", "/opt/voice/tmp")

_cfg = json.load(open(MODEL + ".json"))
_idmap = _cfg["phoneme_id_map"]
_PAD = _idmap.get("_", [0])
_SR = _cfg["audio"]["sample_rate"]
_sess = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
_names = [i.name for i in _sess.get_inputs()]
_DIGITS = str.maketrans("0123456789", "零一二三四五六七八九")


def synthesize(text: str) -> bytes:
    """文本 -> wav 字节。数字按中文念，语速 1.2（电话 8k 下更清楚）。"""
    text = text.translate(_DIGITS)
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
    scales = np.array([0.667, 0.8, 1.2], dtype=np.float32)
    feed = {k: v for k, v in {"input": x, "input_lengths": xl, "scales": scales}.items() if k in _names}
    audio = np.squeeze(_sess.run(None, feed)[0]).astype(np.float32)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")

    with tempfile.NamedTemporaryFile(suffix=".wav", dir=TMP, delete=False) as f:
        path = f.name
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_SR)
        w.writeframes(pcm.tobytes())
    try:
        with open(path, "rb") as f:
            return f.read()
    finally:
        os.unlink(path)


def transcribe(wav_bytes: bytes) -> str:
    """wav 字节 -> 文本。电话是 8k，先统一成 16k 单声道。"""
    src = tempfile.NamedTemporaryFile(suffix=".wav", dir=TMP, delete=False).name
    dst = tempfile.NamedTemporaryFile(suffix=".16k.wav", dir=TMP, delete=False).name
    try:
        with open(src, "wb") as f:
            f.write(wav_bytes)
        subprocess.run(["sox", src, "-r", "16000", "-c", "1", "-b", "16", dst],
                       capture_output=True)
        out = subprocess.run([WHISPER, "-m", WHISPER_MODEL, "-l", "zh",
                              "--prompt", "以下是普通话的句子，请用简体中文输出。",
                              "-f", dst, "-nt"],
                             capture_output=True, text=True).stdout
        return re.sub(r"\s+", "", out).strip()
    finally:
        for p in (src, dst):
            try:
                os.unlink(p)
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, "ok")
        else:
            self._send(404, "not found")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""

        if self.path.startswith("/tts"):
            try:
                text = json.loads(raw.decode("utf-8")).get("text", "").strip()
            except Exception:
                text = ""
            if not text:
                self._send(400, "缺少 text")
                return
            try:
                wav = synthesize(text[:500])
                self._send(200, wav, "audio/wav")
            except Exception as e:
                self._send(500, "合成失败：%s" % e)

        elif self.path.startswith("/asr"):
            if not raw:
                self._send(400, "缺少音频")
                return
            try:
                self._send(200, transcribe(raw))
            except Exception as e:
                self._send(500, "识别失败：%s" % e)
        else:
            self._send(404, "not found")

    def log_message(self, fmt, *args):
        print("[voice] " + fmt % args, flush=True)


if __name__ == "__main__":
    os.makedirs(TMP, exist_ok=True)
    print("[voice] 监听 0.0.0.0:%d，模型 %s" % (PORT, MODEL), flush=True)
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
