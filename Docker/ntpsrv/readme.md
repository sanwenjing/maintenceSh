# ntpsrv — 带大屏与 Web 面板、上游失联即拒服的局域网 NTP 服务器（0.3.4）

## 1. 定位

给局域网/无外网设备提供一个**可靠的本地 NTP 源**：上游走公网国家授时与阿里云，一个失效另一个立刻接管；
**一旦自己没跟上游对齐，就停止对外应答**，宁可断也不给假时间。面板首屏是一块实时时间大屏。

## 2. 身份

| 项 | 值 |
|---|---|
| 镜像（amd64） | `repo.local.com/ntpsrv:0.3.4`、`registry.cn-hangzhou.aliyuncs.com/sanwenjing/ntpsrv:0.3.4` |
| 底座 | `repo.local.com/alpine:v3.23`（内网源，无 glibc） |
| 体积 | amd64 **42.4MB**；armv7 **28.4MB**；arm64 **37.0MB** |
| 日志 | 全部走 stdout → `docker logs`；compose 里封顶 `1m × 3`。`/data` 下不写任何日志（0.3.3 起） |
| 构建参数 | `BUILD_ID` / `BUILD_COMMIT` / `BUILD_TIME` → `/etc/ntpsrv-build.json`，面板页脚与 `/healthz` 都读它 |
| 进程 | nginx（PID 1）+ php-fpm83 + chronyd + gate.php + syslogd |
| 需要的内核能力 | **无**。chronyd 以 `-x` 运行，只转发不改宿主时钟 |

## 3. 做什么 / 不做什么

做：

- 容器内 123/udp 对外授时；Web 面板（容器 80）管上游列表、白名单、切换与门控阈值、账号。
- **首屏大屏**：`HH:MM:SS` 大字 + 年月日 + 时区，时间取**服务器**（chrony 对齐过的），不是浏览器本地时钟；每 10 秒回校一次偏移。
- 上游多源并行，chrony 择优；**上游看护**：某源超过 `FAILOVER_AGE` 没更新，运行时按 IP 摘掉它逼 chrony 立刻改选，隔离 150 秒后自动加回。实测切换 **35 秒**，切换期 31 次探测 0 失败。域名上游会先解析成 IP 再匹配/摘除。
- **门控**：gate.php 占住 123/udp，只有「存在 `^*` 源、stratum 1–15、reach≠0、被选中源 LastRx ≤ GATE_MAX_AGE」四条全过才转发；否则 `drop` 不回包（或 `deny` 回 LI=3/stratum=0）。
- **策略开关（0.3）**：`strict`（默认，上面那套硬要求）/ `standalone`（纯内网、没有上游也照常授时）。切换是 chrony 运行时命令 `local stratum 10` / `local off`，不重启、不断服务。
- **手动校时（0.3）**：仅 `standalone` 下可用，按钮 + 弹窗、需要时才点。只改**对外授出的时间戳**，不碰宿主时钟。

不做：

- **不接管宿主时钟**（模式 A）。精度上限 = 宿主时钟精度。
- 不做 NTS / NTPv5、不做按客户端限速、不做上游自动优选。
- `strict` 下不写 `local stratum 10`（那等于"没上游也照样应答"，与硬要求相反）；只有你手动切到 `standalone` 才会开。
- 面板不做 HTTPS、不做多用户/角色、不做 LDAP。

## 4. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| UDP | `:123` | NTP 应答。门开才回包；门关时 `drop` 沉默 |
| GET | `/` | 大屏 + 面板。未登录跳 `setup.php`（窗口期内）或 `login.php` |
| GET/POST | `/setup.php` | 首次设置密码；窗口过了必须出示恢复码 |
| GET/POST | `/login.php` | 登录。密码栏**同时接受密码和恢复码** |
| GET/POST | `/account.php` | 改密码、重新生成恢复码 |
| GET | `/logout.php` | 退出 |
| POST | `/api.php?action=...` | `state / add / del / toggle / prefer / settings / test / apply / chpass / newrecovery / settime / cleartime / policy`。**写操作只接受 POST 且必须带 CSRF** |
| GET | `/healthz` | **免认证**，给探活用。正常 200；门关/chronyd 死/磁盘满 → 503（`standalone` 下无上游只降级为 `degraded`） |

`/healthz` 字段：`version`、`status`（`ok`/`degraded`/`failing`）、`policy`、`checks{chronyd,gate_open,disk}`、`gate{open,reason,reason_eval,source,source_name,stratum,last_age,max_age,failover_age,quarantined}`、`manual{offset,effective,state,pin,holdoff,set_at,set_by,host_jump}`、`chrony{stratum,ref,leap}`、`disk_free_mb`。

`manual.state` 五态：`none` 没设偏移 / `yielded` 有上游且偏移 ≤2s 自动让位 / `active` 正在加偏移 / `pinned` 勾了"强制，不让位" / `conflict` 有上游且偏移 >2s（不自动让位，按设定强制）/ `ignored` 当前策略下不生效。

## 4.5 策略开关与手动校时（0.3 起；0.3.1 把开关移到顶栏）

**两种策略**

| 策略 | 行为 | 对外 stratum | 适用 |
|---|---|---|---|
| `strict`（默认） | 拿不到新鲜上游就沉默，绝不发假时间 | 真实（3 级左右） | 有外网，要"可信时间" |
| `standalone` | 没有上游也照常授时，用宿主时钟自由运行 | **10**（如实降级） | 纯内网、没有上游可用 |

切到 `standalone` 要在面板弹窗里打确认字 `STANDALONE`；面板与页头会常驻一条橙色警告："已关闭上游校验，时间可能失真"。切回 `strict` 会自动清掉手动偏移。

**手动校时**（只在 `standalone` 下、按钮点开弹窗）

- 两种输入二选一：直接填**正确的日期时间**，或填**偏差**（如 `+37`、`-12.5` 秒）。上限 ±24 小时。
- 勾选框「上游恢复后自动让位」：勾上时，只要有可用上游且偏差 ≤2 秒就让位（`yielded`）；不勾则一直强制。
- 大偏差（>1 小时）与时间倒退会额外提示确认，避免按错。
- 弹窗里另有次要按钮「清除偏移」，不必切回 `strict` 也能清。
- **它只改授出的时间**：宿主 `date`、容器日志时间都不变，`chronyc tracking` 看到的本机偏差也不变——这是刻意的，容器没有 `CAP_SYS_TIME`，真改宿主会连带影响这台机器上跑的其他东西。
- 代价：偏差到小时级时，部分挑剔的客户端（如 w32time）会判"时间差太大"直接拒收。

```sh
docker exec ntpsrv php83 /html/cli.php policy            # 查看当前策略
docker exec ntpsrv php83 /html/cli.php policy standalone # 应急切纯内网模式（等价于面板操作）
```

## 4.6 armv7（玩客云）版本

镜像：`repo.local.com/ntpsrv:0.3.4-armv7`（28.4MB，`arch=arm variant=v7`）。

**它和 amd64 版的唯一源码差异是构建方式**：玩客云的 Amlogic S805 是 32 位 ARMv7，而这台构建机
拉不到 docker hub、装不了 qemu，任何 `RUN` 里执行 arm 二进制都会直接失败。所以 armv7 版走
「交叉装包 + import」，脚本是 `build-armv7.sh`：

1. 从阿里云镜像站取 `alpine-minirootfs-3.23.0-armv7.tar.gz` 铺底座（空 rootfs 里没有 busybox 和 `/etc/passwd`）；
2. 用 amd64 的 `apk --arch armv7 --root ... --no-scripts` 把 arm 包装进去——apk 只是下载解压，不执行 arm 代码；
3. `--no-scripts` 跳过了各包的 install 脚本，所以 `nginx`、`chrony` 两个用户要在文件层面补；
4. 配置改动全部用文件操作复刻 Dockerfile（`www.conf` 的 `user/clear_env`、99-ntpsrv.ini 等）；
5. `docker import --platform linux/arm/v7` 成镜像，ENV/EXPOSE/HEALTHCHECK/ENTRYPOINT 用 `--change` 打进去。

**32 位整数的硬约束**：NTP 时间戳是"1900 年起的秒数"，现在约 3.9×10⁹，已越过 32 位有符号上限。
armv7 上 PHP 的 `int` 就是 32 位，`(int)` 与 `unpack('N')` 都会溢出。所以 `gate.php` 与 `lib.php`
里所有时间戳运算都只用 `< 2^16` 的整数拼装（`ts_words` / `ts_pack`），需要加减时才升成浮点；
`api.php` 的 `server_ms` 也保持浮点，不做 `(int)`。改这些之前，armv7 上授时和拒服都会算错时间。

```sh
# 在玩客云上
docker pull repo.local.com/ntpsrv:0.3.4-armv7
docker run -d --name ntpsrv --network host \
  -e TZ=Asia/Shanghai -e WEB_PORT=8088 \
  -v /srv/ntpsrv:/data --restart unless-stopped \
  repo.local.com/ntpsrv:0.3.4-armv7
```

arm64（aarch64）版同理，脚本 `build-arm64.sh`，镜像 `:0.3.4-arm64`。

armv7 版的 image 里 `/etc/apk/repositories` 仍指向 alpine 官方 CDN（内网 apk 镜像没有 armv7 索引），
纯离线环境下容器内 `apk add` 用不了，但运行不需要它。


## 5. 目录与挂载

```
/data                      # 唯一需要持久化的目录
  ntpsrv.db                # SQLite：upstream / setting
  auth.json                # 密码 hash（bcrypt）+ 恢复码 + 首设截止时间；权限 600
  login_fails.json         # 登录失败计数（按 IP）
  session/                 # PHP 会话，容器重建不掉登录
  ipmap.json               # 域名 → IP 缓存（300 秒）
  chrony.conf / sources.d/ # 由面板生成
  chrony.drift             # chrony 漂移文件
/html                      # 面板 php（只读）
/dev/shm/ntpsrv/state.json # 门控状态（**内存盘**，每 5 秒重写；重启即丢、5 秒内重建）
```

宿主挂 `DATA_DIR`（默认 `/srv/ntpsrv`）到 `/data` 即可。`/data` 下**不写日志**：0.3.3 起 gate 的日志、
chronyd 的 syslog、nginx 访问日志、php-fpm 的 error_log 全部走 stdout（`docker logs`）。

### 日志与封顶（0.3.3）

| 项 | 做法 |
|---|---|
| 日志去哪 | 全部 stdout/stderr → `docker logs`（唯一出口，不再有 `/data/log/` 目录） |
| 上限 | compose 的 `logging: json-file, max-size: 1m, max-file: 3` → 最多 3MB 滚动；**宿主机还应在 `/etc/docker/daemon.json` 配同名 `log-opts` 兜底** |
| 健康检查访问日志 | nginx 对 `location = /healthz` 设 `access_log off`（每 30 秒一条，实测占 docker logs 的 77%） |
| chrony 日志 | 无 `log` 指令，本来就不落盘；`logdir` 已从生成的 chrony.conf 里删掉，不再建空目录 |
| 门控状态 | `state.json` 写 `/dev/shm/ntpsrv/`（内存盘）——每 5 秒一次，写 `/data` 会磨 eMMC/SD 卡 |
| 没有做的事 | 没做「日志写盘开关」：本服务日志量按条计（改配置/切策略时 1~3 条，约 1KB/天），没有高频日志，内存日志 + 旁路复制只会增复杂度。代价：`docker logs` 被滚动后旧日志就没了，要留档请接宿主机日志收集。 |

## 6. 启动

```bash
cp env.example .env      # 按需改端口
docker compose up -d
docker compose logs -f
```

首次启动后 **5 分钟（SETUP_WINDOW）内**打开 `http://<host>:8088` 会直接进"设置密码"页，免密。
超时后必须用恢复码设置——恢复码在启动日志里：

```bash
docker logs ntpsrv | grep 恢复码
```

部署前两件事必须现场确认：宿主 123/udp 有没有被 chronyd/ntpd 占着；`NTP_BIND` 要不要绑内网网卡。

## 7. 认证

- 用户名固定 `admin`。密码只存 bcrypt hash，改密码在 `/account.php`。
- **恢复码**：16 位 base32（去 `0/O/1/I`），形如 `NTPR-K7QD-3MFX-92RA-8TVB`，80 bit 熵。
  **每次容器启动重新生成，只保留最新一把**，旧码立即作废。启动时打印在 `docker logs` 里。
- 忘记密码时随时查当前这把（不重启、不断服务）：

```bash
docker exec ntpsrv php83 /html/cli.php recovery
```

- 登录页的密码框**直接填恢复码**即可登录，进去后顶部会提示"你正在用恢复码登录"。
- 改密码**不影响**恢复码——所以不存在"改完把自己锁在门外"。
- 安全件：写操作 CSRF 校验、登录失败同 IP 5 次锁 5 分钟、Cookie `HttpOnly + SameSite=Lax`、session 落 `/data/session`。
- `/healthz` 免认证，会露出 版本号/源 IP/stratum，内网可接受。

| 变量 | 默认 | 说明 |
|---|---|---|
| `NTP_BIND` / `NTP_PORT` | `0.0.0.0` / `123` | 对外 NTP |
| `WEB_BIND` / `WEB_PORT` | `0.0.0.0` / `8088` | 对外面板（容器内固定 80） |
| `SETUP_WINDOW` | `300` | 首设密码免密窗口秒数（60–86400） |
| `GATE_MAX_AGE` | `48` | 被选中源样本超过这么多秒 → 关门 |
| `FAILOVER_AGE` | `36` | 某源超过这么多秒没更新 → 摘掉它，必须小于 GATE_MAX_AGE |
| `GATE_MODE` | `drop` | `drop` 沉默 / `deny` 回 LI=3+stratum=0 |
| `GATE_POLICY` | `strict` | 启动时的策略；之后以面板/DB 为准 |
| `MANUAL_HOLDOFF_SEC` | `2` | 偏差 ≤ 此值且上游正常时自动让位（`standalone` 下） |
| `MANUAL_MAX_ABS` | `86400` | 手动偏移绝对值上限（秒） |
| `DATA_DIR` | `/srv/ntpsrv` | 宿主数据目录 |
| `IMAGE` | `repo.local.com/ntpsrv:0.3.4` | 升级/回滚改这个 |
| `TZ` | `Asia/Shanghai` | 大屏时区与日志时间 |

默认上游（不加 prefer）：`ntp.ntsc.ac.cn`、`ntp.aliyun.com`、`ntp1.aliyun.com`、`cn.pool.ntp.org`。

`prefer` 默认关：实测给某源加 prefer 后停掉它，80–120 秒仍是 `^*` 不切换，会破坏接管。

## 8. 踩过的坑

1. php-fpm 以 root 起报 `please specify user and group other than root` → 启动加 `-R`。
2. `chronyc` 一律 `506 Cannot talk to daemon`，是 `/run/chrony` 权限。`755 root:root`、`755 chrony:chrony` 都报 `Wrong permissions`，`700 root:root` 报 `Wrong owner`。正解：`chown chrony:chrony /run/chrony && chmod 700`。
3. chrony 配置**不支持行内注释**：`server X iburst # 备注` 会让整行被丢弃，而 `chronyc reload sources` 照样 200。
4. chronyd 只写 syslog → entrypoint 起 `syslogd -n -O /dev/stdout`。
5. `/data` 要 chown 给 chrony，否则 driftfile 写不进（0.3.3 起已无 `/data/log` 目录）。
6. `apk update` 单独一层白吃 2.9MB（45.2 → 42.3MB 就是合并它省下的）。
7. 门控不能按"chrony 说没说同步"判：源全死后 150 秒它仍报 `Leap status: Normal` 并按 stratum 3 应答，必须看 `^*` 那行的 `LastRx`。
8. chrony 自己判源失效要等 reach 归零 ≈128 秒，所以必须有看护脚本主动 `chronyc delete`。
9. **`chronyc -n sources` 只给 IP，配置里写的是域名**。不做 IP↔域名映射，面板永远显示"待生效"，而且 `chronyc delete <域名>` 回 `503 No such source`，看护等于没做。正解：解析 A 记录缓存到 `ipmap.json`，按 IP 匹配与摘除。
10. **php-fpm 的 `clear_env`**：www.conf 里若没有 `clear_env` 这一行，sed 不会帮你加，环境变量进不到 pool，`getenv('TZ')` 拿不到 → 大屏时区退成 UTC。Dockerfile 补了 `grep -q || echo >>`，PHP 侧再退回读 `/etc/localtime`。
11. 冒烟容器端口没清就重跑：`Bind for 127.0.0.1:18xxx failed` 看着像构建失败，其实构建成功。
12. `docker run --rm --entrypoint sh <镜像> -c '...'` 才是覆盖入口的写法；直接 `docker run --rm <镜像> sh -c '...'` 会先跑 entrypoint 把服务拉起来，容器永不退出，测试脚本挂死。
13. **NTP 包的字段偏移**：0 头 / 1 stratum / 12–15 refid / 16–23 reference / **24–31 originate(T1)** / **32–39 receive(T2)** / **40–47 transmit(T3)**。手动校时只能改 T2、T3。**绝不能改 originate**——客户端会核对它是否等于自己发出的 T1，改了整条应答直接被判无效（实测表现为客户端报 `No suitable source for synchronisation`，而自己写脚本读包会读出一堆天文数字）。
14. **`chronyc local stratum 10` 不是立刻生效的*降级***：已同步时开 local，它仍按真实 stratum 3 应答（这是对的）；但反过来，源全没了它也可能继续按旧的 stratum 3 应答好几分钟（见坑 7）。所以"我在纯内网授时"这件事由门控如实标注：`standalone` 且当前判定不过时，把应答的 stratum 字节改写成 10。
15. **门控主循环里不要做 DNS**。`dns_get_record` 在纯内网/上游不可达时会阻塞数秒，整个 123 端口跟着卡。正解：IP 映射只读 `ipmap.json`，解析放到独立刷新里。
16. 测 NTP 一定要把 UDP 映射出来或进容器测：只映射了 Web 端口时，从宿主机打 123 是"必然失败"，很容易误判成功能没做对。
17. **32 位架构上 NTP 时间戳会溢出**（armv7 = 32 位 PHP）。3.9×10⁹ 秒放不进 32 位 `int`，`(int) floor(microtime(true)+2208988800)` 与 `unpack('N')` 都会静默算错。正解是拆成 4 个 16 位字（`ts_words`/`ts_pack`）。这个坑在 amd64 上永远看不见。
18. **`ctype_print()` 不是 PHP 核心函数**：alpine 上要单独装 `php83-ctype`，漏了会让"探测候选上游"直接 500（`Call to undefined function`）。这个 bug 在 0.3.2 才被真机测出来。
19. **交叉装 armv7 包时 `apk` 的信任链**：① `--keys-dir` 是相对 `--root` 解析的，公钥必须先放进目标 rootfs；② 底包 `/etc/apk/keys` 只有 3 把，而 3.23 的 armv7 索引是 `616adfeb` 签的，缺这把就一路 `UNTRUSTED signature`、报"no such package"；③ 完整 14 把钥匙在 `alpine-keys` 包的 `/usr/share/apk/keys` 下，不在它的 `/etc/apk/keys`。
20. **日志落在 `/data` + docker json-file 默认无上限**（0.3.2 及以前）：gate 输出重定向到 `/data/log/gate.log` 无轮转，上游抖动时 10 小时写出 50KB；`docker run` 不配 `--log-opt` 时 stdout 也不封顶（10 小时 260KB，其中 77% 是 healthz 的 nginx 访问日志）。0.3.3 起：gate 走 stdout、healthz 关访问日志、compose 配 `max-size/max-file`，宿主机 daemon.json 再兜一层。
21. **`/run` 在容器里不是 tmpfs**：它是 overlay 可写层，写进去照样落盘。要内存盘得用 `/dev/shm`（docker 默认挂 64MB tmpfs）或在 compose 里显式 `tmpfs:`。`state.json` 因此放 `/dev/shm/ntpsrv/`。
22. **看门狗用 `pgrep -f` 判活会误判一次**：`php83 gate.php &` 之后立刻 `pgrep -f gate.php`，子进程可能还没 exec（命令行还是父 shell）→ 判"gate 没了"→ 再拉一个，结果每次启动都跑着**两个 gate**（0.3.3 及以前，docker logs 里能看到两条 `gate up` / `gate OPEN`）。正解：`GATE_PID=$!` + `kill -0 "$GATE_PID"`，与 chronyd 同一写法。0.3.4 修。

## 9. 已知取舍

- **模式 A 的精度天花板**：容器不改内核时钟，`chronyd -x` 只转发。宿主漂多少客户端就跟着漂多少。
- **门关时客户端看到的是超时**，不是"NTP 拒绝"。`drop` 是刻意的：沉默好过给假时间。
- **恢复码每次启动换新**：更安全，但重启后旧码作废；忘记密码且日志被轮转清掉时，用 `cli.php recovery`，或重启容器（重启会让服务断约 20–40 秒）。
- **首设窗口 5 分钟**：部署完没人管就会过期，之后必须用恢复码设置。窗口起点写在 `auth.json` 里，**容器重启不会重新开窗**，否则等于没有窗口。
- **恢复码在日志里就等于在 root 手里**：能读 `docker logs` / `docker exec` 的人本来就是宿主 root，这条信任边界是有意的；面板任何地方都不显示恢复码。
- **切换靠删源实现**：`chronyc delete` 只改运行时状态、不落盘，重启即恢复配置；代价是该源历史统计要重新积累。
- **门控判定粒度 5 秒**：更短的抖动靠 `GATE_MAX_AGE` 兜。
- **一容器五进程**（nginx/php-fpm/chronyd/gate/syslogd）与"一容器一进程"相悖。理由是门控必须和 NTP 应答同生命周期，拆开就无法保证"门关 = 不服务"。PID 1 是 nginx，`docker stop` 481ms。
- 面板不做 HTTPS；仅限内网，要暴露就前面加反代。
- **`standalone` 下没有"真理"**：时间来自宿主时钟自由运行 + drift 修正，会漂。它解决的是"没有外网也要有个能对上号的时钟"，不是"高精度"。
- **手动偏移是"整段平移"**：授出去的时间与真实时间之间是固定差值，不修正宿主的漂移速率。要长期准确，还是得让它偶尔连一次上游。
- 镜像已推两处：内网 `repo.local.com/ntpsrv:0.3.4`、阿里云 `registry.cn-hangzhou.aliyuncs.com/sanwenjing/ntpsrv:0.3.4`；armv7 / arm64 版同样两处都有（`0.3.4-armv7`、`0.3.4-arm64`）。源码在 `github.com/sanwenjing/maintenceSh` 的 `Docker/ntpsrv/`。
- **日志只留 `docker logs`、封顶 3MB**：滚动掉的旧日志就没了，没有旁路写盘或归档（0.3.3 权衡，见「日志与封顶」）。要留档请宿主机接日志收集。
- **容器重建后门控状态有几秒空窗**：`state.json` 在内存盘，重建后前 ~5 秒 `/healthz` 的 `gate.reported_at` 为 0、`stale_sec` 为 null；docker 探活的 `start-period 60s` 覆盖了它。
- **armv7 / arm64 版共用一套源码**，只是构建方式不同（交叉装包），行为差异见 4.6。
- **armv7 版未经真机执行验证**：构建机上跑不了 arm 二进制，只核了架构、二进制类型、用户名与目录结构。首次运行验证必须在玩客云上做，预期会有需要现场调的地方（内存 1GB、老内核 3.10）。
