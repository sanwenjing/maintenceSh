import json, os, re, subprocess, sys, wave
import numpy as np
import onnxruntime as ort

# 中文音色：piper 的 zh_CN-huayan-medium（VITS，22050Hz）。
# 不依赖 piper 二进制，直接用 onnxruntime 推理。
#
# 关键坑：piper 的约定是「每个音素后面都跟一个 pad」，句首加 ^、句尾加 $。
# 少了这个 pad，合成出来是一串糊音（实测“你好我是语音助手”会被识别成乱码）。
BASE = os.environ.get("FPBX_TTS_MODEL", "/opt/voice/models/piper-zh.onnx")
MODEL = BASE
CFG = BASE + ".json"
text = sys.argv[1] if len(sys.argv) > 1 else "任务已经完成"
out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/piper.wav"

# 阿拉伯数字直接念会被当成英文（9000→“nine thousand”那味儿，实测听成“9000亿”），
# 统一按中文数字逐位念，电话号码、时长、几点都适用。
_DIGITS = str.maketrans("0123456789", "零一二三四五六七八九")
text = text.translate(_DIGITS)

cfg = json.load(open(CFG))
idmap = cfg["phoneme_id_map"]
sr = cfg["audio"]["sample_rate"]
PAD = idmap.get("_", [0])

# 普通话音素：espeak-ng 出 IPA（--ipa=1 用下划线分隔音节），再去掉分隔符
ipa = subprocess.run(["espeak-ng", "-v", "cmn", "-q", "--ipa=1", text],
                     capture_output=True, text=True).stdout
ipa = ipa.replace("_", "").replace("\u200d", "").replace("\n", " ").strip()

ids = list(idmap.get("^", []))
for ch in ipa:
    if ch in idmap and ch != "_":
        ids.extend(idmap[ch])
        ids.extend(PAD)
    elif ch == " ":
        ids.extend(PAD)
ids.extend(idmap.get("$", []))

x = np.array([ids], dtype=np.int64)
xlen = np.array([len(ids)], dtype=np.int64)
scales = np.array([0.667, 0.8, 1.2], dtype=np.float32)   # noise / noise_w / length
sess = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
names = [i.name for i in sess.get_inputs()]
feed = {k: v for k, v in {"input": x, "input_lengths": xlen, "scales": scales}.items() if k in names}
audio = np.squeeze(sess.run(None, feed)[0]).astype(np.float32)
pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
with wave.open(out, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(pcm.tobytes())
