# alpine-frp（frp 客户端 + 上报 agent，只出站）

把本机端口挂到 frps，并让 Host 后台（`modules/host`「远程主机」）管起来。
容器**不接受任何入站连接**：frpc 只出站，管理面 7400 绑回环，配置由中心下发。

镜像 `repo.local.com/alpine-frp:0.69.1`，容器 `frpc`，目录 `/root/git/maintenceSh/Docker/frpDocker/`。

## 结构

```
PID 1  entrypoint.sh
        └─ frpc-agent        每 60 秒调 hostadd.php；下发即落盘；看住子进程
             └─ frpc -c /data/frpc.toml
```

三件事：

1. **心跳 + 拉配置**：`action=frp_state`，带 `applied_rev`、隧道状态、自身版本。
2. **落配置**：把下发的隧道写成 `/data/frpc.toml`（原子替换），加/改走热加载，删隧道或换服务端走重启。
3. **回报**：`action=frp_result`（`applied` / `rolled_back` / `error`）；失败自动回滚到上一份好配置。

## 接口

| 端口 | 绑定 | 用途 |
|---|---|---|
| 7400 | 127.0.0.1 | frpc 本地 admin API，只给容器内的 agent 用 |

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/status` | 隧道列表；状态词是 **`running`**，不是 `online` |
| GET | `/api/reload` | 重读配置文件。**POST 返回 405**，必须 GET |

出站：`serverAddr:serverPort`（默认 7000）+ 各隧道 `remotePort` + `hostadd.php`。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `/srv/frpc` | `/data` | 读写 | `frpc.toml`、`token`(600)、`agent-state.json`、`dots/<rev>.toml`、`logs/` |

`dots/` 是每次下发留的快照，排障时能看出"第几版改了什么"。`agent-state.json` 记住已生效版本，容器重启不会重复应用。

## 启动

```bash
docker compose up -d
docker logs -f frpc                     # 同时有 agent 与 frpc 的日志
docker exec frpc wget -qO- http://127.0.0.1:7400/api/status
```

健康检查：`/api/status` 拿得到 JSON 且至少一条隧道 `running` → healthy；配置里没有隧道时放行（空配置不是故障）。

## 配置（对应 env.example）

| key | 默认 | 作用 |
|---|---|---|
| `FRP_API_URL` | 空 | 后台 `hostadd.php` 绝对地址；空则纯转发、不上报 |
| `FRP_API_KEY` | 空 | 设备 Key `hk_xxx`，scope=agent，绑定 hostname |
| `FRP_HOSTNAME` | 容器 hostname | 自报的机器名；后台按 Key 绑定的名字认人。与容器 hostname 不同只打一行提示，**照样上报**（0.1.1 起） |
| `FRP_SERVER_ID` | 0 | 当前连接的服务端 id（上报给后台用） |
| `FRP_SERVER_ADDR` | 空（首次启动必填） | frps 地址，仅用于生成首份配置 |
| `FRP_SERVER_PORT` | 7000 | frps 端口 |
| `FRP_TOKEN` | 空 | 服务端 token，落 `/data/token`(600)。之后以中心下发为准 |
| `FRP_HEARTBEAT` | 60 | 心跳秒数，下限 5 |
| `FRP_LOG_LEVEL` | info | frpc 日志级别 |
| `FRP_DATA_DIR` | `/data` | 数据目录 |
| `DATA_DIR` | `/srv/frpc` | compose 里的宿主机挂载点 |

## 踩过的坑

- **`log.toConsole` 不存在**（0.37 才有）。0.69 写了直接启动失败 `json: unknown field`。用 `log.to` 落文件，agent tail 到 stdout。
- **`COPY` 后 `RUN chmod` 会让 17MB 二进制多复制一层**，镜像从 29MB 涨到 50MB。用 `COPY --chmod=0755`。
- **状态词是 `running`**。按 `online` 判会一直 unhealthy。
- **`/api/reload` 只认 GET**。POST 返回 405，且错误信息只有一句 Method Not Allowed，很容易误判成"热加载坏了"。
- **`remotePort` 撞车**：`/api/status` 里该隧道 `error`，frpc 日志 `port already used`。端口唯一性必须由后台写库前管住（`host_tunnel` 上的唯一索引）。
- **机器改个名就静默不上报**（0.1.0 的坑，0.1.1 修）：agent 曾要求 `FRP_HOSTNAME` 等于容器 hostname，否则只打一行 `[!]` 就不上报 —— 症状是**隧道照通、后台永远离线**，日志里那句提示混在 frpc 的正常输出里，极难发现。现在身份归 Key，hostname 只做自报，不一致只提示、不拦。

## 已知取舍

- **不发布 7400**：少一个远程排障入口，要看就 `docker exec`。
- **不用 frp 的 Store**：配置文件是唯一来源。两份来源并存时，"删掉一条隧道"会出现重启后又冒出来的鬼影，回滚也无从下手。
- **删隧道走重启而非热加载**：热加载加/改没问题，删掉一条在个别版本上可能残留，重启最干净，代价是那一瞬间全断。
- **换服务端必然瞬断**：`serverAddr/port/token` 不在热加载范围内，只能重启；后台为此必须同时下发 `restart`。
- **失败不自动重试同一版**：一版应用失败后记住 `failedRev`，等后台改版本再试，避免每 60 秒重启一次来回抖动。
- **frps 镜像不带 agent**：服务端是落点、不是被管的机器，后台用 `fsockopen` 探活即可。
