# alpine-frp（frp 客户端 + 上报 agent，只出站）

把本机端口挂到 frps，并让 Host 后台（`modules/host`「远程主机」）管起来。
容器**不接受任何入站连接**：frpc 只出站，管理面 7400 绑回环，配置由中心下发。

镜像 `repo.local.com/alpine-frp:1.0.1`（amd64），同一 digest 也在 `registry.cn-hangzhou.aliyuncs.com/sanwenjing/alpine-frp:1.0.1`；容器 `frpc`，目录 `/root/git/maintenceSh/Docker/frpDocker/`。
armv7（32 位 ARM，玩客云等）变体：`repo.local.com/alpine-frp:1.0.1-armv7`（27.4MB，`arch=arm variant=v7`），见下文「armv7 变体」；同一 digest 也在 `registry.cn-hangzhou.aliyuncs.com/sanwenjing/alpine-frp:1.0.1-armv7`。

> **tag 语义**：`1.0.1` 是**发布版本**（我们自己的号），不是 frp 版本。
> 里面装的 frp 是什么版本由 `frpc -v` 现读后上报，两者刻意分开 ——
> 否则「frp 没升级但 agent 改了」和「frp 升级了」在后台看不出区别。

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

## 版本与构建信息（build.json）

镜像里有一份 `/etc/frp/build.json`，**构建期写入**，agent 只读不猜：

```json
{
  "agent": "0.2.2",
  "frpc": "0.69.1",
  "image": "repo.local.com/alpine-frp:1.0.1",
  "image_version": "1.0.1",
  "build_commit": "07956c1",
  "built_at": "2026-12-21T21:14:52+08:00",
  "arch": "amd64"
}
```

- `frpc` 是构建时 `frpc -v` 的结果（armv7 变体用 `FRP_VERSION` 参数，因为 arm 二进制在构建机上执行不了）；**心跳里的 `frpc_version` 是运行时再执行一次 `frpc -v`**（每次心跳都读，不缓存），读不到才退到 build.json，还读不到就留空字符串。
- `image` 是构建时指定的规范名。容器里看不到自己被 tag 成什么，所以只能构建期给；事后 retag（`1.0.1-07956c1`）**不会**改写它。armv7 变体的 `image` 带 `-armv7`，`arch` 是 `armv7`，`image_version` 同样是 `1.0.1`。
- `build_commit` 取 `git rev-parse --short HEAD`，工作区不干净时带 `-dirty`，事后能判断"这个镜像是不是那版代码"。
- `arch` 是镜像变体架构（`amd64` / `armv7`），后台据此给不同架构的机器选升级候选。**`1.0.0`（amd64，2026-12-13 构建的那版）没有这个字段，心跳里 `arch` 为空**；`1.0.1` 起两个变体都带。
- 文件缺失或 JSON 坏掉：字段全空，心跳照常，**不会填 `unknown`、不会报错退出**。

心跳字段（`action=frp_state`）里对应的：`agent_version`、`frpc_version`、`frpc_image`、`image_version`、`build_commit`、`built_at`、`arch`。
容器启动日志里有一行自检，装完直接对：

```
[i] 自检 frpc_version=0.69.1 frpc_image=repo.local.com/alpine-frp:1.0.1 build_commit=07956c1 built_at=2026-12-21T21:14:52+08:00
```

## 构建

```bash
docker build -t repo.local.com/alpine-frp:1.0.1 \
  --build-arg FRP_VERSION=0.69.1 \
  --build-arg AGENT_VERSION=0.2.2 \
  --build-arg BUILD_ID=1.0.1 \
  --build-arg BUILD_COMMIT="$(git rev-parse --short HEAD)" \
  --build-arg BUILD_TIME="$(date +%Y-%m-%dT%H:%M:%S%:z)" \
  --build-arg IMAGE_REF=repo.local.com/alpine-frp:1.0.1 \
  --build-arg IMAGE_VERSION=1.0.1 \
  --build-arg ARCH=amd64 \
  .
```

`BUILD_TIME` 必须走 build-arg，不能在 Dockerfile 里 `date`：层缓存命中时会停在第一次构建的时刻。`IMAGE_VERSION` 可省，省了就从 `IMAGE_REF` 的 tag 推。`ARCH` 默认 `amd64`。
单元测试跑在 builder 阶段，不过不出镜像。

## armv7 变体（`1.0.1-armv7`）

玩客云等 32 位 ARMv7 设备用这一版：`repo.local.com/alpine-frp:1.0.1-armv7` / `registry.cn-hangzhou.aliyuncs.com/sanwenjing/alpine-frp:1.0.1-armv7`，digest 同（`sha256:66ab7297…6efbb2df`），27.4MB，`arch=arm variant=v7`。内容与 amd64 版一致（同一套 entrypoint / healthcheck / frpc.toml / agent 源码），**只是二进制是 ARM 的、`build.json` 的 `image` 带 `-armv7`、`arch=armv7`、`image_version` 仍是 `1.0.1`**（后台比版本用它，别拿带后缀的 tag 去比）。

- `Dockerfile.armv7`：最终阶段**零 `RUN`、只有 `COPY`**。构建机没有 qemu，任何 `RUN` 执行 arm 指令都会失败，所以：builder 阶段（强制 `--platform=linux/amd64`）用 amd64 的 go 跑 `go vet` / `go test`（宿主架构），再 `GOARCH=arm GOARM=7` 交叉编译 `frpc-agent`；tzdata 直接 COPY amd64 的 `/usr/share/zoneinfo`（数据包，与架构无关）；`build.json` 也在 builder 里生成。
- 底座是 `repo.local.com/alpine:v3.23-armv7`（5.47MB）—— 由 `Docker/alpine-armv7/build.sh` 用官方 `alpine-minirootfs-3.23.3-armv7.tar.gz` 导入（内网 `alpine:v3.23` 只有 amd64）。
- 上下文里的 arm 二进制是 `frpc.armv7`（GitHub `frp_0.69.1_linux_arm.tar.gz` 解出的 `frpc`，15.2MB，静态 ELF32 ARM EABI5），不进 git（`.gitignore`）。
- 构建命令：

```bash
docker build -f Dockerfile.armv7 --platform linux/arm/v7 \
  -t repo.local.com/alpine-frp:1.0.1-armv7 \
  --build-arg FRP_VERSION=0.69.1 --build-arg AGENT_VERSION=0.2.2 \
  --build-arg BUILD_ID=1.0.1 --build-arg BUILD_COMMIT="$(git rev-parse --short HEAD)" \
  --build-arg BUILD_TIME="$(date +%Y-%m-%dT%H:%M:%S%:z)" \
  --build-arg IMAGE_REF=repo.local.com/alpine-frp:1.0.1-armv7 \
  --build-arg IMAGE_VERSION=1.0.1 --build-arg ARCH=armv7 .
```

- 验证边界：构建机跑不了 arm 二进制，只做了结构性自检（`arch=arm variant=v7`、ELF32 ARM、文件/权限/脚本语法/build.json 内容）；**真机运行验证还没做**（有 armv7 设备时补：拉镜像、看自检行、心跳、healthy）。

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
| `FRP_HOSTNAME` | 容器 hostname | 上报时带的主机名；须与 Key 绑定的主机名一致，但 agent 不做本地拦截，不一致也照常上报，由后台返回 403 拒绝 |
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

## 已知取舍

- **不发布 7400**：少一个远程排障入口，要看就 `docker exec`。
- **不用 frp 的 Store**：配置文件是唯一来源。两份来源并存时，"删掉一条隧道"会出现重启后又冒出来的鬼影，回滚也无从下手。
- **删隧道走重启而非热加载**：热加载加/改没问题，删掉一条在个别版本上可能残留，重启最干净，代价是那一瞬间全断。
- **换服务端必然瞬断**：`serverAddr/port/token` 不在热加载范围内，只能重启；后台为此必须同时下发 `restart`。
- **失败不自动重试同一版**：一版应用失败后记住 `failedRev`，等后台改版本再试，避免每 60 秒重启一次来回抖动。
