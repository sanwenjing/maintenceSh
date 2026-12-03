#!/bin/sh
# fs-pbx-voice-turn —— 一通电话里的一轮：录音 -> 识别 -> 想 -> 合成回复
# 用法：fs-pbx-voice-turn.sh <输入wav>   （输出 <输入去掉.wav>.reply.wav 和识别文本）
set -u
IN="$1"
[ -f "$IN" ] || exit 1
BASE="${IN%.wav}"
REPLY="${BASE}.reply.wav"
W16="${BASE}.16k.wav"

# 1) 采样率归一（电话是 8k，whisper 要 16k 单声道）
sox "$IN" -r 16000 -c 1 -b 16 "$W16" 2>/dev/null || cp "$IN" "$W16"

# 2) 识别
TEXT=$(/opt/voice/bin/whisper-cli -m /opt/voice/models/ggml-tiny-q5_1.bin -l zh \
        --prompt "以下是普通话的句子，请用简体中文输出。" -f "$W16" -nt 2>/dev/null | tr -d '\n' | sed 's/^ *//;s/ *$//')
echo "HEARD: $TEXT" >&2

# 3) 简单意图
LOWER=$(echo "$TEXT" | tr -d ' ，。！？、,')
if [ -z "$TEXT" ]; then
  SAY="我没听清，请再说一遍。"
elif echo "$LOWER" | grep -qE "挂断|再见|拜拜|结束通话|没事了"; then
  SAY="好的，有需要再打给我，再见。"
  : > "${BASE}.hangup"
  echo "HANGUP" >&2
elif echo "$LOWER" | grep -qE "几点|什么时间|现在时间"; then
  SAY="现在时间，$(date '+%H点%M分')。"
elif echo "$LOWER" | grep -qE "话单|通话记录|谁打过|通话列表"; then
  LIST=$(PGPASSWORD=${FPBX_DB_PASS:-fpbx_local_only} psql -h 127.0.0.1 -U ${FPBX_DB_USER:-fusionpbx} -d ${FPBX_DB_NAME:-fusionpbx} -tA -c \
    "select caller_id_number||' 打给 '||destination_number from v_xml_cdr order by start_stamp desc limit 3" 2>/dev/null | tr '\n' '，')
  if [ -n "$LIST" ]; then SAY="最近的通话是：$LIST。"; else SAY="暂时没有通话记录。"; fi
else
  SAY="你说的是：$TEXT。我是语音助手，目前可以报时间、报通话记录，说再见就挂断。"
fi
echo "SAY: $SAY" >&2

# 4) 合成（piper 中文音色，离线）
python3 /opt/voice/bin/piper_tts.py "$SAY" "$REPLY" >/dev/null 2>&1 || \
  espeak-ng -v cmn -s 160 -w "$REPLY" "$SAY" 2>/dev/null
[ -f "$REPLY" ] || exit 1
echo "$SAY"
