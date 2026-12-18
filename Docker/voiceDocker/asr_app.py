"""SenseVoice ASR + MeloTTS TTS service (sherpa-onnx, CPU).

One process, one port (9100), two models:
  SenseVoiceSmall int8  -> speech to text
  vits-melo-tts-zh_en   -> text to speech (44.1kHz, zh + en)

Endpoints:
  POST /v1/audio/transcriptions     ASR (OpenAI compatible)
  POST /v1/audio/speech             TTS (OpenAI compatible)
  POST /v1/audio/chat/completions   ASR -> llama.cpp -> optional TTS
  GET  /v1/models
  GET  /healthz
"""
import io
import os
import re
import subprocess
import tempfile
import threading
import time

import numpy as np
import requests
import sherpa_onnx
import soundfile as sf
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response

MODEL_DIR = os.environ.get("ASR_MODEL_DIR", "/opt/sensevoice/models/sense-voice")
VAD_MODEL = os.environ.get("ASR_VAD_MODEL", "/opt/sensevoice/models/vad/silero_vad.onnx")
TTS_DIR = os.environ.get("TTS_MODEL_DIR", "/opt/sensevoice/models/tts")
ASR_THREADS = int(os.environ.get("ASR_THREADS", "8"))
TTS_THREADS = int(os.environ.get("TTS_THREADS", "4"))
LLM_BASE = os.environ.get("LLM_BASE", "http://127.0.0.1:18181/v1")
LLM_MODEL = os.environ.get("LLM_MODEL", "deepseek-v4-pro-9b-heretic")
MAX_TTS_CHARS = int(os.environ.get("MAX_TTS_CHARS", "2000"))
TTS_NORMALIZE = os.environ.get("TTS_NORMALIZE", "1") == "1"
SAMPLE_RATE = 16000
SHORT_LIMIT = 28 * SAMPLE_RATE

TAG_RE = re.compile(r"<\|[^|]*\|>")
SENT_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")

app = FastAPI(title="SenseVoice ASR + MeloTTS", version="2.0")

# ---------------- ASR ----------------
_t0 = time.time()
recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
    model=os.path.join(MODEL_DIR, "model.int8.onnx"),
    tokens=os.path.join(MODEL_DIR, "tokens.txt"),
    num_threads=ASR_THREADS,
    sample_rate=SAMPLE_RATE,
    feature_dim=80,
    decoding_method="greedy_search",
    provider="cpu",
    language="",
    use_itn=True,
    debug=False,
)
ASR_LOAD_SEC = round(time.time() - _t0, 2)

# ---------------- TTS ----------------
_tts = None
TTS_ERR = None
TTS_LOAD_SEC = None
_tts_lock = threading.Lock()
try:
    _t1 = time.time()
    _tts_cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=os.path.join(TTS_DIR, "model.onnx"),
                lexicon=os.path.join(TTS_DIR, "lexicon.txt"),
                tokens=os.path.join(TTS_DIR, "tokens.txt"),
                dict_dir=os.path.join(TTS_DIR, "dict"),
            ),
            num_threads=TTS_THREADS,
            provider="cpu",
            debug=False,
        ),
        max_num_sentences=1,
    )
    _tts = sherpa_onnx.OfflineTts(_tts_cfg)
    TTS_LOAD_SEC = round(time.time() - _t1, 2)
except Exception as e:  # TTS failure must not take ASR down
    TTS_ERR = f"{type(e).__name__}: {e}"


# ---------------- ASR helpers ----------------
def _clean(text: str) -> str:
    return TAG_RE.sub("", text or "").strip()


def _to_pcm(src_path: str):
    out = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-i", src_path, "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "wav", out],
            check=True, capture_output=True, timeout=120,
        )
        samples, _ = sf.read(out, dtype="float32")
    except subprocess.CalledProcessError as e:
        raise HTTPException(400, f"audio decode failed: {e.stderr.decode()[:300]}")
    finally:
        if os.path.exists(out):
            os.unlink(out)
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    return samples, SAMPLE_RATE


def _vad_split(samples):
    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = VAD_MODEL
    config.silero_vad.threshold = 0.5
    config.silero_vad.min_silence_duration = 0.25
    config.silero_vad.min_speech_duration = 0.25
    config.silero_vad.max_speech_duration = 20
    config.sample_rate = SAMPLE_RATE
    config.num_threads = 1
    config.provider = "cpu"
    vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=300)

    segs, win = [], 512
    for i in range(0, len(samples), win):
        chunk = samples[i:i + win]
        if len(chunk) < win:
            chunk = np.pad(chunk, (0, win - len(chunk)))
        vad.accept_waveform(chunk)
        while not vad.empty():
            s = vad.front
            segs.append((s.start / SAMPLE_RATE, np.array(s.samples, dtype=np.float32)))
            vad.pop()
    vad.flush()
    while not vad.empty():
        s = vad.front
        segs.append((s.start / SAMPLE_RATE, np.array(s.samples, dtype=np.float32)))
        vad.pop()
    return segs


def _recognize(samples) -> str:
    stream = recognizer.create_stream()
    stream.accept_waveform(SAMPLE_RATE, samples)
    recognizer.decode_stream(stream)
    return _clean(stream.result.text)


def _transcribe(samples):
    duration = len(samples) / SAMPLE_RATE
    if len(samples) <= SHORT_LIMIT:
        text = _recognize(samples)
        return text, [(0.0, round(duration, 2), text)], duration
    segs = _vad_split(samples)
    if not segs:
        return "", [], duration
    out = []
    for start, s in segs:
        t = _recognize(s)
        if t:
            out.append((round(start, 2), round(start + len(s) / SAMPLE_RATE, 2), t))
    return "".join(x[2] for x in out), out, duration


# ---------------- TTS helpers ----------------
def _split_for_tts(text: str, max_len: int = 110):
    parts = [p.strip() for p in SENT_RE.findall(text) if p.strip()]
    out = []
    for p in parts:
        while len(p) > max_len:
            idx = max(p.rfind("，", 0, max_len), p.rfind(",", 0, max_len), p.rfind("、", 0, max_len))
            if idx <= 0:
                idx = max_len - 1
            out.append(p[:idx + 1])
            p = p[idx + 1:]
        if p:
            out.append(p)
    return out


def _synthesize(text: str, speed: float = 1.0):
    if _tts is None:
        raise HTTPException(503, f"tts not available: {TTS_ERR}")
    chunks, sr = [], None
    with _tts_lock:  # OfflineTts keeps internal state, must be serialized
        for piece in _split_for_tts(text):
            audio = _tts.generate(piece, sid=0, speed=speed)
            sr = audio.sample_rate
            chunks.append(np.asarray(audio.samples, dtype=np.float32))
    if not chunks:
        raise HTTPException(422, "nothing to synthesize")
    samples = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
    # MeloTTS output peaks around -8 dBFS; lift to -1 dBFS for consistent loudness
    if TTS_NORMALIZE:
        peak = float(np.abs(samples).max())
        if peak > 1e-6:
            samples = (samples * (0.89 / peak)).astype(np.float32)
    return samples, sr


def _wav_bytes(samples, sr):
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _encode(samples, sr, fmt: str):
    if fmt in ("wav", None, ""):
        return _wav_bytes(samples, sr), "audio/wav"
    if fmt == "pcm":
        return (samples * 32767).astype("<i2").tobytes(), "audio/L16"
    wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
    try:
        with open(wav, "wb") as f:
            f.write(_wav_bytes(samples, sr))
        codec = {"mp3": ["-codec:a", "libmp3lame", "-b:a", "128k", "-f", "mp3"],
                 "opus": ["-codec:a", "libopus", "-b:a", "32k", "-f", "ogg"],
                 "aac": ["-codec:a", "aac", "-b:a", "128k", "-f", "adts"]}.get(fmt)
        if not codec:
            raise HTTPException(400, f"unsupported response_format: {fmt}")
        p = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                            "-y", "-i", wav] + codec + ["pipe:1"],
                           capture_output=True, check=True, timeout=120)
        return p.stdout, {"mp3": "audio/mpeg", "opus": "audio/ogg", "aac": "audio/aac"}[fmt]
    finally:
        if os.path.exists(wav):
            os.unlink(wav)


# ---------------- routes ----------------
@app.get("/healthz")
def healthz():
    return {
        "status": "ok",
        "engine": "sherpa-onnx",
        "asr": {"model": "SenseVoiceSmall-int8", "threads": ASR_THREADS, "load_sec": ASR_LOAD_SEC},
        "tts": {
            "model": "vits-melo-tts-zh_en",
            "threads": TTS_THREADS,
            "sample_rate": getattr(_tts, "sample_rate", None) if _tts else None,
            "load_sec": TTS_LOAD_SEC,
            "error": TTS_ERR,
        },
        "runtime_sec": round(time.time() - _t0, 1),
    }


@app.get("/v1/models")
def models():
    data = [{"id": "sensevoice-small", "object": "model", "owned_by": "iic",
             "capabilities": ["transcription"]}]
    if _tts is not None:
        data.append({"id": "melo-tts-zh", "object": "model", "owned_by": "myshell",
                     "capabilities": ["speech"]})
    return {"object": "list", "data": data}


@app.post("/v1/audio/transcriptions")
def transcriptions(
    file: UploadFile = File(...),
    model: str = Form("sensevoice-small"),
    language: str = Form("auto"),
    response_format: str = Form("json"),
    temperature: float = Form(0.0),
    prompt: str = Form(None),
):
    suffix = os.path.splitext(file.filename or "a.wav")[1] or ".wav"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(file.file.read())
        tmp.close()
        t = time.time()
        samples, _ = _to_pcm(tmp.name)
        text, segs, duration = _transcribe(samples)
        cost = round(time.time() - t, 3)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)

    if response_format == "text":
        return PlainTextResponse(text)
    if response_format == "verbose_json":
        return JSONResponse({
            "task": "transcribe",
            "language": language,
            "duration": round(duration, 2),
            "text": text,
            "segments": [{"id": i, "start": s, "end": e, "text": x} for i, (s, e, x) in enumerate(segs)],
            "x_metrics": {"infer_sec": cost, "rtf": round(cost / max(duration, 1e-6), 3)},
        })
    return {"text": text, "x_metrics": {"infer_sec": cost, "rtf": round(cost / max(duration, 1e-6), 3)}}


@app.post("/v1/audio/speech")
def speech(payload: dict):
    text = (payload.get("input") or "").strip()
    if not text:
        raise HTTPException(422, "input is empty")
    if len(text) > MAX_TTS_CHARS:
        raise HTTPException(413, f"input too long: {len(text)} > {MAX_TTS_CHARS} chars, split it first")

    speed = float(payload.get("speed", 1.0) or 1.0)
    fmt = (payload.get("response_format") or "wav").lower()
    t = time.time()
    samples, sr = _synthesize(text, speed=speed)
    audio_sec = len(samples) / sr
    cost = round(time.time() - t, 3)
    body, mime = _encode(samples, sr, fmt)
    return Response(
        content=body,
        media_type=mime,
        headers={
            "X-Audio-Seconds": f"{audio_sec:.2f}",
            "X-Infer-Seconds": f"{cost}",
            "X-RTF": f"{cost / max(audio_sec, 1e-6):.3f}",
            "Content-Disposition": f'inline; filename="speech.{fmt}"',
        },
    )


@app.post("/v1/audio/chat/completions")
def audio_chat(
    file: UploadFile = File(...),
    system: str = Form("你是一个简洁、准确的中文助手。"),
    prompt: str = Form(""),
    max_tokens: int = Form(512),
    tts: bool = Form(False),
):
    """speech -> text -> llama.cpp -> answer (optionally -> speech)."""
    suffix = os.path.splitext(file.filename or "a.wav")[1] or ".wav"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(file.file.read())
        tmp.close()
        t0 = time.time()
        samples, _ = _to_pcm(tmp.name)
        text, _, duration = _transcribe(samples)
        asr_sec = round(time.time() - t0, 3)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)

    if not text:
        raise HTTPException(422, "no speech recognized")

    user_msg = text if not prompt else f"{prompt}\n\n{text}"
    t1 = time.time()
    try:
        r = requests.post(
            f"{LLM_BASE}/chat/completions",
            json={"model": LLM_MODEL,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user_msg}],
                  "max_tokens": max_tokens, "temperature": 0.6, "stream": False},
            timeout=300,
        )
        r.raise_for_status()
        answer = r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        raise HTTPException(502, f"llm call failed: {e}")
    llm_sec = round(time.time() - t1, 3)

    out = {"text": text, "answer": answer, "model": LLM_MODEL,
           "x_metrics": {"audio_sec": round(duration, 2), "asr_sec": asr_sec, "llm_sec": llm_sec}}
    if tts and _tts is not None:
        t2 = time.time()
        s, sr = _synthesize(answer[:MAX_TTS_CHARS])
        b, _ = _encode(s, sr, "wav")
        import base64
        out["audio_wav_base64"] = base64.b64encode(b).decode()
        out["x_metrics"]["tts_sec"] = round(time.time() - t2, 3)
    return out
