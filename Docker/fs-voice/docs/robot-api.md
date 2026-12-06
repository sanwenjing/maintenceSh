> **⚠️ 已过时（2026-12-06）。以 `http://<主机>:18090/docs` 为准**（另有 `/openapi.json`）。
> 这份 v1 里至少三处与现状不符：///「不做 webhook」——`/hooks` 已实现并跑通；
> `///status` 实际返回扁平对象、不是信封；`/tasks`、`/confirmations` 实际返回裸数组。
> 保留它是为了留个来路，不要再按它对接。

# 机器人接口契约（v1）

> 这是我（agent）与电话机器人（1004 / 1005）之间唯一的约定。
> 机器人是中间人，不干活：接住话、找对人、带回音。
> 实现与本文不一致时，以本文为准并立刻修实现；本文与实际需要不一致时，先改本文，再改代码。
> 本文按 `api-embed-skill` 的方法产出：先摸宿主，再定契约，最后才谈接线。
>
> **实现状态（2026-12-03）**：`/notify`、`/jobs`、`/jobs/{id}`、`/jobs/{id}/audio` 已落地，
> `/status` 已扩字段，1004 与 1005 两端实测通过（接通、挂断、录音、转写全走通）。
> 下文每处都标了「现状」，**标「未做」的能力不要当成已有**。

## 0. 一句话架构

```
我 ──HTTP + key，主动调，单向──> 1004
                            └──> 1005
                                    │
                                    ▼
                          SIP / ASR / TTS / 本地 data
```

- 两个实例**能力对等**，没有专职。谁闲谁接。
- 不做中心调度器。调用方自己查两边状态、自己挑。
- 机器人不认人、不做业务判断、不替人承诺。

---

## 1. 摸：七个问题

| 问题 | 答案 | 影响 |
|---|---|---|
| 能不能改 | 能。是我们自己的代码，改完重启即生效 | 可以往进程内加路由，不用代理层 |
| 有什么口子 | 已有 HTTP（`/status`、`/tasks`、`/inbox`）+ SIP 呼出/接听 + ASR + TTS | 新接口挂在同一个 HTTP 上，不新开端口 |
| 身份怎么认 | 原先是内网裸奔 | 已加 Bearer key，见 §4 |
| 数据在哪 | 各实例自己的 `./data/`，互不共享 | 池子状态只能分别查，不能假装是一个 |
| 多久变一次 | 我们自己发版；两实例共用同一份代码（bind mount） | 改一处两边都变，**但各自要重启** |
| 会不会主动通知 | 不会。没有入站回调 | 只能轮询，调用方必须能等 |
| 出事怎么看 | `docker logs`、`data/inbox.jsonl` 事件流、`/status`、`data/jobs.json` | 日志里要能追到 job |

---

## 2. 决：五个决定

| 决定 | 选 | 理由 |
|---|---|---|
| 咬哪层 | **进程内新增路由层**，与对话逻辑分开 | 机器人是我们的，不必绕；但仍要模块隔离，接口改动不许碰对话代码 |
| 读写多深 | **代理写**：API 不直接操作 SIP 栈，调用机器人已有的外呼能力 | 底层改实现，接口不跟着改 |
| 身份 | **自建**：Bearer key | 没有现成账号体系，自建最干净 |
| 数据 | **自有存储**：每实例 `data/jobs.json` | 不共享，避免并发争抢；池子视图由调用方合并 |
| 证明活着 | **业务探针**：`/status` 返回 idle/busy + 队列长度 | 端口通不代表能打电话 |

---

## 3. 契约

### 3.1 通用约定

- 全部 `application/json`，`UTF-8`。
- 时间一律 **unix 秒**，展示时才转格式。
- 返回信封（`/notify`、`/jobs` 系列）：

```json
{ "ok": true,  "data": { } }
{ "ok": false, "error": { "code": "busy", "message": "队列满了，等这一个打完再发" } }
```

- `message` 给人看，可直接显示；`code` 给程序判断，**不许改**。
- **例外**：`/status` 是早期接口，没有信封，直接返回扁平对象（见 §3.7）。这是为了不打断已有调用方。

### 3.2 认证

```
Authorization: Bearer rk_xxxxxxxxxxxxxxxx
```

- 前缀 `rk_`，主体 32 位随机十六进制。
- 现状：每个实例一把，明文写在 `data/api_key`（一行，权限 600），进程启动时读一次。
  换成文件而不是环境变量，是为了**换 key 只改一个文件重启，不必重建容器**。
  换钥匙就是改这个文件 + `docker restart`；文件不进仓库、日志里也不打。
- 缺或错 → `401 invalid_key`，**不执行任何动作**。
- 若 `data/api_key` 和 `ROBOT_API_KEY` 都没配，接口不校验（老部署兼容）。**上线时务必配上**。
- 未做：key 的号码范围限制（`403 out_of_scope`）。

### 3.3 发起外呼：`POST /notify`

```json
{
  "to": "1001",
  "text": "令牌页改完了，0.60 已推到仓库。",
  "priority": "normal",
  "ref": "build-20261203-1"
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `to` | 是 | 分机号或完整号码，只做格式校验，不查通讯录 |
| `text` | 是 | 播报内容，**≤ 200 字**，超了截断并返回 `truncated: true` |
| `priority` | 否 | `normal`（默认）/ `urgent`。**只有 `urgent` 能穿透免打扰** |
| `ref` | 否 | 幂等标记。同 `ref` 在 24 小时内重复提交，直接返回原任务 |
| `collect` | 否 | 默认 `false`。现状：录音一直在存、转写一直在做，这个字段只做记录，不改变行为 |

成功 `202`（返回任务全貌）：

```json
{ "ok": true, "data": {
    "job_id": "j_7f3a91", "state": "running", "detail": "dialing",
    "to": "1001", "ref": "build-20261203-1", "robot": "阿哨",
    "collect": false, "priority": "normal", "truncated": false,
    "created_at": 1764820931, "started_at": 1764820931, "ended_at": 0,
    "duration": 0, "transcript": "", "audio_url": "", "reason": "" } }
```

- `robot` 是实例自报的名字（`阿哨` / `阿簿`），不是分机号。
- 命中幂等 `ref` 时**也返回 `202`**，`data` 是**原任务的当前快照**——可能已经是 `done` 或 `failed`。
  所以调用方拿到 202 之后，第一件事是看 `state`，别默认它刚排上队。

拒绝：

| 情况 | HTTP | code |
|---|---|---|
| 队列已满（3 个） | 409 | `busy` |
| 免打扰时段且非 urgent | 409 | `quiet_hours` |
| 号码缺失或格式不对 | 422 | `bad_target` |
| 文本为空 | 422 | `bad_text` |
| JSON 解析失败 | 400 | `bad_request` |
| 凭据缺失/错误 | 401 | `invalid_key` |

**注意**：`202` 只代表接单，不代表打成。

### 3.4 查单条：`GET /jobs/{id}`

```json
{
  "ok": true,
  "data": {
    "job_id": "j_7f3a91",
    "state": "done",
    "detail": "done",
    "to": "1001",
    "ref": "build-20261203-1",
    "robot": "阿哨",
    "collect": false,
    "priority": "normal",
    "truncated": false,
    "created_at": 1764820931,
    "started_at": 1764820934,
    "ended_at": 1764821042,
    "duration": 108,
    "transcript": "知道了，那个删除按钮我看到了，先不动。",
    "audio_url": "/jobs/j_7f3a91/audio",
    "reason": ""
  }
}
```

- `state` / `detail` 见 §3.6。
- `transcript` 现状：**只要接通且对方说过话就有值**，与 `collect` 无关。
- `reason` 仅 `failed` 时非空。
- 可反复查，不改变状态。
- 不存在 → `404 job_not_found`。
- 录音单独取：`GET /jobs/{id}/audio` → `audio/wav`；文件不在 → `404 audio_not_found`。

### 3.5 查列表：`GET /jobs?state=&limit=&offset=`

```json
{ "ok": true, "data": { "items": [], "total": 12, "limit": 20, "offset": 0 } }
```

`limit` 默认 20、上限 100。`state` 可筛，不传为全部。按 `created_at` 倒序。
列表项与 §3.4 同构，**不含播报原文**（`text` 一律不返回）。

### 3.6 状态机

```
queued ──► running(dialing) ──► running(talking) ──► done
                   │                     │
                   └─────────────────────┴──────────► failed(reason)
```

| state | detail | 含义 | 现状 |
|---|---|---|---|
| `queued` | `queued` | 已接单，还没拨 | 有 |
| `running` | `dialing` | 正在拨 | 有 |
| `running` | `talking` | 已接通，正在播/在聊 | 有 |
| `waiting` | `recording` / `transcribing` | 播完等对方说话 / 转写中 | **未做**，当前直接 `talking` → `done` |
| `done` | `done` | 完成，回执里有 `transcript` 和 `audio_url` | 有 |
| `failed` | — | 见 `reason` | 有 |

`reason` 取值（现状）：

| reason | 何时 |
|---|---|
| `no_answer` | 没接通（408/480 等）；到点强挂前始终没建立通话 |
| `rejected` | 对方拒接（403/486/603） |
| `bad_target` | 号码不存在（404/484） |
| `quiet_hours` | 免打扰时段被挡下 |
| `restarted` | 实例重启时该 job 还在跑 |
| `timeout` | 监控线程到点，通话被强制挂断 |
| `error` | 外呼过程抛异常 |

**任何 job 最终必须落到 `done` 或 `failed`**，不许停在 `running`——这条已由三处兜底保证：
外呼抛异常、监控到点、实例重启。

### 3.7 池子状态：`GET /status`

**这个接口是早期的，没有 `ok/data` 信封**，直接返回扁平对象；加信封会把已有调用方打坏。
新字段全部是**纯追加**，老字段一个没动：

```json
{
  "voice": "阿哨", "ext": "1004",
  "registered": true, "reg_status": "OK",
  "calls": 0, "tasks_pending": 0,
  "state": "idle", "queue": 0, "queue_max": 3, "last_call_at": 1764820934
}
```

- `state`：`idle` / `busy`（`calls` 非 0 即 busy）。
- `queue`：本实例队列长度；`queue_max` 固定 3。
- `last_call_at`：最近一次通话结束时间，用来判断「是不是很久没干活了」。
- 不做聚合：每个实例只报自己，调用方并发查两边自己挑。
- 未做：`job` / `to` / `since` / `uptime`（真要的话从 `/jobs` 拿第一条 running 的）。

### 3.8 错误码全集

| code | HTTP | 现状 |
|---|---|---|
| `bad_request` | 400 | 有 |
| `bad_target` | 422 | 有 |
| `bad_text` | 422 | 有 |
| `invalid_key` | 401 | 有 |
| `out_of_scope` | 403 | 未做 |
| `job_not_found` | 404 | 有 |
| `audio_not_found` | 404 | 有 |
| `busy` | 409 | 有 |
| `quiet_hours` | 409 | 有 |
| `rate_limited` | 429 | 未做 |
| `server_error` | 500 | 有（通用异常兜底） |

---

## 4. 隔离

- **凭据自建**：不用别的系统的账号，每实例一把 key，改文件重启即可吊销。
- **数据自持**：`data/jobs.json`、`data/jobs/*.wav`、`data/api_key` 都是本实例的，不对外共享。
- **范围限定**：未做。
- **日志只记标识**：记 `job_id`，不记完整 key、不记播报全文。
- **音频单独存**，`audio_url` 指向 `GET /jobs/{id}/audio`；72 小时清理未做，链接不会 410。

---

## 5. 韧性

- **job 落盘**：写临时文件再 `rename`，原子生效。
- **重启恢复**：启动时把所有非终态 job 标成 `failed(restarted)`，并打一行日志。
- **幂等**：`ref` 保留 24 小时，且**在时机检查之前**判断——同一件事重发不会被免打扰拦。
- **队列上限**：实例内最多排 3 个，满了直接 `409 busy`。
- **一次只干一件事**：正在通话时新来的请求只能排队，不并发。
- **终态不可改写**：`done` / `failed` 一旦落下，不会被后续事件覆盖。

---

## 6. 边界数字

| 项 | 值 | 现状 |
|---|---|---|
| 实例队列 | 3 个 | 有 |
| 单通上限 | 180 秒 | 有（到点强制 `hangup`，让收尾逻辑正常落 `done`） |
| 播报文本 | ≤ 200 字 | 有，超了截断并回 `truncated: true` |
| 幂等窗口 | 24 小时 | 有 |
| job 记录 | 留最近 300 条 | 有（按条数，不按天） |
| 录音保留 | 72 小时 | 未做，目前不清理 |
| 拨号超时 | — | 未单独控制，交给 PBX 的信令超时 |

---

## 7. 调用方怎么挑实例

不做中心调度，流程写在调用方：

1. 并发 `GET /status` 两边，超时 2 秒。
2. 有 `idle` 的，优先选 `last_call_at` 更早的那个（轮着用）。
3. 都 `busy`：选 `queue` 小的；`queue` 都满，直接告诉委托人「都在忙」。
4. 有一边连不上：只用另一边，并在结果里标出来。
5. 两边都连不上：报 `downstream`，不要自己重试三轮。

---

## 8. 验收

按四层走，每层要证据：

1. **活着**：`/status` 返回结构对、`state` 合理。
2. **契约对上**：用 `contract_check.py`，`spec` 里列全必填字段与类型。
3. **边界造过**：队列满、免打扰被拒、无人接听（480）、`ref` 重复。
4. **失败走过**：错 key 401、不存在 404、格式错 422。

**必须回读 `data/jobs.json` 确认状态真的变了**，不能只看返回码。

已实测通过（2026-12-03，构建机 1004/1005）：

- 无 key / 错 key → `401`；对 key 放行。
- 打不存在的分机 → `failed / no_answer`（曾误判成 `done`，已修：只有 `200` 才算接通）。
- 同 `ref` 重发 → 原样返回原任务，不再拨一次。
- 1005 打 1004 → `running(talking)` → `done`，带 180 秒时长、转写文本、2.8MB 录音。
- 老接口 `/status`、`/tasks` 不受影响。

---

## 9. 不做什么

- **不做实时对话**。要征询意见就留言，转写回来；不做打断、不做多轮追问。
- **不做中心调度器**。两个实例、几个调用方，用不着。
- **不做通讯录解析**。`to` 就是号码，找人是调用方的事。
- **不做 webhook 回调**。没有入站通道，只能轮询，别设计成"打完推给你"。
- **不替人承诺**。机器人在电话里只转达，不答应任何条件。
