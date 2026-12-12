# alpine-frp-server（frp 服务端 + 上报 agent）

给"从公网访问内网端口"这件事一个可管理的落点：客户端连上来，把各自的本地端口挂到本机的远端端口上。
本镜像做转发 + 报活，不存台账（台账在 Host 后台），不认知业务。

镜像 `repo.local.com/alpine-frp-server:1.0.0`（别名 `alpine-frps:1.0.0`，同一个 digest；
同一 digest 也在 `registry.cn-hangzhou.aliyuncs.com/sanwenjing/alpine-frp-server:1.0.0`），
目录 `/root/git/maintenceSh/Docker/frpDocker/server/`。

> **tag 语义**：`1.0.0` 是发布版本（我们自己的号），不是 frp 版本；里面装的 frps 版本由 `frps -v` 现读后上报。

## 结构

```
PID 1  entrypoint.sh
        └─ frps-agent        每 60 秒调 hostadd.php；按中心下发改配置；看住子进程
             └─ frps -c /data/frps.toml
```

**为什么 frps 不当 PID 1**：0.69.1 不支持 SIGHUP 重载（实测 `kill -HUP` 直接退出 `exit=2`，
`SIGUSR1` 不生效，`/api/reload` 404）。配置变更只能靠重启进程，所以必须有人在容器里把它拉起来。

## 做什么 / 不做什么

- 做：接受 frpc 连接、按 token 鉴权、按 `allowPorts` 放行远端端口、转发流量、报活。
- agent 只改三样：`token`、`allowPorts`、`transport.tls.force`。**其余配置行原样保留**（dashboard 账号、日志级别）。
- 不做：不管理隧道（隧道由客户端声明）、不发任意命令、不把日志传回中心。

## 接口

| 端口 | 绑定 | 用途 |
|---|---|---|
| 7000 | 0.0.0.0 | frpc 接入（唯一对外端口，可用 `FRP_BIND_PORT` 改） |
| 7500 | 127.0.0.1 | dashboard / 只读 API，出不了容器 |

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/serverinfo` | 版本、`allowPortsStr`、`clientCounts`、`tlsForce` |
| GET | `/api/proxy/tcp` | 当前隧道，**多包一层** `{"proxies":[...]}`，端口在 `conf.remotePort` |
| GET | `/api/traffic/{name}` | 单条隧道流量 |

写方法（PUT/DELETE）在 0.69 里不再用于创建隧道——隧道由客户端声明，别依赖它。

## 版本与构建信息（build.json）

`/etc/frp/build.json` 构建期写入，agent 只读：

```json
{
  "agent": "0.2.0",
  "frps": "0.69.1",
  "image": "repo.local.com/alpine-frp-server:1.0.0",
  "image_version": "1.0.0",
  "build_commit": "a542aa3",
  "built_at": "2026-12-13T06:43:00+08:00"
}
```

心跳（`action=frps_state`）里带 `frps_version`（运行时 `frps -v` 现读）、`frps_image`、`image_version`、`build_commit`、`built_at`。
`frps_image` 报**规范名**；别名 `alpine-frps` 只做兼容，不进 build.json（同一个 digest 挂两个名字，报哪个都可能，规范名才可预期）。
文件缺失/坏 JSON：字段留空，心跳照常，不填 `unknown`。

启动日志自检行：

```
[i] 自检 frps_version=0.69.1 frps_image=repo.local.com/alpine-frp-server:1.0.0 build_commit=a542aa3 built_at=2026-12-13T06:43:00+08:00
```

构建参数与客户端镜像一致（`IMAGE_REF` / `IMAGE_VERSION` / `BUILD_COMMIT` / `BUILD_TIME` / `AGENT_VERSION`），只是 `IMAGE_REF` 换成 `alpine-frp-server`。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `/srv/frps` | `/data` | 读写 | `frps.toml`、`token`(600)、`agent-state.json`、`logs/` |

`frps.toml` 可以是打包端整份写好的（含内联 `auth.token`、dashboard 账号），agent 只做定点改写。

## 启动

```bash
docker compose up -d
docker logs -f frps
docker exec frps wget -qO- --user=u --password=p http://127.0.0.1:7500/api/serverinfo
```

健康检查：探 `127.0.0.1:7500/api/serverinfo`，拿到含 `version` 的 JSON 算健康；
设了账号但没带认证时，401 也算进程活着（兜底）。

## 配置（对应 env.example）

| key | 默认 | 作用 |
|---|---|---|
| `FRPS_API_URL` | 空 | 后台 `hostadd.php`；空则只做服务端、不上报 |
| `FRPS_API_KEY` | 空 | scope=`frps` 的 Key，绑定值 = 服务端名 |
| `FRPS_NAME` | `frps` | 服务端名，必须与签发时一致 |
| `FRPS_HEARTBEAT` | 60 | 心跳秒数，下限 5 |
| `FRP_TOKEN` | 空 | 客户端鉴权 token；配置里已有 `auth.token` 时可以不填 |
| `FRP_BIND_PORT` | 7000 | frpc 接入端口 |
| `FRP_DASHBOARD_PORT` | 7500 | 只读观测端口，绑回环 |
| `FRP_DASH_USER` / `FRP_DASH_PASS` | 空 | 首份配置写入 dashboard 账号（已有配置时以文件为准） |
| `FRP_ALLOW_PORTS` | 空 | `16000-16019`，仅首份配置写入；之后由中心下发 |
| `FRP_LOG_LEVEL` | info | 日志级别 |
| `FRP_TLS_FORCE` | false | true 时只接受走 TLS 的客户端 |
| `DATA_DIR` | `/srv/frps` | compose 里的宿主机挂载点 |

## 踩过的坑

- **SIGHUP 会把 frps 弄死**：`kill -HUP 1` → `exit=2`，日志里没有任何 reload 记录。别用它做重载。
- **dashboard 代理列表多包一层**：`{"proxies":[...]}`，不是裸数组；端口在 `conf.remotePort`，不在顶层。
- **状态词两边不一样**：frps dashboard 是 `online`，frpc 是 `running`。agent 统一翻译成 `running` 再上报。
- **401 会被健康检查误判**：设了 dashboard 账号后，不带认证探活必 401。healthcheck 现在带账号探，拿不到才退回"401 也算活"。
- **端口池外的报错只有一句 `port not allowed`**：不说范围。要提示用户，得自己从 `allowPortsStr` 里取范围拼中文。
- **token 只在文件不存在时从 env 写入**（防环境变量悄悄覆盖现场）。换 token 要么改文件、要么走中心下发。

## 已知取舍

- **7500 不发布**：宁可少一个排障入口，也不给第二个绕过管理面的门。要看就临时 `-p 127.0.0.1:7500:7500`。
- **tzdata 3.3MB 是故意留的**：日志时间戳是本地时间，排查时不用心算时区。
- **reload 会有 1~2 秒断流**：本质是重启 frps 子进程，frpc 侧会自动重连。页面文案必须写清，别让人以为是热更新。
- **失败不自动重试同一版**：记住 `failedRev`，等后台改版本号再试，避免每 60 秒重启一次抖动。
- **config 只在 `rev > applied_rev` 时下发**：省流量，也避免反复写盘。
