# mosquitto-panel（带 Web 管理界面的 MQTT broker）

一个容器里跑 mosquitto 2.0.22 + nginx + php83，浏览器登录后可以看 broker 概览、管用户和 ACL、
发消息、订阅看流、翻 broker 日志。认证走 mosquitto 2.x 内置的 dynamic-security 插件，
用户和权限全部在线增删，不需要改文件重启。

镜像 `repo.local.com/mosquitto:0.1`，容器 `mosquitto`，目录 `/root/git/maintenceSh/Docker/mosquittoDocker/`。

## 做什么 / 不做什么

- 做：MQTT 1883 + MQTT over WebSocket 9001；用户增删改密、启用禁用；角色与 ACL 在线配置；发布/订阅调试；broker 日志查看。
- 做：`$SYS` 概览（连接数、订阅数、收发消息与字节、丢弃数、运行时长）。
- 不做：TLS 证书签发（只留 `/mosquitto/certs` 挂载点，证书自己放，配置按第 7 节加）。
- 不做：桥接（bridge）管理、集群、多租户、面板自身的多用户权限体系（面板只有一个管理员）。
- 不做：替换现有容器、部署上线。本目录只负责"能重建出这个镜像"。

## 身份

| 项 | 值 |
|---|---|
| 镜像 | `repo.local.com/mosquitto:0.1`（附 `0.1-4b0c3e4-dirty`） |
| 阿里云 | `registry.cn-hangzhou.aliyuncs.com/sanwenjing/mosquitto:0.1`（同 digest `sha256:1ced1a40…`） |
| 容器名 | `mosquitto` |
| 目录 | `/root/git/maintenceSh/Docker/mosquittoDocker/` |
| 容器内端口 | 1883 MQTT / 9001 WebSocket / 8080 面板 |
| 网络模式 | 默认 bridge，端口由 compose 映射 |
| 底座 | `repo.local.com/alpine:v3.23` |
| 体积 | 35.2MB（alpine 8.4 + php83 运行时约 20 + nginx 3 + openssl/websockets 1.2 + tzdata 1.4） |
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
| POST | `client.password` | `{username,password}` |
| POST | `client.enable` / `client.disable` / `client.delete` | `{username}` |
| POST | `client.addrole` / `client.removerole` | `{username,rolename}` |
| GET | `roles` | 角色 + 每个角色的 ACL |
| POST | `role.create` / `role.delete` | `{rolename}` |
| POST | `role.acl.add` / `role.acl.remove` | `{rolename,acltype,topic,access}` |
| POST | `pub` | `{topic,payload,retain,qos}` |
| GET | `stream&topic=xxx` | SSE 订阅流 |
| GET | `logs&filter=&lines=` | broker 日志尾部 |
| GET | `healthz.php` | 健康探测，broker 认证通道不通就报 fail |

`acltype` 取值：`publishClientSend` `publishClientReceive` `subscribeLiteral` `subscribePattern`
`unsubscribeLiteral` `unsubscribePattern`。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `./data` | `/mosquitto/data` | 读写 | `dynamic-security.json`（用户/角色/ACL）、`admin.secret`（面板密码）、持久化消息、面板审计库 `panel-audit.sqlite3` |
| `./log` | `/mosquitto/log` | 读写 | `mosquitto.log`，面板日志页读这个文件 |
| `./certs` | `/mosquitto/certs` | 只读 | 自备 TLS 证书，默认不使用 |
| — | `/var/www/panel` | 只读 | 面板代码，打进了镜像 |
| — | `/var/lib/mosquitto-panel` | 读写 | `$SYS` 缓存、审计库、登录失败计数（容器内匿名卷，`docker rm` 才清） |

**`data/` 是全部身份数据**，删掉就等于重建 broker：所有用户、密码、ACL、保留消息一起消失。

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
| `DATA_DIR` | ./data | dynsec 与持久化数据落盘位置 |
| `LOG_DIR` | ./log | broker 日志位置 |
| `CERT_DIR` | ./certs | TLS 证书目录（默认不启用） |

**`PANEL_PASS` 只在 data 目录为空时生效。** 已有配置时改它不会改 broker 密码，
要用面板里的"改密码"，或删 `data/dynamic-security.json` 重建（会丢用户）。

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

## 生产部署（app.local.com，2026-12-06 替换 emqttd）

生产机上原来跑的是 `repo.local.com/emqttd:2.3.6`（容器 `emqttd`，匿名卷存 data/etc/lib/log），
本镜像已经接手它的全部端口，客户端不用改任何配置。

| 项 | 值 |
|---|---|
| 生产机 | `app.local.com`（192.168.31.14） |
| 目录 | `/root/git/maintenceSh/Docker/mosquittoDocker/` |
| 镜像 | `repo.local.com/mosquitto:0.1`（digest `1ced1a40…`） |
| 端口 | 1883 MQTT / 8083 WS（容器 9001）/ 18083 面板（容器 8080） |
| 面板 | `http://192.168.31.14:18083`，`admin` / 见 `.env` 的 `PANEL_PASS` |
| 老 broker | `emqttd` 容器保留但已 `stop`，`restart` 改成了 `no`，不会自己抢 1883 |

**账号是怎么迁的。** 原 EMQ 认证走 `emq_auth_mysql`：库在 `192.168.31.6` 的 `emq`，
表 `mqtt_user`，`password_hash = sha256`，没有 salt。三个用户 `admin`/`sanwenjing`/`xiangtan`，
其中 `sanwenjing`、`xiangtan` 的 hash 都是 `8d969eef…dc6c92` —— 就是 `123456` 的 sha256，
所以直接在 dynsec 里用同名同密码重建，设备端一行配置都没动。`admin` 那串
（`436d0de6…`）不在常见口令里、sha256 也反推不出来，但它是 EMQ 的 dashboard 账号、
没有 MQTT 客户端在用它，所以没迁，面板的 `admin` 用 `PANEL_PASS` 另起。

ACL 与原库一致：原表只有一条 `{allow, $all, pubsub, #}`，等于认证用户全能收发，
所以新建角色 `all-rw` = `subscribePattern # allow` + `publishClientSend # allow`，两个用户都绑它。

**retained 迁移。** 切之前先订阅老 broker 的 `#` 抓一遍（retainer 在订阅瞬间下发全部 retained），
抓到 20 条，主要是 Home Assistant 的 MQTT Discovery（`homeassistant/*/config`，丢了 HA 实体会变哑）
和 `probe/*`、`rf8266/*`、`home/*` 的设备状态。切完逐条 `-r` 重发。备份留在生产机 `/tmp/emq_retained.txt`。

**回滚。** 老容器没删：

```bash
cd /root/git/maintenceSh/Docker/mosquittoDocker
docker stop mosquitto
docker start emqttd
```

`emqttd` 的 restart 策略已经是 `no`，回滚后记得改回 `always`（`docker update --restart=always emqttd`）。

**没有接的部分。** 原 EMQ 的 8883（TLS）和 8084（WSS）没有客户端在用，这次没映射；
要用得先往 `./certs` 放证书，再按上面「加 TLS」那节加 listener 和端口。

## 已知取舍
- **单容器三进程**，不符合"一个镜像一个主进程"。理由：面板必须与 broker 共享 dynsec 状态文件，
  拆开要共享卷 + 网络凭据。代价是三个进程的生命周期绑在一起，broker 崩了容器不会自动重启它，
  只能靠健康检查发现后 `restart` 策略兜底。
- **在线客户端列表来自日志解析**，不是 broker 的权威 API。mosquitto 2.x 的 `$SYS` 只给计数，
  没有逐客户端明细。面板读日志尾部把 connect/disconnect 配对，日志被截断或轮转后结果会失真。
  概览页那个数字和表格只是"最近日志里还在线的"，别当监控指标用。
- **日志会一直长**：`log_type all` 写 `./log/mosquitto.log`，mosquitto 自己不轮转。
  长期跑要外部 `logrotate` 或定期清空，否则几天后日志页会越来越慢。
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
