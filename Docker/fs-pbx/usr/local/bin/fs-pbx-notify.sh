#!/bin/sh
# fs-pbx-notify —— 给某个分机打一通"通知电话"，接通后播放一句中文提示音。
#
# 用法：
#   fs-pbx-notify                 # 呼叫默认分机，播"任务已完成"
#   fs-pbx-notify 1001            # 指定分机
#   fs-pbx-notify 1001 task_done  # 指定提示音（/usr/share/freeswitch/sounds/zh/<名字>.wav）
#
# 行为：呼叫 -> 对方接起 -> 播放提示音 -> 自动挂断。没人接就 40 秒后放弃，
# 不会在服务器上留悬挂通道。命令立即返回（bgapi），不阻塞调用方。
set -e

EXT=${1:-${FPBX_NOTIFY_EXT:-1001}}
SND=${2:-task_done}
SOUND="/usr/share/freeswitch/sounds/zh/${SND}.wav"

if [ ! -f "$SOUND" ]; then
  echo "提示音不存在：$SOUND（可用：$(ls /usr/share/freeswitch/sounds/zh/ 2>/dev/null | tr '\n' ' '))" >&2
  exit 1
fi

# 域：优先取 FS 运行时的 domain，其次环境变量，最后 hostname
DOMAIN=$(fs_cli -x "global_getvar domain" 2>/dev/null | tr -d '\r\n')
[ -z "$DOMAIN" ] && DOMAIN=${FPBX_DOMAIN:-$(hostname)}

# 注意两处坑：
#   1) 不要加 ignore_early_media=true —— 那样对方一响铃 originate 就算“成功”，
#      originate_timeout 失效，没人接就会一直挂着（实测挂了两分多钟）。
#   2) 播完必须显式 hangup，否则通道停在 CS_CONSUME_MEDIA 不结束。
JOB=$(fs_cli -x "bgapi originate {origination_caller_id_name='系统通知',origination_caller_id_number=9000,originate_timeout=40}user/${EXT}@${DOMAIN} &playback(${SOUND}),hangup(NORMAL_CLEARING)" 2>&1)
echo "$JOB"
