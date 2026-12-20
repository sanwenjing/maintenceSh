# mosquitto-panel（带 Web 管理界面的 MQTT broker）

一个容器里跑 mosquitto 2.0.22 + nginx + php83，浏览器登录后可以看 broker 概览、管用户和 ACL、
发消息、订阅看流、翻 broker 日志。认证走 mosquitto 2.x 内置的 dynamic-security 插件，
用户和权限全部在线增删，不需要改文件重启。

镜像 `repo.local.com/mosquitto:0.2`，容器 `mosquitto`，目录 `/root/git/maintenceSh/Docker/mosquittoDocker/`。

0.2 起默认「尽量少写盘」：broker 日志只进内存（`/dev/shm`，2MB 封顶），retained/持久会话不落盘
（`persistence false`，重启清零），面板另给一个「日志写盘」总开关（默认关）需要排查时才落盘。

## 做什么 / 不做什么

- 做：MQTT 1883 + MQTT over WebSocket 9001；用户增删改密、启用禁用；角色与 ACL 在线配置；发布/订阅调试；broker 日志查看。
- 做：`$SYS` 概览（连接数、订阅数、收发消息与字节、丢弃数、运行时长）。
- 不做：TLS 证书签发（只留 `/mosquitto/certs` 挂载点，证书自己放，配置按第 7 节加）。
- 不做：桥接（bridge）管理、集群、多租户、面板自身的多用户权限体系（面板只有一个管理员）。
- 不做：替换现有容器、部署上线。本目录只负责"能重建出这个镜像"。

## 身份

| 项 | 值 |
|---|---|
| 镜像 | `repo.local.com/mosquitto:0.2`（附 `0.2-c6e43b0-dirty`），digest `sha256:081afafd…` |
| 阿里云 | `registry.cn-hangzhou.aliyuncs.com/sanwenjing/mosquitto:0.2`（同 digest `sha256:081afafd…`）、`:0.2-armv7`（同 digest `sha256:c384b012…`）；0.1 也在（`sha256:1ced1a40…`） |
| 容器名 | `mosquitto` |
| 目录 | `/root/git/maintenceSh/Docker/mosquittoDocker/` |
| 容器内端口 | 1883 MQTT / 9001 WebSocket / 8080 面板 |
| 网络模式 | 默认 bridge，端口由 compose 映射 |
| 底座 | `repo.local.com/alpine:v3.23`（armv7 变体用 `alpine:v3.23-armv7`，见「armv7 变体」） |
| armv7 变体 | `repo.local.com/mosquitto:0.2-armv7`（附 `0.2-armv7-c6e43b0-dirty`），27.6MB，digest `sha256:c384b012…`，`arch=arm / v7` |
| 体积 | 35.2MB（amd64）/ 27.6MB（armv7） |
| 版本文件 | `/etc/mosquitto-panel-build.json` |

## 接口

面板没有独立 REST 文档，所有接口在 `panel/api.php`，统一 `?action=` 分发，返回 JSON。
下表是面板自己用到的，也可以直接 curl（需要 session cookie + `X-CSRF` 头）。

| 方法 | action | 说明 |
|---|---|---|
| GET | `session` | 当前登录态、CSRF token、是否需要验证码、构建版本 |
| GET | `captcha` | 输出验证码图（SVG），不需要登录 |
| POST | `login` | `{user,pass,captcha?}` |
| POST | `logout` | 退出 |
| GET | `overview` | `$SYS` 快照 + 在线客户端列表 |
| GET | `clients` | dynsec 客户端列表（含角色、在线、禁用状态） |
| POST | `client.create` | `{username,password,clientid?}` |
| POST | `client.password` | `{username,password}`；改 `PANEL_USER` 本人时同步写 `admin.secret`、约 10 秒返回 |
| POST | `client.enable` / `client.disable` / `client.delete` | `{username}`；admin 本人不允许禁用/删除 |
| POST | `client.addrole` / `client.removerole` | `{username,rolename}`；不允许移除 admin 的 admin 角色 |
| GET | `roles` | 角色 + 每个角色的 ACL |
| POST | `role.create` / `role.delete` | `{rolename}`；admin 角色不允许删除 |
| POST | `role.acl.add` / `role.acl.remove` | `{rolename,acltype,topic,access}`；admin 角色只许加不许删 |
| POST | `pub` | `{topic,payload,retain,qos}` |
| GET | `stream&topic=xxx` | SSE 订阅流 |
| GET | `logs&filter=&lines=` | broker 日志尾部（读内存日志 `/dev/shm/mosquitto.log`） |
| GET | `settings` | `{log_to_disk: bool}`，日志写盘开关状态 |
| POST | `settings.log_to_disk` | `{enabled: bool}`，开/关日志写盘（默认关） |
| GET | `healthz.php` | 健康探测，broker 认证通道不通就报 fail |

`acltype` 取值：`publishClientSend` `publishClientReceive` `subscribeLiteral` `subscribePattern`
`unsubscribeLiteral` `unsubscribePattern`。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `./data` | `/mosquitto/data` | 读写 | `dynamic-security.json`（用户/角色/ACL）、`admin.secret`（面板密码，root:nginx 660） |
| `./log` | `/mosquitto/log` | 读写 | 默认不写；面板打开「日志写盘」开关后才增量写入 `mosquitto.log`（20MB 封顶） |
| `./certs` | `/mosquitto/certs` | 只读 | 自备 TLS 证书，默认不使用 |
| — | `/var/www/panel` | 只读 | 面板代码，打进了镜像 |
| — | `/dev/shm` | 内存 | `mosquitto.log`（broker 日志，2MB 封顶）、`mosquitto-panel-sys.json`、php session；tmpfs，重启清空 |
| — | `/var/lib/mosquitto-panel` | 读写 | `audit.sqlite3`（审计 + 登录失败计数）、`logging.enabled`（日志写盘开关，容器层，重建容器后回到默认关） |

**`data/` 是全部身份数据**（0.2 起不再有 `mosquitto.db`）：删掉就等于重建 broker，所有用户、密码、ACL 一起消失；
retained 消息和持久会话只放内存，容器重启即清零。

### 少写盘设计（0.2）

| 原来写什么 | 0.2 怎么处理 |
|---|---|
| `log/mosquitto.log` 只增不减（生产 248MB/14 天） | broker `log_dest file /dev/shm/mosquitto.log`，tmpfs；entrypoint 的 logsync 循环 2MB 封顶（超了原地截断留最近 1MB）；关掉 stdout 日志 |
| 排查时想留日志 | 面板「日志」页顶部「日志写盘」总开关（默认关）：开了 logsync 把新增日志增量镜像到 `/mosquitto/log/mosquitto.log`，20MB 封顶（留最近 10MB）；面板日志页始终读内存日志，不依赖开关 |
| `mosquitto.db` 每 5 分钟写（retained/持久会话） | `persistence false`，不写；重启后 retained 与持久会话清零，设备重新上报即可 |
| nginx access.log（容器层） | `access_log off`（error 级别进 stderr） |
| php session 文件（容器层 `/tmp`） | `session.save_path = /dev/shm` |
| `sys.json` 每 3~5 秒写（概览页开着时） | `/dev/shm/mosquitto-panel-sys.json` |
| docker logs（stdout） | mosquitto 不写 stdout；compose 的 `logging` 限 `json-file` 1MB×1 |
| `audit.sqlite3` | 不动，仍在 `/var/lib/mosquitto-panel`（只在登录/操作时写，几 KB） |
| `dynamic-security.json` | 不动（只在面板增删用户/角色/ACL 时写） |

## 启动

```bash
cd /root/git/maintenceSh/Docker/mosquittoDocker
docker compose up -d
docker compose logs -f            # 首次启动会打印 PANEL PASSWORD
docker inspect -f '{{.State.Health.Status}}' mosquitto
docker compose down
```

探活：`curl -s localhost:8080/healthz.php`，正常返回
`{"panel":"ok","broker":"ok",...}`。

## 配置（对应 env.example）

| key | 默认 | 作用 |
|---|---|---|
| `MQTT_PORT` | 1883 | 宿主机 MQTT 端口 |
| `WS_PORT` | 9001 | 宿主机 MQTT over WebSocket 端口 |
| `PANEL_PORT` | 8080 | 宿主机面板端口 |
| `TZ` | Asia/Shanghai | 容器时区，影响日志时间 |
| `PANEL_USER` | admin | 面板登录名，同时是 dynsec 管理员账号名 |
| `PANEL_PASS` | 空 | 面板/broker 管理员密码；空 = 首次启动随机生成 |
| `DATA_DIR` | ./data | dynsec 数据落盘位置（retained/持久会话不再落盘） |
| `LOG_DIR` | ./log | 日志写盘开关打开时 `mosquitto.log` 的落盘位置（关着时这个目录是空的） |
| `CERT_DIR` | ./certs | TLS 证书目录（默认不启用） |

**`PANEL_PASS` 只在 data 目录为空时生效。** 已有配置时改它不会改 broker 密码，
要用面板里的"改密码"（改 admin 本人会同步写 `admin.secret`，面板登录、healthz 立即跟着变），
或删 `data/dynamic-security.json` 重建（会丢用户）。

### 登录与验证码策略

| 情形 | 行为 |
|---|---|
| 首次打开 / 连续输对过 | 只要用户名+密码，不显示验证码 |
| 密码输错一次 | 立刻弹出验证码，此后该 IP 每次登录都要带 |
| 验证码填对、密码也对 | 登录成功，同时把该 IP 的失败计数清零，回到免验证码 |
| 验证码填错/过期/为空 | 直接拒，并再记一次失败，计数不清零 |

几个实现细节：

- **计数按 IP 存在 sqlite 的 `login_throttle` 表**（`/var/lib/mosquitto-panel/audit.sqlite3`），
  不按 session —— 清掉 cookie 也绕不过去。
- **验证码是一次性的**，无论对错，校验完立刻从 session 删掉，同一张图不能被重复试。
  有效期 5 分钟（`CAPTCHA_TTL`），过期当错处理。
- **图是服务端拼的 SVG**，6 位纯数字、7 段数码管字形。干扰分三层：
  每字符独立 ±5° 旋转 + 0.93~1.05 缩放 + 基线抖动 ±3px；整行再 ±2.5° 倾斜；
  最后用背景色粗线横穿一次做 cutout 缺口。外加 70 个噪点和 3 条细干扰线。
  效果是字符不再是等距方块阵列，按列切分和模板匹配都会失效。
  响应里没有 `<text>` 节点，读响应抓不到明文答案。
- 点图换一张；`session` 接口返回的 `need_captcha` 决定前端是否显示这一行。

### 加 TLS（默认没开）

1. 证书放 `./certs/`：`ca.crt`、`server.crt`、`server.key`。
2. 进容器改 `/etc/mosquitto/mosquitto.conf`，在 listener 段加：
   ```
   listener 8883
   cafile   /mosquitto/certs/ca.crt
   certfile /mosquitto/certs/server.crt
   keyfile  /mosquitto/certs/server.key
   ```
3. `docker restart mosquitto`。

镜像不内置这一步，因为证书是部署现场的事，塞进镜像就变成"每个环境都要重构建"。

## 踩过的坑

- **症状：dynsec 配好了但所有连接都被拒，日志只有一行 `Error loading Dynamic security plugin config: File is not readable`。**
  原因：`mosquitto_ctrl dynsec init` 生成的配置文件属主是 root、权限 640，而插件以 `mosquitto` 用户运行。
  解法：entrypoint 在启动 broker 前 `chown mosquitto:mosquitto` + `chmod 600`，这一步不能省。

- **症状：用户没有角色，却能往任意 topic 发布消息，ACL 形同虚设。**
  原因：dynsec 默认对"没有匹配 ACL"的情况放行。
  解法：配置里加 `plugin_opt_default_acl_access deny`，让白名单模式生效。实测加了之后无角色用户订阅被拒。

- **症状：按文档写 `mosquitto_ctrl dynsec assignRole`，报 `Command 'assignRole' not recognised`，角色没绑上。**
  原因：命令叫 `addClientRole <username> <rolename>`。
  解法：用 `addClientRole`；删绑定用 `removeClientRole`。

- **症状：`mosquitto_pub` 返回 0，以为发布成功了，其实被 ACL 拦掉。**
  原因：QoS 0 下 broker 静默丢弃，进程退出码照样是 0。
  解法：验证 ACL 一定要看订阅端收没收到，别信 exit code。

- **症状：面板概览一直是 0 / 空白。**
  原因：mosquitto 的 `$SYS` 消息不是 retained，订阅后要等一个 `sys_interval` 才会推过来。
  解法：配置 `sys_interval 1`，面板采样 2 秒并缓存 3 秒。

- **症状：`docker stop` 卡 10 秒。**
  原因：PID 1 不是能响应信号的主进程。
  解法：entrypoint 用 `nginx -g 'daemon off;'` 前台跑并 `trap TERM` 转发给 mosquitto 和 php-fpm。实测 stop 216ms。

- **症状：验证码功能写好了、接口也返回 `need_captcha:true`，但输错一次后照样能免验证码登录。**
  原因：`/var/lib/mosquitto-panel/audit.sqlite3` 是 `root:root 644`，php 以 nginx 用户跑，sqlite
  打不开；而 lib.php 里 db 调用都是 `try/catch` 咽异常，失败计数永远写不进去、也永远读成 0。
  更阴的是 `login` 的失败响应里 `need_captcha` 是硬编码 `true`，前端照样弹验证码，
  但服务端根本不校验 —— 看起来正常，实则完全没有防护。
  解法：entrypoint 每次启动 `chown -R nginx:nginx /var/lib/mosquitto-panel`；三个 db 函数的
  catch 里补 `error_log`，别再静默。

- **症状：面板里加的用户、改的密码，重启容器后全没了；日志里一行 `Error saving Dynamic security plugin config: File is not writable`。**
  原因：`/mosquitto/data` 目录用 compose 挂进来时属主是宿主机 `root:root`，mosquitto 用户（uid 100）在目录里建不了临时文件，dynsec 写回配置失败——但它在内存里是生效的，所以面板看着一切正常，直到重启才暴露。
  解法：entrypoint 启动前 `chown mosquitto:mosquitto /mosquitto/data && chmod 750`。光 chown 文件不够，**目录本身必须可写**。

- **症状：面板"发布"点了显示"已发送"，但没有任何订阅端收到；换别的账号发就正常。**
  原因：dynsec init 生成的 `admin` 角色只有 `publishClientSend $CONTROL/dynamic-security/#`，**没有 `#`**。它能管用户，却发不出普通消息。而 QoS 0 下 broker 丢弃是静默的，`mosquitto_pub` 退出码照样是 0。
  解法：entrypoint 每次启动都补 `addRoleACL admin publishClientSend # allow`，并且**不能吞错误**——之前用 `|| true` 把那次的失败盖住了，问题一直没暴露。

- **症状：在面板里给 admin 改了密码，页面报 `dynsec setClientPassword 失败(exit 124)`，随后容器变 unhealthy，新密码登不进面板、老密码也不对。**
  原因：改「当前登录账号自己」的密码时，dynsec 会把同用户名的连接全部踢掉（含 `mosquitto_ctrl` 自己），
  CLI 收不到回执要等约 10 秒才以 0 退出；0.1 的超时正好是 10 秒，把它判成失败（exit 124），
  可 dynsec 里的密码早已改掉 —— 而面板登录/健康检查用的 `admin.secret` 没人去改，于是两头对不上。
  解法（0.2）：改 admin 密码用 20 秒超时、不看退出码；改完用新密码真认证一次（`getClient`）证明生效，
  再写 `admin.secret`（entrypoint 给成 `root:nginx 660`）；写失败就用新密码把 dynsec 改回旧值。
  同时禁止禁用/删除 admin、禁止移除它的 admin 角色、禁止删 admin 角色及其 ACL，从源头堵住锁死路径。
- **症状：面板点「禁用」admin 成功之后，再也登录不了也改不回来。**
  原因：面板只有一个管理员，把 dynsec 里这个账号禁用/删除/去掉角色，等于自锁。
  解法（0.2）：`api.php` 对 `client.disable` / `client.delete` / `client.removerole(admin,admin)` /
  `role.delete(admin)` / `role.acl.remove(admin …)` 直接拒绝并返回中文原因。
- **症状：生产容器 `log/mosquitto.log` 两周长到 248MB（≈18MB/天），面板日志页越来越慢。**
  原因：`log_type all` + mosquitto 自己不轮转，日志写宿主机盘。
  解法（0.2）：日志只写 `/dev/shm/mosquitto.log`（2MB 封顶），需要留档时面板开「日志写盘」开关（20MB 封顶）。

- **症状：面板"日志"页永远空白，broker 日志文件里明明有 400 多行。**
  原因：`mosquitto.log` 由 mosquitto 以 600 权限创建，属主 `mosquitto:mosquitto`，面板的 php 以 nginx 用户跑，`is_readable()` 直接 false。
  解法：把 nginx 用户加入 mosquitto 组（Dockerfile 里 `addgroup nginx mosquitto`），entrypoint 里 `touch` 日志文件并设 `640`。
  **注意属组必须留 mosquitto**：改成别的组 mosquitto 会警告 `Future versions will refuse to load this file`。

- **症状：概览页"保留消息"永远是 0，但确实发过 retained 消息。**
  原因：`$SYS/broker/retained messages/count` 这个 topic 名字**本身带空格**，按第一个空格切分会把它切成 `broker/retained` + `messages/count 51`。
  解法：解析前先匹配已知的带空格 topic，再回退到按空格切分。

- **症状：点开调试台订阅后，整个面板所有请求都卡住，转圈不动。**
  原因：SSE 是长连接，PHP 的 `session_start()` 会一直持有 session 文件锁，同浏览器其它请求全堵在 `session_start()` 上（实测卡死 6 分钟）。
  解法：SSE 分支在输出前先 `session_write_close()` 释放锁。修复后并发请求 8ms 返回。

## 部署说明

部署位置、主机地址、账号、密码等运维信息**不入库**，只记在本地/设备本机的运维记录里。
与镜像本身有关的注意点：

- 升级到 0.2 后 `persistence false`，retained 会清零；设备重连后状态类 retained 会自己回来，纯配置类（如 HA 自动发现）需设备/HA 重新上报。
- 原 EMQ 的 8883（TLS）和 8084（WSS）没有客户端在用，没映射；要用按「加 TLS」那节加 listener 和端口。

## armv7 变体（0.2-armv7）

给 32 位 ARMv7 设备用（玩客云等）。运行内容与 amd64 版完全一致：同一套配置、面板代码、
entrypoint、healthcheck、端口，只是二进制是 ARM 的。`Dockerfile` 仍是 amd64 的，不动。

| 项 | 值 |
|---|---|
| 镜像 | `repo.local.com/mosquitto:0.2-armv7`（附 `0.2-armv7-c6e43b0-dirty`），digest `sha256:c384b012…` |
| 底座 | `repo.local.com/alpine:v3.23-armv7`（5.47MB，`Docker/alpine-armv7/build.sh` 导入） |
| 架构 / 体积 | `arm / v7`，27.6MB（arm 包比 amd64 小一圈） |
| 版本文件 | `/etc/mosquitto-panel-build.json`，比 amd64 版多 `"arch":"armv7"` 字段 |
| 构建文件 | `Dockerfile.armv7` |

**构建方式。** 构建机没有 qemu、binfmt 没注册 arm，任何 `RUN` 里执行 arm 二进制都会
`exec format error`，Docker Hub 也拉不到 `tonistiigi/binfmt`。所以 `Dockerfile.armv7` 分三段：
`armbase` 段（`--platform=linux/arm/v7`）只当文件模板，一条命令不跑；`builder` 段强制 `linux/amd64`，
用 amd64 的 `apk --root /out --arch armv7 --no-scripts` 交叉装 arm 包（apk 只下载解压，不执行 arm 代码）；
最终阶段 `FROM alpine:v3.23-armv7` **零 `RUN`、只有 `COPY --from=builder /out/ /`**。

```bash
cd /root/git/maintenceSh/Docker/mosquittoDocker
docker build -f Dockerfile.armv7 --platform linux/arm/v7 \
  --build-arg BUILD_ID=0.2 --build-arg BUILD_COMMIT=<short sha>[-dirty] \
  --build-arg BUILD_TIME=<ISO8601> \
  -t repo.local.com/mosquitto:0.2-armv7 -t repo.local.com/mosquitto:0.2-armv7-<short sha>[-dirty] .
```

**交叉装包要手工对齐的地方**（`--no-scripts` 跳过了包的 install 脚本）：
- 用户：`mosquitto` 100:101（home `/var/empty`）、`nginx` 101:102（home `/var/lib/nginx`）；
  group：`www-data(82)` 成员 `nginx`、`mosquitto(101)` 成员 `mosquitto,nginx`、`nginx(102)` 成员 `nginx`
  —— 与 amd64 镜像的 `/etc/passwd`、`/etc/group` 逐行一致；
- `/var/lib/nginx` 和 `/var/lib/nginx/tmp` 属主要 `chown 101:102`（arm 包解出来是 root:root，第一版没补，
  对比时发现的；不补 nginx worker 写临时目录会 Permission denied）；
- 属主一律写数字 uid:gid —— builder 的根文件系统是 amd64 的，按名字解析会落到别的 uid。

**验证边界。** 构建机执行不了 arm 指令，起不了容器，只做了静态自检：`docker inspect` 是
`arch=arm variant=v7`；导出 rootfs 看 `/usr/sbin/mosquitto`、`/usr/sbin/nginx`、`/usr/sbin/php-fpm83`、
`mosquitto_ctrl/sub/pub` 全是 `ELF 32-bit LSB, ARM`；与 amd64 镜像做文件清单 + 属主 + 用户表 diff，
面板/配置/脚本 md5 全部一致，差异只有 musl 动态链接器名、少量上层库小版本（内网 armv7 索引比
amd64 新一点：libcares 2.19.8、liblzma 5.8.5、libpcre2 0.16.1、libsqlite3 3.53.4）、以及 amd64
镜像里 busybox `addgroup` 留下的 `passwd-/group-/shadow-` 备份文件；php83 七个扩展
`ctype/mbstring/openssl/pdo/pdo_sqlite/session/sqlite3` 齐全。

**真机运行已于 2026-12-20 验证**（OpenWrt armv7l 设备，Docker 29.6.1）：
healthy、healthz `panel/broker` 均 ok、面板可登录、MQTT 收发正常、内存日志与默认不写盘符合预期。

**真机启动。** 与 amd64 的 compose 一样，把 `image` 换成 armv7 tag 即可：

```bash
docker pull repo.local.com/mosquitto:0.2-armv7
docker run -d --name mosquitto -p 1883:1883 -p 8083:9001 -p 18083:8080 \
  -e TZ=Asia/Shanghai -v /srv/mosquitto/data:/mosquitto/data -v /srv/mosquitto/log:/mosquitto/log \
  --restart unless-stopped repo.local.com/mosquitto:0.2-armv7
# 面板密码：docker logs mosquitto | grep "PANEL PASSWORD"，或看 data/admin.secret
```

阿里云已推（原样搬 manifest，digest 与内网一致）：`registry.cn-hangzhou.aliyuncs.com/sanwenjing/mosquitto:0.2-armv7`（`sha256:c384b012…`）和 `:0.2`（`sha256:081afafd…`）。

## 已知取舍
- **单容器三进程**，不符合"一个镜像一个主进程"。理由：面板必须与 broker 共享 dynsec 状态文件，
  拆开要共享卷 + 网络凭据。代价是三个进程的生命周期绑在一起，broker 崩了容器不会自动重启它，
  只能靠健康检查发现后 `restart` 策略兜底。
- **在线客户端列表来自日志解析**，不是 broker 的权威 API。mosquitto 2.x 的 `$SYS` 只给计数，
  没有逐客户端明细。面板读日志尾部把 connect/disconnect 配对；0.2 起日志在内存里 2MB 封顶（约最近 1MB），
  所以长时间不说话的连接可能已不在窗口里（表格只是近似，别当监控指标用）。
- **重启丢 retained / 持久会话**：`persistence false`，没有 `mosquitto.db`。这是为少写盘有意换来的：
  设备重连会重新上报状态类 retained；HA Discovery 这类纯配置 retained 需要设备或 HA 重新发一次。
- **日志默认不落盘**：排查完面板上的「日志写盘」记得关；开关状态在容器层，`docker rm`/重建容器后回到默认关。
  落盘开关打开后写 `./log/mosquitto.log`（20MB 封顶，截断留最近 10MB），旧文件超过上限会在第一次追加时被裁到 10MB。
- **面板只有一个管理员**，没有 RBAC、没有"给运维只读账号"。够用就好，需要多账号得另做。
- **调试台的订阅走 SSE + 后端 `mosquitto_sub`**，不依赖浏览器从 CDN 加载 mqtt.js（构建机内网出不去）。
  代价是每个订阅占一个 php-fpm worker，池上限 8，也就是同时最多 8 个长订阅。
- **所有 broker 操作都起子进程**（`mosquitto_ctrl`/`mosquitto_sub`/`mosquitto_pub`），
  单次操作有几十毫秒开销；用户多了 `clients` 页会明显变慢，因为每个用户都要 `getClient` 一次。
- **验证码用自拼 SVG，不用 GD。** 试过 `php83-gd`：它本体只有 380KB，但依赖链把
  `libXpm`(X11) 和 `libavif`(libaom) 一起拖进来，镜像从 35.2MB 涨到 **58.1MB**，为一张
  138×48 的图多付 23MB 不划算。现在纯字符串拼 SVG，零依赖、零体积成本。
  代价是只能画规则图形（7 段数字），做不了扭曲文字那种强变形验证码；对"内网面板 + 一次性 + 输错才出现"
  这个场景够用。
