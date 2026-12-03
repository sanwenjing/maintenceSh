-- 语音助手主循环：接起 -> 提示音 -> 录音 -> 本机识别 -> 本机合成 -> 播放
-- 全部离线（whisper + piper），不依赖任何云端服务；最多 9 轮，对方挂断立刻退出。
local MAX_TURNS = 9
local HELLO = "/opt/voice/sounds/hello.wav"
local BEEP = "tone_stream://%(120,0,880)"
local TURN = "/opt/voice/bin/fs-pbx-voice-turn.sh"

local uuid = session:get_uuid()
freeswitch.consoleLog("NOTICE", "[ai] 进入语音助手 " .. uuid .. "\n")

session:answer()
session:sleep(300)
session:streamFile(HELLO)

for i = 1, MAX_TURNS do
  if not session:ready() then break end

  session:streamFile(BEEP)
  local base = "/tmp/ai/" .. uuid .. "_" .. i
  local wav = base .. ".wav"

  -- 录一句：最长 8 秒，静音 1.2 秒自动结束（对方不说话也不会卡死）
  local ok = pcall(function() session:recordFile(wav, 8, 300, 1200) end)
  if not ok then
    freeswitch.consoleLog("WARNING", "[ai] 录音失败，退出本轮\n")
    break
  end
  if not session:ready() then break end

  local probe = io.open(wav, "rb")
  if not probe then
    freeswitch.consoleLog("WARNING", "[ai] 没有录音文件，退出\n")
    break
  end
  probe:close()

  os.execute(TURN .. " " .. wav .. " >/dev/null 2>&1")

  local reply = base .. ".reply.wav"
  local f = io.open(reply, "rb")
  if f then
    f:close()
    session:streamFile(reply)
  end

  -- 说了“再见/挂断”就收线
  local h = io.open(base .. ".hangup", "r")
  if h then h:close() break end
end

session:hangup()
