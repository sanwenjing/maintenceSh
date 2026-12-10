# fs-voice 双实例说明

## 2.15（2026-12-09）：工具层收口 + 自学上岗

- 镜像：`repo.local.com/fs-voice:2.15`（= `2.14` 底座 + 新 `app/`，82.2MB），
  附加 tag `2.15-88888bb`；digest `sha256:ab9a643f…`。版本自述在 `/etc/voice-build.json`。
- 相对 2.14：收尾吐动作 JSON 时把话捞出来（不再整句丢、不再答「这句我没听清」）；
  提示词补「回声不当新问题再查一遍」「反问别照抄听不准的词」；
  待办重复让模型抽事项比、技能名对不上不硬答、机器人互打三护栏；
  自学闭环（换源、质检、连错自撤）。
- 两台容器仍跑 `2.14` + bind mount（`app/` 挂载即生效）；换镜像要先改 compose 再 `up -d`。

## 2.14（2026-12-09）：原生工具调用

两个实例都开 `VOICE_TOOL_MODE=1`，模型的工具调用走协议层（`tool_calls`），不再靠解析一行 JSON 猜意图。

- 工具表一张，电话 / 短信 / HTTP 三通道共用：`darling/toolbox.py`（注册 + 执行 + 留痕）、`darling/toolmind.py`（工具轮次循环）。
- 现有工具 6 个：`tasks_list` / `task_add` / `send_message` / `run_skill` / `remember` / `what_time`。
- 每次执行写 `data/toolcalls.jsonl`（时间、工具、参数、调用方、结果、耗时）。
- 准入检查 `GET /model`（要 key）：真发一个必须调工具的问题，不合格的模型不允许上岗。
- 镜像：`repo.local.com/fs-voice:2.14`（= `2.13` 底座 + 新 `app/`，81.5MB），
  同一 digest `sha256:022ac07d…` 也推到了 `registry.cn-hangzhou.aliyuncs.com/sanwenjing/fs-voice:2.14`。
- `.dockerignore` 已加：`app/**/*.bak.*`、`data/` 不进镜像。

同一份代码（`fs-voice/app/`，只读挂载），跑两个互不干扰的分机。**1.3 起是「达令」**：认人、建档、补槽、验码、回执都有。

## 达令（1.3）做了什么

- **认人**：来电号码查 `data/numbers.json` → `persons.json` → `profiles/<人>.json`，接通就叫得出称呼。
- **首通建档**：陌生人第一次打进来，只问三样（怎么称呼、什么时间方便接、我该怎么自称），问完落档案。
- **问题清单**：说"帮我订个餐厅"，就按槽位一个个问人数、时间、地点、预算、忌口；齐了先复述一遍再办。
- **两码授权**：查询码（宽松，只读）/ 支付码（3 次就锁），都靠拨号键输入，码只存哈希，不进日志。
- **回执**：通话结束落 `data/receipts.jsonl`，带已确认项、没问到项、原话、下一步。
- **原声**：通话音频同步存 `data/rec/*.wav`，识别错了能回去听。
- **时机**：外呼前先看免打扰（22:00-08:00、12:00-14:00）和当日次数上限，不能打就排队不硬打。

初始码可以在 `.env` 里给一次：`VOICE_QUERY_CODE` / `VOICE_EXECUTE_CODE`（落库即哈希，之后改码走 `POST /auth/set`，不走电话）。
主人号码可以对上档案：`VOICE_OWNER_NUMBER` + `VOICE_OWNER_NAME`。

## 两个实例

| 实例 | 目录 | 容器 | 分机 | 名字 | SIP 口 | HTTP 口 | RTP 段 | 角色 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 一 | `Docker/fs-voice` | `fs-voice` | 1004 | 小丽 | 5070 | 18090 | 40000-40099 | 外呼播报、任务通知 |
| 二 | `Docker/fs-voice2` | `fs-voice2` | 1005 | 小明 | 5076 | 18096 | 40200-40299 | 接活、记任务、回传 |

两个都注册到公网 PBX `frp.example.com`，都在 `auto` 模式下探测本机公网 IP 写进 SDP。

## 怎么改

- 改代码：改 `fs-voice/app/` 下的文件（含 `darling/` 包），`curl -X POST -H "Authorization: Bearer <key>" http://127.0.0.1:18090/reload` 生效（不要 `docker stop/kill`：compose 视为人工停止，不会自起）。
- 改名字：各目录 `.env` 里的 `VOICE_NAME`（电话里自报家门、任务回传都带这个名字）。
- 改分机/密码/端口：各目录 `.env`。
- 改"念完多久没人说话才挂断"：`SIP_HANGUP_SILENCE`（秒，默认 10；fs-voice 已设 20）。

## 任务与消息

- 任务表：`/opt/voice/data/tasks.jsonl`（容器内），宿主机在各自目录的 `data/`。
- 消息流水：`/opt/voice/data/inbox.jsonl`，事件类型 `online` / `task_new` / `task_done` / `call_end` / `profile_new` / `ticket_open` / `receipt`。
- 达令新增：`tickets/*.json`（工单，带进度游标）、`receipts.jsonl`（回执）、`audit/auth.jsonl`（授权审计，不含明文码）、`rec/`（原声）。
- 有 webhook 就在 `.env` 填 `VOICE_REPORT_URL`，事件会 POST 过去；留空只落文件。

## 等待时的声音（1.6 起：只有口播，没有底噪）

| 等待时长 | 放什么 |
| --- | --- |
| < 1.2 秒 | 什么都不放（这段时间人感知不到） |
| 1.2 秒起 | 仍然什么都不放（**1.6 起底噪默认关**，`VOICE_HOLD_DB=off`） |
| 6 秒起 | 一句"我查一下，稍等"（启动时已预热合成），说完回到静音 |

要恢复底噪：`VOICE_HOLD_DB=-40`。理由写在这儿——**底噪在电话里听着像电流声，用户第一次听就否了**，静音比"证明没断线"更重要。

## 组织与代理（1.4）

- 每人可有 `reports_to`（唯一上级）与 `authority`（额度）：`max_amount` / `can_commit` / `external_commit`。
- 每个动作先判四档：**auto**（直接干，留痕）/ **notify**（办完报一声）/ **ask**（要授权才动）/ **hold**（碰红线，不做）。
- 判据是后果不是身份：花不花钱、能不能撤回、有没有对外承诺、牵扯几个人。
- 请示带 TTL 与默认动作，到点没回就按最保守的那个处理，并回报“没等到您，按 X 处理了”。
- 审计：`data/org/journal.jsonl`（每个决定），`data/org/approvals.jsonl`（请示单）。
- 接口：`GET /approvals` 待批清单，`POST /approvals/approve {"id":"A001","by":"p_x","action":"approve|reject"}`。

## HTTP 接口

```
GET  /status          -> 名字、分机、注册状态、待办数
GET  /tasks           -> 任务列表
GET  /inbox           -> 最近 100 条消息
GET  /persons         -> 号码表 + 人名表
GET  /profile?id=...  -> 某个人的档案与两码状态
GET  /tickets         -> 所有工单
GET  /receipts        -> 最近 100 条回执
POST /tasks           {"text":"..."}          新建任务
POST /tasks/done      {"id":"T001","result":"..."}  标记完成
POST /auth/set        {"person":"p_1005","type":"query","code":"123456"}  设码（只走后台）
POST /persons         {"number":"1005","person":"p_1005"}  号码绑人
POST /call            {"to":"1001","text":"...","priority":"normal"}    外呼播报
POST /tts  /asr                                语音合成/识别
```


## 2.17（2026-12-10）：按键、看图、不再掉兜底

- **带内按键**：网关不把 DTMF 转成 RFC2833 时（真机实测 pjsua 的 `onDtmfDigit` 一次都没响过），
  从音频里自己认双音（`DTMFDetect`）：两路音同时占优、连着 60 毫秒算一个键，松开才能按下一个。
  真机 1/2/0 全认对；拿真人说话录音做反向测试，零误报。
- **呼出时可带按键表**：`POST /call {"to","text","keys":{"0":{"event","tag","say","hangup"}},"callback"}`。
  按下键 → 写 `data/keyevents.jsonl` → POST 回调用方 → 念 `say` 那句 → `hangup` 为真则念完再挂。
  也可 `GET /keyevents?limit=20` 轮询。
- **账本里请他按键**：模型拿不准时调 `ask_keys`，念一遍要记的事，按 1 才真去记账、按 2 改、按 0 不记；
  不按一律不记。
- **看图**：`vision.py` 默认跟主模型走（`VOICE_LLM_URL/MODEL/KEY`），启动自检一次"收不收图"，
  收就把图交给同一个脑子回话；`/model` 里能看 `vision: true`。
- **空回合不再掉兜底**：模型某轮什么有效内容都不给时先催一次，连着两次才说"刚才这句我没接住"，
  不再冒出"这个我查了，没找到可靠的说法，就不瞎猜了"。
- 修：`_rec_groom` 过去在自省循环里调的是 HTTP 处理器上的方法，每天都报
  `'Bot' object has no attribute '_rec_groom'`，等于录音清理从没真跑过。

## 已知问题

- 被叫是那台 FlyingVoice ATA（1001/1002）时，PBX 在接听瞬间返回 `500 No session set by user`；
  同样的一通从 1004 打到 1005（另一个 bot）是正常的 `200 / CONFIRMED`，而且 1005 能听清并识别 1004 说的话，
  所以媒体链路没问题，故障只在 ATA 被叫那一侧。
- whisper 在这台机器上受 CPU 抢占影响，一句话识别从 3 秒到 50 秒不等；已经用 `-t 4 -bs 1` 压过一次，
  真要稳定还得把 voice 搬到独立的机器上。

## 行为参数（data/tune.json）

部署身份和地址在 compose/.env（分机号、密码、语音服务地址、大模型）。
"这台机器现场该怎么表现"在 `data/tune.json`：免打扰时段 `quiet_hours`、
通话硬上限 `call_hard_max_sec`、静默挂断 `hangup_silence_sec`、录音保留
`rec_keep_hours`、收发去重 `sms_dedupe_sec`/`send_dedupe_sec`、记忆条数
`memory_recent`/`history_len`、工具轮数 `max_tool_rounds`、互打 `peer_*`、
自学节奏 `learn_*`、agent 模式 `agent_loop` 等，共 23 个键。

优先级：环境变量 > tune.json > 代码默认（behave.DEFAULT）。
读：`GET /tune`（带 api_key），会同时告诉你每个值来自 env、tune.json 还是默认。
改：`POST /tune {"hangup_silence_sec":15}`，只收认识的键，不认识返回 422。
`agent_loop`、`task_tick_sec` 是开机读的，改完要 `POST /reload?force=1`；
其余下一次调用即生效。`/model` 里的 `tune` 段就是这一份。
