# alpine-frp-server（frp 服务端，只负责转发与观测）

给"从公网访问内网端口"这件事一个可管理的落点：客户端连上来，把各自的本地端口挂到本机的远端端口上。
本镜像只做转发，不做业务逻辑、不认识"管理端"、不存任何台账——台账在 Host 后台，这里只管跑。

镜像 `repo.local.com/alpine-frp-server:0.69.1`，容器 `frps`，目录 `/root/git/maintenceSh/Docker/frpDocker/server/`。

## 做什么 / 不做什么

- 做：接受 frpc 连接、按 token 鉴权、分配远端端口、转发流量、暴露只读 dashboard。
- 不做什么：不管理隧道（隧道定义在客户端）、不做鉴权之外的访问控制、不写数据库、不发任何出站请求。
- 不做"服务端热加载"：frps 改了配置只能重启容器，2 秒内完成。

## 接口

| 端口 | 绑定 | 用途 |
|---|---|---|
| 7000 | 0.0.0.0 | frpc 接入（唯一对外端口） |
| 7500 | 127.0.0.1 | dashboard / 只读 API，出不了容器 |

dashboard 端点（只在容器内或临时映射出来时可见）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/serverinfo` | 版本、客户端数、端口用量 |
| GET | `/api/proxy/tcp` | 当前所有隧道 |
| GET | `/api/traffic/{name}` | 单条隧道流量 |

`/api/proxy/*` 的写方法（PUT/DELETE）在 0.69 里已不再用于创建隧道——隧道由客户端声明。别依赖它。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `/srv/frps` | `/data` | 读写 | `frps.toml`、`token`、`logs/` |

`/data/token`：权限 600，配置里只写路径不写明文。
`/data/frps.toml`：首次启动由模板生成，之后**以文件为准**，改配置改它再重启。

## 启动

```bash
docker compose up -d
docker logs -f frps
docker exec frps wget -qO- http://127.0.0.1:7500/api/serverinfo
docker compose down
```

健康检查：容器内 `GET 127.0.0.1:7500/api/serverinfo`，200 或 401 都算活着。

## 配置（对应 env.example）

| key | 默认 | 作用 |
|---|---|---|
| `FRP_TOKEN` | 空（必填） | 客户端鉴权 token，首次启动写入 `/data/token` |
| `FRP_BIND_PORT` | 7000 | frpc 接入端口 |
| `FRP_DASHBOARD_PORT` | 7500 | 只读观测端口，绑回环 |
| `FRP_LOG_LEVEL` | info | trace/debug/info/warn/error |
| `FRP_TLS_FORCE` | false | true 时只接受走 TLS 的客户端 |
| `DATA_DIR` | `/srv/frps` | compose 里的宿主机挂载点 |

## 踩过的坑

- 症状：健康检查一直 unhealthy，日志却是正常的。
  原因：给 dashboard 设了账号密码，健康检查拿到 401 判失败。
  解法：healthcheck.sh 里把 401 也视为存活（进程和 HTTP 服务都在）。
- 症状：客户端连上但所有隧道报 `port not allowed`。
  原因：`/data/frps.toml` 里开了 `allowPorts` 但区间没覆盖。
  解法：改 `/data/frps.toml` 后重启容器；端口段要和 Host 后台的端口池一致。
- 症状：换了 token 客户端全连不上，日志只说 `authorization failed`。
  原因：`/data/token` 已存在时不再读 `FRP_TOKEN`（防止环境变量悄悄覆盖现场）。
  解法：删 `/data/token` 再起，或直接改文件内容。

## 已知取舍

- **7500 不发布**：宁可少一个排障入口，也不给第二个绕过管理面的门。要看就临时 `-p 127.0.0.1:7500:7500`。
- **tzdata 3.3MB 是故意留的**：日志时间戳是本地时间，排查时不用心算时区。
- **不含 agent**：节点上报由 frpc 镜像承担；frps 这边保持"只转发"。
- **不做 allowPorts 默认开启**：先跑通，等 Host 的端口池定稿后再按池子收紧。
