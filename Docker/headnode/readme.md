# headnode（自建 Tailscale 私有 headnode 一体化镜像）

给需要自主可控 Tailscale 控制面的个人或小团队使用：一个镜像、一个容器同时提供 Headscale 控制面、内嵌 DERP/STUN 中继，以及中文 Web 管理面板。面板支持多用户、多网络隔离；每个网络对应一个独立的 Headscale 用户边界，默认注册模式为“需管理员审批”。

镜像 `repo.local.com/headnode:0.2`，容器 `headnode`，目录 `/root/git/maintenceSh/Docker/headnode/`。

## 1. 一句话定位

单镜像、单容器的私有 Tailscale headnode：省掉多容器编排和外部面板依赖，开箱提供首启设密、恢复码、用户与网络管理、设备路由开关、预授权 Key 和注册审批。

## 2. 身份

| 项 | 值 |
|---|---|
| 镜像 | `repo.local.com/headnode:0.2`（每次构建另打 `0.2-<commit>`） |
| 容器名 | `headnode` |
| 构建目录 | `/root/git/maintenceSh/Docker/headnode/` |
| 进程 | 面板二进制为容器 PID 1，拉起并看护 `headscale serve` 子进程 |
| 端口 | `3478/udp`：内嵌 STUN，唯一对外发布端口；`8080/tcp`：Headscale HTTP，仅 Docker 网络内；`8081/tcp`：管理面板 HTTP，仅 Docker 网络内 |
| 网络模式 | bridge，自定义网络 `headnode-net`（固定子网，见 `env.example`） |
| 底座 | `repo.local.com/alpine:v3.23` |
| 内置版本 | Headscale `0.29.8`（linux/amd64） |

版本自述：镜像内 `/etc/headnode-build.json` 与 OCI labels 记录 `BUILD_ID`、`BUILD_COMMIT`、`BUILD_TIME`、`HEADSCALE_VERSION`；面板 `GET /healthz` 返回同样的版本信息、Headscale 健康状态与数据目录剩余空间。

## 3. 做什么 / 不做什么

做：

- Headscale `0.29.8` 控制面 + SQLite 数据存储；Tailscale 默认 IPv4/IPv6 前缀顺序分配。
- 内嵌 DERP 中继与 STUN（UDP `3478`），不依赖外部 DERP 地图；`verify_clients` 开启。
- all-in-one 管理面板（Go 标准库编译，HTML/CSS 内嵌，无 CDN、无 Node 运行时）：
  - 首次访问设置根管理员密码，不预置默认密码；PBKDF2-HMAC-SHA256 加盐存储，会话落盘、12 小时滑动过期、改密踢其他会话。
  - 一次性恢复码：面板进程每次启动生成新码，只打印到标准输出，5 分钟有效（单调时钟）、仅可使用一次；支持 `docker exec headnode headnode-admin recovery` 在运行中现场生成新码。
  - 用户管理：根管理员可切换三档注册模式（`closed` 关闭 / `approval` 需审批，默认 / `open` 开放注册）；新增用户生成 24 小时一次性激活码；审批或拒绝待审批申请；停用/启用用户。
  - 网络管理：每个用户可新建多个网络，每个网络在 Headscale 中对应独立用户，彼此不互通；支持改名、删除空网络。
  - 设备管理：设备列表（主机名、Tailscale IP、在线状态、最后在线、子网路由）；批准/取消批准子网路由；移除设备。
  - 预授权 Key：一次性 / 可复用、1 小时 / 24 小时 / 7 天 / 30 天有效期、临时设备标记；明文只在生成时显示一次，列表脱敏，支持作废。主列表只展示当前可用 Key，已使用 / 已过期记录收进可折叠的“历史 Key”（最多展示最近 20 条），支持单条删除和确认后清空全部历史 Key。
  - 交互式注册设备：在面板粘贴 `tailscale up` 给出的注册链接或 Auth ID，可批准加入当前网络或拒绝。
- 反向代理终止 TLS；面板自动识别 HTTPS 并设置 `Secure` Cookie。

不做什么：

- 第一版不启用 ACL policy（`policy.path` 保持为空，保留 Headscale 用户边界隔离）；不做跨网络互通、网络共享、设备转移。
- 不做 DNS 高级管理 / 自定义记录、浏览器 SSH、OIDC/SSO、多根管理员、邮件或短信找回密码。
- 不做 TLS 证书申请与续期（由外部反向代理负责），不发布 Headscale 与面板端口到公网。
- 不持久化审计流水（关键动作只写容器标准输出日志）；不提供待批准注册请求的自动列表（Headscale 0.29.8 没有该查询接口，面板采用粘贴 Auth ID 的方式）。
- 不负责替换正在运行的容器；构建与部署是两件事。

## 4. 接口

管理面板（通过反向代理的 `/admin` 路径对外）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 容器探活；返回版本、`headscale_ok`、数据目录剩余空间；依赖异常时返回 503 |
| GET/POST | `/admin/setup` | 首次初始化根管理员密码，并自动创建默认网络 |
| GET/POST | `/admin/login` | 登录 |
| POST | `/admin/logout` | 退出登录 |
| GET/POST | `/admin/recover` | 恢复码重置根管理员密码；页面显示恢复码有效 / 已使用 / 已过期状态 |
| GET/POST | `/admin/register` | 自助注册入口（受三档注册模式控制） |
| GET/POST | `/admin/activate` | 使用激活码激活管理员新建的账号 |
| GET | `/admin/` | 控制台：统计、创建网络、网络列表 |
| GET | `/admin/networks/{id}` | 网络详情：设备、路由开关、预授权 Key、交互式注册批准 |
| POST | `/admin/networks` | 创建网络 |
| POST | `/admin/networks/{id}/rename` / `delete` | 改名 / 删除空网络 |
| POST | `/admin/networks/{id}/routes` | 批准或取消批准单条路由 |
| POST | `/admin/networks/{id}/nodes/delete` | 移除设备 |
| POST | `/admin/networks/{id}/keys` / `keys/expire` / `keys/delete` | 生成预授权 Key / 作废可用 Key / 删除已失效 Key |
| GET/POST | `/admin/networks/{id}/keys/clear` | 确认页（GET）与清空当前网络全部已失效 Key（POST） |
| POST | `/admin/networks/{id}/auth` | 用 Auth ID 或注册链接批准 / 拒绝交互式注册 |
| GET | `/admin/users` | 用户管理（仅根管理员） |
| POST | `/admin/users/mode` / `create` / `{id}/approve` / `{id}/reject` / `{id}/disable` / `{id}/enable` / `{id}/invite` | 注册模式与用户操作（仅根管理员） |
| GET | `/admin/account` | 当前账号信息 |
| POST | `/admin/account/password` | 修改密码，作废其他会话 |

运维命令：

```bash
docker exec headnode headnode-admin recovery
```

健康检查响应示例：

```json
{"status":"ok","service":"headnode-admin","build":"0.2","commit":"<short sha>","headscale_version":"0.29.8","headscale_ok":true,"data_dir_free_mb":25000,"registration_mode":"approval","time":"..."}
```

## 5. 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `${DATA_DIR}`（compose 默认 `/srv/headnode`） | `/var/lib/headscale` | 读写 | `db.sqlite`、`noise_private.key`、`derp_server_private.key`、`headscale.sock`、渲染后的 `config.yaml`、`admin/state.json`、`admin/control.sock` |
| — | `/etc/headnode/config.yaml.tmpl` | 只读 | Headscale 配置模板；启动时用环境变量渲染到数据目录 |
| — | `/usr/local/bin/headscale` | 只读 | Headscale `0.29.8` 二进制 |
| — | `/usr/local/bin/headnode-admin` | 只读 | 面板二进制（PID 1） |
| — | `/etc/headnode-build.json` | 只读 | 构建版本自述 |

删除数据目录会丢失数据库、密钥、面板用户/网络状态与恢复后的全部网络数据；网络密钥只在数据目录内，不随镜像走。

## 6. 启动

```bash
cd /root/git/maintenceSh/Docker/headnode
cp env.example .env          # 按部署现场填写域名与公网地址
docker compose up -d
docker compose logs -f headnode
docker compose down          # 数据在宿主机目录里，不会丢
```

探活与恢复：

```bash
docker inspect --format '{{.State.Health.Status}}' headnode
docker exec headnode wget -q -O - http://127.0.0.1:8081/healthz
docker exec headnode headnode-admin recovery
```

反向代理需要与 `headnode` 同处 `headnode-net` 网络，并把同一域名的根路径代理到 `headnode:8080`、`/admin` 路径代理到 `headnode:8081`；`3478/udp` 需在主机防火墙与云安全组放行。

## 7. 配置

环境变量与 `env.example` 一一对应：

| 变量 | 默认 | 作用 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 容器时区与日志时间 |
| `HEADNODE_SERVER_URL` | `https://vpn.example.com` | Headscale 对外地址，必须与反向代理 HTTPS 域名一致，结尾不带斜杠 |
| `HEADNODE_PUBLIC_IPV4` | 空 | 内嵌 DERP 对外公布的公网 IPv4；留空则 DERP 地图中不写 IPv4 |
| `HEADNODE_PUBLIC_IPV6` | 空 | 内嵌 DERP 对外公布的公网 IPv6 |
| `HEADNODE_BASE_DOMAIN` | `headnode.internal` | MagicDNS 基础域名 |
| `HEADNODE_TRUSTED_PROXIES` | 见 `env.example` | 信任的代理 CIDR 列表；只有来自这些地址的 `X-Forwarded-*` 头才会被采信 |
| `HEADNODE_SUBNET` | 见 `env.example` | `headnode-net` 的固定 Docker 子网；修改后同步 `HEADNODE_TRUSTED_PROXIES` |
| `DATA_DIR` | `/srv/headnode` | 宿主机数据目录，挂载到容器 `/var/lib/headscale` |
| `HEADNODE_STUN_LISTEN_ADDR` | 容器内 UDP `3478` | STUN 监听地址；compose 发布 `3478/udp` |
| `HEADNODE_DATA_DIR` | `/var/lib/headscale` | 容器内数据目录；`recovery` 子命令也用它定位控制套接字 |
| `HEADNODE_TEMPLATE` | `/etc/headnode/config.yaml.tmpl` | Headscale 配置模板路径 |
| `HEADNODE_LISTEN_ADDR` | 容器内 8081 | 面板监听地址（容器内） |
| `HEADNODE_HEADSCALE_LISTEN_ADDR` | 容器内 8080 | Headscale HTTP 监听地址（容器内） |
| `HEADNODE_METRICS_LISTEN_ADDR` | 容器内回环 9090 | Headscale metrics 监听地址（容器内） |
| `HEADNODE_GRPC_LISTEN_ADDR` | 容器内回环 50443 | Headscale gRPC 监听地址（容器内） |
| `HEADNODE_DERP_REGION_ID` | `999` | 内嵌 DERP 区域号 |
| `HEADNODE_DERP_REGION_CODE` | `headnode` | 内嵌 DERP 区域代码 |
| `HEADNODE_DERP_REGION_NAME` | `Headnode` | 内嵌 DERP 区域显示名 |

## 8. 踩过的坑

- 症状：容器启动即退出，日志报 `initial DERPMap is empty, Headscale requires at least one entry`。原因：仅关闭 `derp.server.enabled` 且 `derp.urls` 为空。解法：保留内嵌 DERP 开启（`derp.server.enabled: true`），它会自动向内嵌 DERP 地图注册一个区域。
- 症状：配置了 ACL 之后，原本属于不同用户（不同网络）的设备突然能互相访问。原因：Headscale 一旦加载 ACL policy 就不再应用用户边界；定义文件但省略 `acls` 等价于全放通。解法：第一版保持 `policy.path` 为空，不加载 ACL；未来要跨网络互通时再显式生成逐条规则。
- 症状：`headscale preauthkeys list -o json` 里的 Key 变成 `hskey-auth-...-***`。原因：列表接口只返回脱敏值，明文只在 `preauthkeys create` 响应中出现一次。解法：面板生成后立即显示一次，列表只展示脱敏值，丢失只能重发；状态按到期时间和一次性使用标记计算。
- 症状：`nodes approve-routes -i <id> -r <单条>` 之后其他已批准路由消失。原因：该命令用传入列表整体覆盖已批准路由。解法：面板在互斥锁内先读当前 `approved_routes`，计算完整列表后再提交；清空时传空字符串。
- 症状：`headscale users destroy <name>` 报 `--name or --identifier flag is required`。原因：0.29.8 的销毁命令不接受位置参数。解法：使用 `users destroy --name <name> --force`，且必须先确认该用户下没有设备。
- 症状：交互式注册在面板里找不到“待批准列表”。原因：Headscale 0.29.8 把待处理注册请求放在内存 auth cache，CLI/API 只提供按 Auth ID 的批准/拒绝，不提供列举接口。解法：面板在网络页提供 Auth ID / 注册链接粘贴框，由网络拥有者批准或拒绝；预授权 Key 仍是最省事的方式。
- 症状：`docker stop` 要等 10 秒，或面板进程退出后容器仍显示 Up。原因：多进程容器里 PID 1 没有转发信号或没有看护子进程。解法：面板作为 PID 1 启动 `headscale serve` 子进程，转发 `SIGTERM` 并在子进程异常退出时自动重启；子进程日志直接继承 stdout/stderr。
- 症状：反向代理后登录成功但下一个请求又回到登录页，或所有 POST 报 CSRF 错误。原因：代理改写了 `Host` 或未传 `X-Forwarded-Proto`/`X-Forwarded-Host`。解法：把反向代理接入 `headnode-net`，保留 Host 并传递 `X-Forwarded-*`；面板的 CSRF 允许列表同时接受请求 Host、可信代理的 `X-Forwarded-Host` 与配置的对外域名。
- 症状：恢复码重启后旧码失效、页面提示已过期。原因：恢复码只在面板进程启动（或 `headnode-admin recovery`）时生成，5 分钟窗口、一次性使用、只存内存哈希。解法：先打开 `/admin/recover`，再重启容器或执行恢复命令，然后从输出里取新码；不要把它写进任何脚本或数据目录。
- 症状：容器内 `apk add` 卡住。原因：Alpine 底座默认使用官方 dl-cdn 源。解法：Dockerfile 在 builder 和最终阶段都先替换为内网 apk 源。
- 症状：`go build` 试图联网下载工具链。原因：`go.mod` 声明的 Go 版本高于镜像内 go 或启用了自动工具链。解法：使用内网源提供的 `go` 包并设置 `GOTOOLCHAIN=local`；面板只依赖 Go 标准库，不需要外网模块。

## 9. 已知取舍

- **单镜像多进程**：面板作为 PID 1 与 Headscale 同容器，部署只需一个容器；代价是两者生命周期耦合、不能单独重启 Headscale 容器而不影响面板，升级 Headscale 需要重建镜像。这是用户明确选择的 all-in-one 路线。
- **隔离依赖 Headscale 用户边界**：第一版不开启 ACL，网络间互通的唯一保证是每个网络独立 Headscale 用户；一旦以后写 ACL，就必须显式补全跨网络规则并接受用户边界失效。
- **恢复码是唯一物理通道**：5 分钟窗口要求手边能看容器输出或能执行 `docker exec`；没有邮件/短信找回，也没有额外的长期恢复凭据。
- **交互式注册需粘贴 Auth ID**：Headscale 0.29.8 不提供待批准请求列表接口，无法做到“页面自动列出待批准设备”；面板用粘贴 Auth ID 的方式保留批准/拒绝能力，预授权 Key 更适合批量入网。
- **面板状态为单文件 JSON**：读写用进程内互斥锁 + 临时文件原子重命名，适合个人/小团队规模；没有数据库并发能力，也不适合多副本同时挂载同一数据目录。
- **预授权 Key 明文不可找回**：Headscale 只保存 Key 哈希，列表返回脱敏值；面板遵循这一点，明文只在创建响应显示一次。
- **反代与证书外置**：镜像不处理 TLS 申请/续期，必须由外部反向代理终止 HTTPS 并转发到 `headnode-net`；直接暴露面板端口将只能使用 HTTP（Cookie 不设 Secure 仅用于本机或内网 HTTP 访问）。
- **审计仅落标准输出**：登录、注册、审批、网络与 Key 变更等关键动作写日志，不保存到可查询的审计表；容器日志轮转与保留由宿主机 Docker 配置决定。
- **镜像体积构成**：实测约 71MB。Headscale 二进制约 52.5MB、面板静态二进制约 9.1MB、Alpine 底座约 8.4MB、`ca-certificates` / `tzdata` 与配置约 1MB。多阶段构建让 Go 工具链只存在于 builder 阶段；面板二进制静态编译后约 9MB。