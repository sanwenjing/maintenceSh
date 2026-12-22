# meson8b-builder（玩客云固件构建站，一个容器搞定）

> 更新（2026-12-23）：当前镜像 `repo.local.com/meson8b-builder:0.13.28`，底座 `kwrt`。正文里部分内容是 0.4 时期的（本地 360 个 ipk 等已被内网镜像站取代），**最新经验见文末「0.13.x 经验补记」**；0.13.18 起新增功能套餐、专家模式和版本改动记录，0.13.19 起页面压成单张功能卡（傻瓜/专家模式切换）并把次要区域折叠，0.13.20 修复 LuCI 路由页三张表空白，0.13.21 主机名按网卡 MAC 自动唯一，0.13.22 移除首启 system reload 修复刷机后起不来，0.13.23 SMB 支持 Tailscale 且默认匿名可读写，0.13.24 修复无线 phy 漂移与看门狗重复动作并默认开启 Tailscale/LED，0.13.25 修复 LED 首启默认配置引号错误并补齐 interval=50，0.13.26 构建窗口改为浅色五阶段流程进度条（接口新增 `progress`），0.13.27 进度面板改为持久 DOM 局部更新 + 本地平滑读秒 + 日志不抢滚动 + 后端增量进度解析，0.13.28 KWRT 包源改由环境变量生成并移除本地 offline 兜底源，见文末。

给「只想给玩客云刷个够用固件」这件事做的本地站点：浏览器勾选需要的功能，服务端用 OpenWrt
ImageBuilder 现场拼出裸盘镜像，再套 Amlogic v2 模板打成 `*_burn.img.gz`，点一下下载，USB Burning Tool 直接导入烧进 eMMC。
对标 openwrt.ai 的功能，但只服务一台设备（Thunder OneCloud / amlogic-meson8b），砍掉在线商店和
上万种组合，保留真正的选择权（共享 / 打印 / 组网 / 无线网卡）。

镜像 `repo.local.com/meson8b-builder:0.13.28`，容器 `meson8b-builder`，
目录 `/root/git/maintenceSh/Docker/meson8b-builder/`，监听宿主 `8099`。

0.4 相对 0.3 的三处实质改动（都是照着 openwrt.ai 的 kwrt 12.08 玩客云包对齐的）：

1. 引导分区改成 32MB、内核不压缩（见「踩过的坑」里 `mkfs.fat: Disk full` 那条）；
2. 烧录模板换成 kwrt 官方 12.08 包（48MB，sha256 `6b26a211…324`）；
3. 页面新增「后台与网络」四项：后台地址（默认 `192.168.23.1`）、root 密码（默认 `admin`）、
   WiFi 名称、WiFi 密码；写进镜像的做法是 `/etc/uci-defaults` + 一个 `S95wifiset` 开机脚本，
   跟 kwrt 一样，不写服务端逻辑。

## 做什么 / 不做什么

- 做：单一 target（amlogic/meson8b）、单一 profile（thunder-onecloud）的固件定制与编译；
  勾选项 → 包列表 → ImageBuilder → 裸盘镜像 → 套模板打 Amlogic v2 烧录包 →
  `*_burn.img.gz` + `.manifest` 下载；任务串行排队，日志可回看。
- 做：「文件与打印共享」不再当勾选项，直接进底座必装：`kmod-fs-ksmbd` + `ksmbd-server`
  （真能共享，不只是内核模块）、`kmod-usb-printer` + `p910nd`、`automount` + UAS、
  `kmod-fs-ntfs3`（NTFS 读写走内核原生，不依赖 ntfs-3g）。
- 做：页头角落提供 Windows 刷机工具的小链接，点开弹窗看下载、大小与 sha256（`/files/<名>`），
  工具本身放在 `/data/static`，换版本不用重打镜像。
- 做：后台与网络四项（后台 IP / root 密码 / WiFi 名密码）做成表单，默认 `192.168.23.1` + `admin`，
  允许改。落地方式：`/etc/uci-defaults/99-onecloud-defaults`（首启一次，改完自动删）改
  `network.lan.ipaddr` 和 root 密码；`/etc/init.d/wifiset`（`S95`，带 `/etc/.onecloud-wifi-done`
  标记）在每次开机补配无线——玩客云本体没无线，这是给 USB 网卡用的，插得晚也能补上。
  升级固件不会把用户改过的设置顶回去（脚本只在首启那一次生效）。
- 做：构建前用 ImageBuilder 的本地包索引核对勾选项，缺包直接在页面上标出来并拒绝提交，
  不给出「点了却编不出来」的假承诺。
- 不做：OTA / sysupgrade（玩客云没有 sysupgrade 分区方案，只能拆机刷）；
  不做多设备、多架构、在线包商店；不做固件推送与设备管理。
- 不做：源码编译。镜像里不含 gcc/工具链，扩展性受本地 ipk 包源限制（见第 9 节）。

## 身份

| 项 | 值 |
|---|---|
| 镜像 | `repo.local.com/meson8b-builder:0.13.28` |
| 容器 | `meson8b-builder` |
| 宿主端口 | `8099` → 容器 `8000` |
| 网络 | bridge（`docker run`/compose 默认），无 privileged、无 docker.sock |
| 资源上限 | `--memory 6g --cpus 8` |
| 底座 | `repo.local.com/ssh-ubuntu:1.0`（Ubuntu 24.04 + py3.12） |

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 配方页（勾选项、实际包列表实时预览） |
| GET | `/healthz` | 探活：`status` / `imagebuilder` / `burn_ready` / `disk_free_gb` / `queue` |
| POST | `/api/build` | body `{"items":["zerotier","wpad",…],"extra_packages":["aria2"],"custom":{"lan_ip":"<LAN_IP>","root_password":"<ROOT_PASSWORD>","wifi_ssid":"","wifi_key":""}}` → `{"id":"…","queue_pos":1}`；`extra_packages` 可选（专家模式包名，最多 120 个，服务端会校验包源与排除项）；缺包或参数不合法返回 400 |
| GET | `/api/job/<id>` | 状态、耗时、产物列表，运行中附 `tail`（日志尾 4KB）；附 `progress`（`state`/`pct`/`stage_index`/`stage_name`/`detail`/`packages_done`/`substage`/`stages`，由日志实时推导；0.13.27 起后端按日志增量缓存，只解析新增字节） |
| GET | `/api/jobs` | 全部任务摘要 |
| GET | `/api/packages/search?q=aria2` | 页面鉴权后可用：搜索全量包索引（至少 2 个字符，返回前 60 个：name/desc/size/section） |
| POST | `/api/packages/deps` | 页面鉴权后可用：body `{"packages":["aria2"],"existing":["luci",…]}`，返回依赖闭包预览 `resolved/extra/missing/total_kb`（仅预览，最终以 ImageBuilder 为准） |
| GET | `/out/<id>/<文件名>` | 下载产物（`Content-Disposition: attachment`） |

`/api/build` 的 400 形态：`{"error":"本地包源缺包，编出来会失败：p910nd 缺 luci-app-p910nd"}`。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `/srv/meson8b-builder` | `/data` | 读写 | 全部状态，容器无状态 |
| `/srv/meson8b-builder/ib` | `/data/ib` | 读写 | ImageBuilder 解包树（337MB），`make image` 在它里面跑 |
| `/srv/meson8b-builder/ib/packages` | `/data/ib/packages` | 读写 | 本地 ipk 包源 + `Packages` 索引（360 个，40MB） |
| `/srv/meson8b-builder/template` | `/data/template` | 读写 | `meson8b-burn-template.img.gz`（**kwrt 官方 12.08 玩客云包，48MB**，boot 分区 32MB），打包烧录包的骨架；旧的 05-31 包留在 `meson8b-burn-template-0501.img.gz.bak`（boot 只有 16MB，别再用） |
| `/srv/meson8b-builder/static` | `/data/static` | 读 | 给用户直接下载的第三方工具（`Amlogic-USB-Burning-Tool-v2.1.6.8.exe`，8.1MB） |
| `/srv/meson8b-builder/build_burn.py` | `/data/build_burn.py` | 读 | 拆分区 → 取内核去压缩 → 套 32MB 引导分区 → 打包 → 三重校验 → 压缩，`server.py` 在 make 成功后调它 |
| `/srv/meson8b-builder/out/<job>/files` | `/data/out/<job>/files` | 写 | 本次任务的文件层（`etc/uci-defaults/99-onecloud-defaults`、`etc/init.d/wifiset`），用 `FILES=` 交给 ImageBuilder，跑完留着便于复查 |
| `/srv/meson8b-builder/amltool.py` | `/data/amltool.py` | 读 | Amlogic v2 包的解析/重建/打 sparse，`build_burn.py` 依赖它 |
| `/srv/meson8b-builder/out/<job>` | `/data/out/<job>` | 读写 | 产物 `.img.gz` / `.manifest`，删掉即释放 |
| `/srv/meson8b-builder/jobs/<job>.log` | 同 | 读写 | 每次构建的任务日志（每任务上限 10MB，超过原地截断留尾部；最多保留最近 20 个） |
| `/srv/meson8b-builder/tmp` | `/data/tmp` | 读写 | `TMPDIR`，解包临时区 |

镜像里只有 `app/server.py`、`app/recipes.json` 与 `app/changelog.json`。ImageBuilder 与包源都在宿主上，
换 ImageBuilder 版本只换目录、重启容器即可，不用重打镜像。

## 启动

```bash
cd /root/git/maintenceSh/Docker/meson8b-builder
docker build --network host -t repo.local.com/meson8b-builder:0.13.28 .
./run.sh                       # 本机 docker 是 29.x + compose v1，走 docker run（见第 8 节）
# 等价于：docker run -d --name meson8b-builder --restart unless-stopped \
#   -p 8099:8000 -v /srv/meson8b-builder:/data --memory 6g --cpus 8 \
#   -e DATA_DIR=/data -e PORT=8000 -e STACK=kwrt \
#   -e KWRT_REPO_BASE=http://repo.local.com:8080/kwrt -e KWRT_KERNEL=6.12.121 \
#   repo.local.com/meson8b-builder:0.13.28
```

- 看日志：`docker logs -f meson8b-builder`（Docker json-file 限制 `max-size=1m`、`max-file=1`，访问日志已关闭，健康检查不刷日志）
- 探活：`curl -s localhost:8099/healthz`
- 停：`docker rm -f meson8b-builder`
- 页面：`http://192.168.31.33:8099/`

### 日志与上限

| 日志 | 位置 | 上限 / 保留 |
|---|---|---|
| 容器 stdout/stderr | Docker json-file，`docker logs meson8b-builder` 查看 | `max-size=1m`、`max-file=1`（约 1MB 封顶） |
| 任务构建日志 | `/srv/meson8b-builder/jobs/<job>.log`（容器内 `/data/jobs/<job>.log`） | 每任务 10MB；超过后同 inode 原地截断只留尾部；启动时和每次构建前回收，最多留最近 20 个（运行中/队列中/已标记保留的不动）；进度增量解析用 inode + 文件头指纹 + mtime 识别截断/重写 |
| API 审计日志 | `/srv/meson8b-builder/api_audit.jsonl`（权限 0600） | 1MB 封顶；超过后同 inode 原地截断，保留后半段完整 JSONL 行（约 512KB） |
| 管理员恢复码 | 容器内 `/dev/shm/meson8b-recovery-code.txt`（内存盘） | 仅本次启动 5 分钟内有效，不写容器日志；过期或使用后即删；读取：`docker exec meson8b-builder cat /dev/shm/meson8b-recovery-code.txt` |

- 说明：任务日志截断只影响回看历史（`/api/job/<id>` 只取末尾 4KB，足够；编译失败判定和最终 `OK` 解析也都依赖尾部，不受影响）。

## 配置

| key | 默认 | 作用 |
|---|---|---|
| `DATA_DIR` | `/data` | 数据根，`ib/`、`kwrt/`、`kwrt-files/`、`template/`、`out/`、`jobs/`、`tmp/` 都在它下面 |
| `PORT` | `8000` | 容器内监听端口 |
| `STACK` | `kwrt`（`run.sh` / compose） | 底座选择：`kwrt` 或 `legacy`；`server.py` 自身缺省是 `legacy`，所以启动时必须传 |
| `KWRT_REPO_BASE` | `http://repo.local.com:8080/kwrt` | KWRT 包缓存站根地址；启动时生成 7 条 `src kwrt_*`（core/base/packages/luci/routing/video/kiddin9）写入 `/data/kwrt/repositories.conf` |
| `KWRT_KERNEL` | `6.12.121` | KWRT 内核版本，拼进 `kwrt_core` 的 `targets/amlogic/meson8b/<版本>` 路径 |
| `BUILD_ID` / `BUILD_COMMIT` / `BUILD_TIME` | `dev` / `unknown` / `unknown` | 构建元信息，`/healthz` 可见 |
| `SOURCE_DATE_EPOCH` | `1735689600` | 产物可复现用的固定时间戳（见第 8 节） |

无密钥、无外部账号；KWRT 包源只走内网缓存站（默认 `repo.local.com:8080/kwrt`），不直连上游。
`/data/kwrt/repositories.conf` 每次启动由 entrypoint 按环境变量重写，改源请改 compose / run.sh，不要手改宿主配置；源配置变化会自动清掉 `/data/onlineidx/kwrt_*.txt` 预检缓存。`/data/kwrt/dl` 只作为 opkg 下载缓存，不再作为 `offline` 包源。

## 踩过的坑

- 症状：`prepare_rootfs` 报 `bash: syntax error near unexpected token ';'`。
  原因：IB 的 `include/rootfs.mk` 里 apk 分支用 `$(if $(IB),,…)` 展开成空语句，
  `if [ -z "" ]; then fi` 直接语法错。解法：改成 `$(if $(IB),true,…)`（`patch_ib.py` 已落进 IB 目录）。
- 症状：`mkfs.fat: SOURCE_DATE_EPOCH is too big or contains non-digits: ""`。
  原因：IB 打包时 `include/version.mk` 里的 `SOURCE_DATE_EPOCH:=` 没被替换成真值，
  子 make 重新 include 时把环境变量覆盖成空串。解法：改成
  `SOURCE_DATE_EPOCH:=$(or $(SOURCE_DATE_EPOCH),1735689600)`，并在 `run` 环境里也兜一个值。
- 症状：`Cannot install package opkg.` / `Unknown package 'xxx'`。
  原因：IB 自带 `.config` 里开着 `CONFIG_USE_APK`，而包源是 ipk；且 `repositories.conf` 的
  `file:packages` 是相对 **IB 目录**的，外部拷到 `/srv/.../packages` 的 ipk 它看不到。
  解法：用 opkg 配置重出 ImageBuilder，ipk 灌进 `ib/packages/`，再 `make package_index` 重建索引。
- 症状：`docker-compose up -d` 报 `KeyError: 'ContainerConfig'`。
  原因：本机 docker 29.x + docker-compose v1，v1 读新镜像的 inspect 结果缺键。
  解法：用 `run.sh` 里的 `docker run`；compose 文件留作声明用途。
- 症状：勾了 ksmbd/iperf3 之类的项，构建才失败。
  原因：本地包源只有 357 个 ipk，远不是全量 feed。解法：页面用 `ib/packages/Packages` 做前置校验，
  缺包项置灰并写明缺哪些，`/api/build` 直接 400。
- 症状：`make -j8 package/feeds/packages/samba4/compile` 长时间不动。
  原因：拉源码卡在 github（31.33 到 github 只有 40KB/s 量级），`curl` 挂住不返回。
  解法：先把 tarball 从 `mirrors.aliyun.com` 灌进 `dl/` 再编；或干脆接受「包源只覆盖已编过的包」。
- 症状：USB Burning Tool 导入产物直接「解析烧录固件失败」。
  原因：ImageBuilder 出的是 ptgen 画的裸 MBR 盘镜像（`0x1B8` 处有 `OWRT`），
  Burning Tool 只认 magic `0x27b51956` 的 Amlogic v2 包。解法：以 kwrt 真包为模板，
  把 boot/rootfs 换成我们的、重算 crc 与 VERIFY sha1（`amltool.py` + `build_burn.py`）。
- 症状：IB 出镜像时 `mkfs.fat: Disk full`，内核 19.98MB 塞不进 16MB 的 boot 分区。
  当时的解法（错的）：把内核真 gzip 成 7.2MB 再 `mkimage -C gzip`。能打包、能烧到 100%，
  但**机器起不来**：灯常亮、网口无 link、没有 IP——u-boot 那一步是过的，内核没跑起来。
  正解（0.4 起的做法）：不要压内核，把 boot 分区做到 32MB。依据是拆 kwrt 官方 12.08 包：
  它的 boot 分区 32MB、内核 19.1MB `comp=0`，同一台机器（同一套 bootloader，sha1 一致）
  用户实测能刷能起；而 05-31 那版模板才是 16MB + 14.3MB 内核。所以
  `build_burn.py` 现在改成：从模板取 32MB 的 FAT（含 kwrt 的 `boot.scr`、DTB 原件不动），
  把 IB 的 uImage 解压、重算 size/dcrc/hcrc（`comp=0`）后原地写回，
  只改目录项长度，簇链不动；内核 19.06MB 对 32MB 分区余量足够。
  校验：回读 uImage 头 + `data crc` + 目录项三者一致，任何一项不符就不出包。
- 症状：`Cannot install package ksmbd-server.`（`pkg_hash_check_unresolved: cannot find dependency flock / umdns`）。
  原因：上游把 `umdns`（mDNS 广播）和 `flock` 写进 `Depends`，而本地包源里没有名字叫 `flock` 的包
  —— `flock` 实际是 busybox applet（镜像里 `bin/flock` 本来就有）。
  解法：编出 `ksmbd-server` + `libnl-core200` + `libnl-genl200` 塞进包源，
  再用 `fix_deps.py` 从 control 里摘掉这两个名字后重打 ipk。
- 症状：`make package/feeds/packages/ksmbd-server/compile` 报 `No rule to make target`。
  原因：feed 目录名是 `ksmbd-tools`（PKG_NAME），子包才叫 `ksmbd-server`；
  且 `.config` 里 `CONFIG_PACKAGE_ksmbd-server` 未开时 `make` 直接「Nothing to be done」。
  解法：开 `CONFIG_PACKAGE_ksmbd-server=m` + `libnl-core=m` + `libnl-genl=m`，
  目标写 `package/feeds/packages/ksmbd-tools/compile`。

## 已知取舍

- 包源是本地 360 个 ipk（40MB），不是全量 feed（arm_cortex-a5_vfpv4 全量约 9917 个 / 4.39GB）。
  好处是断网也能编、速度快；代价是配方里只能出现「已编过」的包，Samba4 / vsftpd / iperf3 /
  luci-app-zerotier 这类现在点不了。扩包源是下一步，不是本版能力。
- 烧录包是「以 kwrt 真包为模板」拼出来的：头、u-boot（UBOOT_COMP）、DDR 参数、
  bootloader/resource、`boot.scr`、DTB 用的都是模板里的原件，只有内核和 rootfs 是我们编的。
  这换来了 Burning Tool 一定认，代价是模板的 u-boot 版本跟着 kwrt 走，我们不能单独升级它。
  顺带：模板的 boot 分区是 32MB、我们 rootfs 是 1004MB（kwrt 官方只放 400MB，靠首启
  `resize2fs` 撑满）。两边尺寸不一致没问题——烧录工具按包里的镜像建分区；只是要记住
  「boot 一定要比内核大出余量」这条硬约束。
- 只出一个产物 `*_burn.img.gz`（拆机烧）。在线 `dd` 版没做：用户明确说「搞一个烧录包就行了」。
- 刷机工具是 Amlogic 的官方 exe，我们只做内网转发、不改它，页面上给 sha256
  让人能核对。它装驱动、可能被杀软报风险，这个锅我们背不了，只能写清楚。
- 玩客云只有 1.0 / 1.1 两个硬件版本，但**只有一个模板**：两版用同一份 u-boot / DDR 参数，
  同一个烧录包通刷（用户实测确认，2026-12-12 起页面上的「硬件版本」单选已删除）。
  真要分版本，值得分的是 kernel/DTS 而不是烧录模板。
- 后台 IP / root 密码 / WiFi 只做「首启写一次」：之后用户在 LuCI 里怎么改都不受我们影响。
  代价是不能替用户「锁定」配置；想要每次升级都强制回写，得改成常驻脚本，没做。
- WiFi 只在 `/etc/config/wireless` 已存在时生效（也就是插着 USB 网卡开过机）。
  没插网卡时脚本什么都不做，下次开机再试——所以插上新网卡后可能需要重启一次。
- `ksmbd-server` 的 `umdns`/`flock` 依赖被摘掉：`flock` 由 busybox 提供，
  `umdns` 只影响 mDNS 广播，不影响 SMB 本身。要恢复就重编这两个包再重建索引。
- 任务严格串行（单 worker）。ImageBuilder 装包是 IO 密集，并发只会把内存和盘打满，收益不值。
- 镜像不烤 ImageBuilder（337MB），全靠 `/data` 挂载。代价：`/data/ib` 目录结构对了容器才能用，
  `/healthz` 里 `imagebuilder:false` 就是这里没挂好。
- 每次构建的输出目录不去重、不自动清理，产物堆在 `/srv/meson8b-builder/out/`，得手工删。
- 没有鉴权。内网自用；要暴露到公网，得自己在前面加一层认证。
- 玩客云 1.0 / 1.1 共用同一个 profile（`thunder-onecloud`，DTS 为 `meson8b-onecloud`）
  和同一个烧录模板，页面不再区分硬件版本。

## 已知坑：内核 6.18 的模块 BTF

内核开了 `CONFIG_DEBUG_INFO_BTF`，而 ipk 打包时会 strip 模块，`.BTF` 段被破坏，
启动时 `failed to validate module [cfg80211] BTF: -22`，整个无线模块链（cfg80211/mac80211/mt76/rtl/rtw88）
全部加载失败 —— 表现是「没有任何 radio、LuCI 无线菜单空白」。

处理：
1. 包库里的 kmod ipk 已经全部剥掉 `.BTF`/`.BTF.ext` 重打过（`tools/strip-btf-from-ipk.sh`，幂等，可直接重跑）。
2. `target/linux/amlogic/meson8b/config-6.18` 里已加 `# CONFIG_DEBUG_INFO_BTF is not set`，
   下次重编内核不会再产生 BTF（注意：重编内核会改 ABI，`ib/packages` 与 `feed/` 需整批重编）。
3. 临时救砖：把剥好的 `.ko` 覆盖到设备 `/lib/modules/<ver>/`，`kmodloader` 或重启。


---

## 0.13.x 经验补记（2026-12-19，kwrt 底座）

### 出包 / 上线

- 版本号 = 镜像 tag：`TAG=0.13.x bash build.sh`（先检查 feed 的 180 个 kmod 是否已剥 BTF）→ `IMAGE=repo.local.com/meson8b-builder:0.13.x STACK=kwrt bash run.sh` → `curl -s 127.0.0.1:8099/healthz` 看 `version` / `build_commit`（commit 短 hash 会被烧进镜像）。
- 包源固定写域名：`http://repo.local.com:8080/kwrt/...`（**不用 IP**）；缺包判定 = 底座索引 ∪ `repositories.conf` 每条 src。
- 容器重建后要重新投构建任务：`docker cp /tmp/submit_new.py meson8b-builder:/tmp/ && docker exec meson8b-builder python3 /tmp/submit_new.py`（`authn.create_key` 现生成 key → `POST /v1/builds`），再轮询 `GET /v1/builds/<id>`；产物在 `/srv/meson8b-builder/out/<job>/`（`*_burn.img.gz` + `.manifest`）。
- 文件层有两个副本：git 仓库 `kwrt/files` 和宿主 `/srv/meson8b-builder/kwrt-files`，**运行时读宿主那份**；两处同改、md5 一致、权限 755。
- 0.13.8 起底座移除 filebrowser（`luci-app-filebrowser` + `filebrowser`）：从 `base_packages` 删掉并进 `exclude_packages`（防依赖带回）；包体 143.8MB → 128.7MB。

### kwrt 底座首启脚本（/etc/uci-defaults，按文件名序执行）

| 事 | 底座默认 / 坑 | 我们的做法 |
|---|---|---|
| root 密码 | `99-default-settings` 首启会执行 `(echo root; echo root) \| passwd root` 把 root 密码重置成 root；而且 busybox 没编 passwd applet，passwd 静默失败 | 密码单独放 `zz-buildstation-rootpw`（排在 99 之后），直接 sed 改 `/etc/shadow` 的 SHA-256（`$5$`）哈希 |
| Argon 暗色 | 默认 `mediaurlbase=/luci-static/bootstrap` | 首启 set `luci.main.mediaurlbase=/luci-static/argon`、`argon.@global[0].mode=dark` |
| ZeroTier | `/etc/config/zerotier` 默认 `enabled 0`，守护进程不跑 | 包加 `luci-app-zerotier`；首启 `zerotier.global.enabled=1` |
| USB 网卡自动上游 | kwrt 没有 tether 逻辑 | `tether-up` + `/etc/hotplug.d/net/40-usb-tether` + `/etc/init.d/tether-ensure`（20 秒看门狗）；`network.tether` = dhcp / metric 20 / usb0 + firewall wan 区 |
| SSID | 缺 MAC 后缀 / 频段后缀；换卡/拔卡配置不跟着走 | 0.13.13 起 `/usr/sbin/wifi-reconcile`（开机 + hotplug ieee80211/usb/net）与实机 phy 对账：有卡生成 `OpenWrt-<MAC6>-<频段>`（5G 优先）、拔卡删 radio/iface、换卡 SSID 后缀按新 MAC 重算；网页改过的密码/加密存 `/etc/wifi-profile.conf` 继承（已进 sysupgrade 备份）；`92-wifi` 与 `wifi-auto.done` 已废弃 |

### 烧录规范（USB Burning Tool v2.1.6.8）

- 「烧录成功后重启设备」永远不勾。
- 顺序：点开始（日志 `Enable burning 1`）→ 等 `burn_complete 3` → **立刻点「停止」**（日志 `User click stop button` / `Enable burning 0`，按钮从「停止」回「开始」）→ 才能模拟拔插 / 断电重启。`burn_complete` 后工具还是 armed 状态，不点停止就重启，设备又进烧录模式会被再烧一遍。
- 日志：`%LOCALAPPDATA%\Amlogic2\USB_Burning_Tool\log\YYYY.MM\YYYY.MM.DD\YYYY.MM.DD-HH.txt`；开始/停止是同一个控件（id 1002，文字在「开始 / 停止」间切换）。
- 自动化教训：别用「日志文件 mtime 新」判定 burn_complete（文件一直在写，会命中上一轮的旧行）；也别按控件 ID 盲点（按钮已是「开始」时再点就又 armed，实测踩过）。正确做法：先读按钮文字 → 只认 armed 之后新增的日志片段 → 点停止后确认 `Enable burning 0` 且按钮回「开始」→ 才动 USB。

### 上机验证清单（ssh root@<ip>，密码 admin；重烧后先删 known_hosts）

- 无线：`uci show wireless`（ssid / psk2 / key / band / channel / htmode）
- 主题：`uci get luci.main.mediaurlbase` = /luci-static/argon；`uci get argon.@global[0].mode` = dark
- 服务：`uci get zerotier.global.enabled` = 1；`ps w | grep -E zerotier\|dockerd\|tether-ensure`
- tether：`uci show network.tether`、`ip link`（usb0）、`logread | grep tether`
- U 盘挂载：先看内核有没有认到盘（`cat /proc/partitions`、`ls /sys/bus/usb/devices`、`dmesg`），再看 `cat /proc/mounts | grep /mnt/disk` 和 `uci show ksmbd`。实测 sda1(ext4) → /mnt/disk1 + ksmbd 自动多一条 disk1 共享；没认到盘多半是没插好 / 供电 / hub，不是 diskmgr 的问题。
- SD 卡挂载：`cat /proc/mounts | grep /mnt/disk`；`/proc/partitions` 应有 mmcblk0 + mmcblk0p1；不该再有 `/mnt/mmcblk1p1` 或 ksmbd 里的 mmcblk1p1 共享（那是 eMMC boot 分区）+ 插卡无 p1 时 diskmgr 会自动 `partx -u`（`logread -t diskmgr`）
- 共享（0.13.23 起）：`uci show ksmbd` 应有 `ksmbd.diskN=share`（path=/mnt/diskN、guest_ok=yes、read_only=no），`/var/etc/ksmbd/ksmbd.conf` 有 `[diskN]`；0.13.24 起 `diskmgr rescan` 只在配置真的变化时才 commit/reload，`logread -t diskmgr | tail` 不再每次刷「共享同步完成」；只有一个 globals 段
- SD 卡认不出先看 dmesg：`Card stuck being busy` / `error -110 whilst initialising SD card` / `error -22 no support for card's volts` = 卡/卡座硬件层，`/sys/block` 里没 mmcblk0，脚本无解。别在设备上 unbind SD 控制器（`meson-mx-sdio` 的 bind 会卡 D 状态，只能断电重启）

### 版本足迹

- 0.13.2 → 0.13.4：SSID 后缀（OpenWrt-<MAC6>-5G）、5G 探测稳定；root 密码仍被 99-default-settings 覆盖
- 0.13.5 → 0.13.6：密码脚本改 `zz-buildstation-rootpw`；Argon Dark；ZeroTier 加 LuCI 页；搬入 tether-up / hotplug
- 0.13.7：zerotier enabled=1；tether-ensure 看门狗上线（实测 tether 拿到 DHCP、dockerd / zerotier-one / tether-ensure 都在跑）
- 0.13.8：底座移除 filebrowser
- 0.13.9：diskmgr 接管 SD 卡（type=SD，缺分区节点时 partx -u，编号 disk2）；关 fstab anon_mount 与 ksmbd autoshare（不再挂出/共享 eMMC boot 分区 mmcblk1p1）；修 diskmap 重复行（**此版起不来：首启 uci-defaults 里调 diskmgr rescan，已弃用**）
- 0.13.10：storage 首启改 `zz-storage`（排到底座 `99-default-settings` 之后，anon_mount=0 才真生效）；`94-ksmbd` 去掉 diskmgr rescan（0.13.9 起不来的修复）
- 0.13.11：diskmgr 用 `is_mounted()` 读 `/proc/mounts` 判断挂载点（本机 busybox **没有 mountpoint 命令**，0.13.9/0.13.10 共享同步全被跳过：SD 挂到 /mnt/disk2 但 ksmbd 没共享）；`94-ksmbd` 不再 `uci set ksmbd.globals=globals`（多余 globals 段会让 LuCI 网络共享页「常规设置/编辑模板」两套），只改 `@globals[0]`；`autoshare` 保持勾选=1（用户要求，anon_mount 已关，安全）
- 0.13.12：来源署名/声明——系统页底部底座外链（固件下载与定制/赞助/源码与反馈/TG交流）隐藏，换成一行来源声明（文件层覆盖 `www/luci-static/resources/view/status/include/10_system.js`，底座升级时要重对照）；新增 `/etc/NOTICE` 完整声明；`server.py` 构建时把 `buildstation <TAG> (<commit>)` 写进文件层 `/etc/buildstation-release`，首启 `zz-buildstation-notice` 把它拼进 `/usr/lib/os-release` 的 `OPENWRT_RELEASE`/`PRETTY_NAME` 与 `/etc/openwrt_release` 的 `DISTRIB_DESCRIPTION`（保留 `by Kiddin'` 署名），系统页「固件版本」从此带构建站版本
- 取舍没变：legacy 底座（/opt/feed 125M）保留，`STACK=legacy` 还能出包；内部 7G 数据分区仍未做
- 0.13.13（当前）：无线配置跟网卡走（`/usr/sbin/wifi-reconcile`，替代 `92-wifi` + `wifi-auto.done` 的一次性定稿）——开机（`/etc/init.d/wifi-auto` S99）+ 3 个 hotplug 钩子（`ieee80211`/`usb`/`net` 各 `99-wifi-reconcile`，延时 2 秒后后台跑，`flock` 串行）自动对账：实机有 phy 没配置就生成（path/频段按实机，SSID=`基名-MAC后6位-频段`，5G→36/VHT80 否则 2.4G→6/HT20）；配置里的 radio 实机已无（拔卡）就把它和绑定的 wifi-iface 删掉（LuCI 不再挂“设备不可用”）；卡在则只校对 SSID 后缀跟当前 MAC（只改名，密码/加密/信道不动；用户自定义的非自动格式名字不碰）。网页改过的密码/加密/基名每次对账同步进档案 `/etc/wifi-profile.conf`（已加进 `/etc/sysupgrade.conf` → 进配置备份），换卡/重建都用它，没档案才回落 `/etc/wifi-defaults.conf`。`91-wifi-boot` 顺手置 `system.@status[0].wifi=1` 防底座 `/sbin/mywifi` 抢名字；底座 `wifi config` 生成的默认 `Kwrt/Kwrt_5G/OpenWrt` 配置会被当“未配置”接管重建。出包 job beca96d09b，img.gz 128713992B sha256 `525b38ab…c3423c`；活设备实测：插卡自动生成、改错后缀自动改回、改密码→删配置→重建仍用新密码

- 0.13.13 之后合入、尚未出包的修复（下一次出包一并带上）：① `wifi-reconcile` 在 `uci commit wireless` 后清 `/tmp/luci-indexcache.*.json`（commit 13963a6）；② 文件层加 `/usr/share/luci/menu.d/zz-buildstation-wireless.json` 覆盖 `admin/network/wireless` 的 depends（只留 acl，去掉 `uci wireless @wifi-device` 要求），「网络→无线」菜单不插网卡也常驻（commit 38ddd17）
- 0.13.14（job 0e71ce0a44，sha256 a6a63602…7e26ef，img.gz 128714085B）：内容 = 0.13.13 + 13963a6（wifi-reconcile 变更后清 /tmp/luci-indexcache.*.json）+ 38ddd17（zz-buildstation-wireless.json，「网络→无线」菜单无卡也常驻）；产物 files 已核对：zz json md5 a20b5970…、wifi-reconcile md5 2777429d… 且含 luci-indexcache 清理行、buildstation-release = `buildstation 0.13.14 (dc8414a)`。
- 0.13.14 之后合入、尚未出包：③ commit 0ca223c `tailscale-subnet-auto` —— `/usr/sbin/tailscale-subnet-auto`（常驻 procd 服务 `/etc/init.d/tailscale-subnet-auto` S95，每 15s 检查；首启 `96-tailscale-subnet-auto` 只做 enable）：Tailscale BackendState=Running 时按 fw4 lan 区接口的 IPv4 直连网段（`ip -4 route show dev <dev>`）算 CIDR，与 `tailscale debug prefs` 的 AdvertiseRoutes/RouteAll/CorpDNS 比对，不一致就 `tailscale set --advertise-routes=<csv> --accept-routes=true --accept-dns=false`；并在 config 里缺 `tailscale` zone 时自愈 fw4（zone tailscale：device tailscale0、input/output ACCEPT、forward REJECT、masq=1、mtu_fix=1；forwarding lan→tailscale 与 tailscale→lan；commit + firewall reload）。设备 192.168.23.1（0.13.13 新刷）已是热补丁实测：自动建 zone+两条 forward（fw4 check 0）、`tailscale set` 在 NeedsLogin 下也能写入 prefs（AdvertiseRoutes 192.168.23.0/24、RouteAll true、CorpDNS false）、二次运行幂等不刷日志；真实连通测试待用户有 tailnet 条件再做
- 0.13.15（job 5d3ccff25d，sha256 31b554e1…4c3405，img.gz 128717352B）：= 0.13.14 + 0ca223c（tailscale-subnet-auto 三件套 + 首启 96 enable）。产物 files 已核对：`usr/sbin/tailscale-subnet-auto` md5 ae92fa7c…、`etc/init.d/tailscale-subnet-auto` md5 221fab54…、`etc/uci-defaults/96-tailscale-subnet-auto` md5 d0ab4193…（均 755）、zz-buildstation-wireless.json a20b5970…、wifi-reconcile 2777429d…、buildstation-release = `buildstation 0.13.15 (966018e)`。出包前 31.33 磁盘 3.2G 被 503 disk_low 拒收，按回收顺序清 out/ 旧 job（保留 0e71ce0a44）+ 删 0.13.13 及更早 builder tag 后 15G 可用，重提成功。

- 0.13.16（job f2701b9dd7，sha256 b2d65813…00515098，img.gz 128717561B）：= 0.13.15 + 状态页新增独立「构建版本」行（`10_system.js` 读 `/etc/buildstation.json`，显示 `镜像版本 (commit) · job <id> · 出包时间`；新增 `/usr/share/rpcd/acl.d/zz-buildstation.json` 放行读 `/etc/buildstation.json`、`/etc/buildstation-release`）。`server.py::build_overlay_kwrt` 每次出包写 `/etc/buildstation.json`（version/commit/image_time/job/job_time）；原 `/etc/buildstation-release` 与 os-release 拼接保持不变。产物 files 已核对：`etc/buildstation.json` = `{"version":"0.13.16","commit":"cb8154b","image_time":"12-20 07:25","job":"f2701b9dd7","job_time":"12-20 07:29"}`；10_system.js md5 29523ded…、zz-buildstation.json 7efab943…；本地烧录包 `C:\owtmp\burn\0.13.16\kwrt-0.13.16-burn.img`（363857788B）。

### 0.13.17–0.13.22 经验补记（2026-12-21）

- 0.13.17：构建日志封顶——单任务 `/data/jobs/<id>.log` 超过 10MB 后原地截断只留尾部，任务日志最多保留最近 20 个；容器 stdout/stderr 用 `--log-opt max-size=1m --log-file=1` 封顶；管理员恢复码只写容器内存 `/dev/shm`，5 分钟窗口，不落盘、不进日志。
- 0.13.18：
  - **底座无线扩展**：`base_packages` 从 65 个增到 84 个，新增 `usb-modeswitch` + `libusb-1.0-0`（USB 无线网卡不再卡在 CD-ROM 模式）、`wireless-regdb`，以及 MT7921/MT7925、RT2800、RTL8812AU/8814AU/8821AU/8822CU/8723DU、RTL8851BU/8852BU/8852CU、RTL8192DU、ATH9K-HTC、CARL9170、Broadcom BCMFMAC 等驱动（依赖的 firmware 由 opkg 自动带入）。
  - **页面功能套餐**：在 docker 组之后新增下载工具、媒体服务、网盘与同步、内网穿透、远程接入、DNS 与分流、网络工具共 7 组；`recipes.json` 新增 `presets`（轻量路由 / NAS + 下载 / Docker + 下载 / 网络诊断 + DNS），一键勾好常用组合。全部卡片包的依赖闭包已按本地索引核对 0 缺失。
  - **专家模式**：页面末尾折叠区可按英文包名/描述搜索全量 KWRT 索引（约 1.1 万包），选中后调用 `/api/packages/deps` 预览自动补装的依赖与占用空间；提交时放进 `extra_packages`，`prepare_build` 会二次校验包源与 `exclude_packages`，最多 120 个。
  - **版本改动记录**：新增 `app/changelog.json`（Dockerfile 已 COPY），页头版本号 `vX.Y.Z` 支持悬停看本版摘要、点击弹窗看本版与历史完整改动；没有登记的版本自动回落显示构建 commit/时间。
  - **wifi-reconcile 0.13.18**：按 `iw phy info` 的能力选频段（5G 优先）、非 DFS 信道（5G 36/40/44/48/149/153/157/161，2.4G 6/1/11…）与频宽（5G 有 VHT 用 VHT80，否则 HT40/HT20；2.4G HT20；信道 165 强制 HT40）；跳过不支持 AP 的网卡；USB 网卡日志带 `usb=vid:pid`；冷启动等待 phy、iw 能力重试；`wifi reload` 最多 2 轮并等待 AP 空口；保留用户自定义 SSID/密码/有效信道。已在 RTL8821CU 活设备热替换并连跑两次 `boot` 验证：rc=0、wireless 配置 md5 不变、AP 未中断。
- 0.13.19：页面压缩——功能选择收成一张卡片，顶部切换「傻瓜模式 / 专家模式」；傻瓜模式内为「一键方案 + 已选功能摘要 + 10 个分类标签 + 响应式小卡片网格（桌面 3 列 / 平板 2 列 / 手机 1 列）」，组内单选/多选与包清单联动保持不变；专家模式在同卡片内切换，保留全量搜索、已选 chips 与依赖预览，结果区限高滚动，两种模式的已选内容互不影响（共用原 `items` 与 `extra_packages`）。「后台与网络」「底座」默认折叠成一行，构建卡保持展开；Windows 刷机工具从页面大卡片移到页头角落小链接，点开弹窗看下载和 sha256。`recipes.json` 的 10 个组补了 `short` 短标签；`changelog.json` 头部新增 0.13.19；浏览器本地记忆保留原 `meson8b.form.v1`，新增 `meson8b.ui.v1` 记住当前模式和分类，恢复默认一并清掉。
- 0.13.20：文件层新增 `/sbin/ip` 包装脚本，优先 `exec /usr/libexec/ip-full "$@"`（回退 `ip-tiny` / BusyBox）。底座同时装了 BusyBox `ip` 与 `ip-full` 时，`/sbin/ip` 原本指向 BusyBox，但 LuCI 路由页走 `routesj.js` 需要 `/sbin/ip -4 -j ...` 的 JSON 输出，BusyBox 不认 `-j`，三张表因此显示「没有可用的条目」；文件层用普通脚本覆盖原软链，新出包镜像开箱修复。
- 0.13.21：主机名按网卡 MAC 自动唯一——首启脚本用「品牌/主机名前缀-网卡MAC后6位」写 `system.@system[0].hostname`（留空前缀=OpenWrt，例如 `OpenWrt-A1B2C3`；MAC 取 `eth0`，缺失时回退 `br-lan`，再缺就只用前缀）；`kwrt` 的 `92-buildstation-defaults`（`server.py::_hostname_lines`）与 legacy 的 `98-brand-defaults`（`brand.py`）同步更新。字段改名为「品牌 / 主机名前缀」，页面提示与任务摘要同步说明；首启脚本只跑一次，之后在 LuCI 改过的主机名不会被覆盖。**该版首启脚本额外调用了 `/etc/init.d/system reload`，导致刷机后红灯一直闪、设备起不来，已由 0.13.22 修复。**
- 0.13.22：**首启 uci-defaults 阶段禁止调用运行期 init 脚本**——0.13.21 在 `92-buildstation-defaults` / `98-brand-defaults` 里加了 `/etc/init.d/system reload`，而 uci-defaults 在 S10boot 阶段由 `/etc/init.d/boot` 逐个 source，此时 S10system 还没启动；调用 reload 会进入 procd 锁/配置校验/hwclock 的运行期路径，设备表现为红灯一直闪、无网络（和 0.13.9 在 uci-defaults 里调 `diskmgr rescan` 同型）。修复：删掉 reload 那一行，只保留 `uci set hostname` + `uci commit system`，随后正常开机的 S10system 会把主机名写到 `/proc/sys/kernel/hostname`；以后首启脚本只写 UCI/文件，确需立即生效就直接写 `/proc/sys` 或 `/sys`，不要调用 `/etc/init.d/* reload|restart|start` 或其它运行期服务操作。

### 0.13.23 经验补记（2026-12-22）

- 0.13.23：**SMB（ksmbd）共享支持 Tailscale 且默认匿名可读写**——① `94-ksmbd` 首启在 `network` 新增 netifd 接口 `tailscale`（`device='tailscale0'`、`proto='none'`、`auto='1'`，不配 IP/网关/DNS/路由、不接管 Tailscale 自身配置），`ksmbd.@globals[0].interface` 追加 `tailscale`（保留已有接口、空则 `lan tailscale`，只改 `@globals[0]`；同名 `network.tailscale` 配置不同不覆盖、记警告并跳过追加），并把已有 `disk*`/`/mnt/disk*` 共享迁移为匿名可读写（只写 UCI + commit，**不调用任何运行期 init / reload / diskmgr rescan**）。② `diskmgr` 默认 `GUEST_RO=${GUEST_RO:-0}`，同步出的共享写 `guest_ok=yes`、`read_only=no`、`browseable=yes`、`create_mask=0666`、`dir_mask=0777`；`mounted_ro` 检查 `/proc/mounts`，实际 `ro` 挂载只记一条日志警告不强行 remount。③ `tailscale-subnet-auto` 新增 `ksmbd_ensure` 与 `fw_ensure`/`sync_routes` 每 15 秒同轮执行：ksmbd 未安装/未启用跳过；等 `/sys/class/net/tailscale0`；确保 `network.tailscale` 与 `ksmbd interface` 含 `tailscale`，缺接口时 `network reload` 后台只做一次（marker）；等 `ubus call network.interface.tailscale status` 的 `up=true`；按 `/var/etc/ksmbd/ksmbd.conf` 是否含 `tailscale0` 与 `tailscale0` 的 `ifindex:IPv4`（`/tmp/tailscale-subnet-auto.ksmbd-ok` / `-tried`）决定是否 `/etc/init.d/ksmbd reload` 一次——重载失败同 ident 不再试（不每 15s 重启），成功/静默后清 tried，tailscale0 消失记 `absent` 以便重建后恢复一次。验收重点：`uci show network`、`uci show ksmbd`、`/var/etc/ksmbd/ksmbd.conf` 含 `interfaces = br-lan tailscale0` + `bind interfaces only = yes`、LAN 与 Tailscale IP 的 445 都能连通、两侧 `disk1`/`disk2` 可建改重命名删、重启 Tailscale ≤15s 自动重绑且日志无每 15s reload。相关排障与细节见 burn-img `references/storage-share.md`、`SKILL.md`、`references/ops.md`。

### 0.13.24 经验补记（2026-12-22）

- **USB 无线网卡重枚举导致 phy 编号变化（23.1 实机排查）**：`0bda:c811` / `rtw88_8821cu` 开机后两次 USB `status -104` 掉线并重新枚举，phy 从 `phy0` 变成 `phy2`；`/etc/config/wireless` 的 radio `path` 没变，所以旧 `wifi-reconcile` 只按 path 匹配得到 `CHANGED=0`，不重载；旧 hostapd 仍绑 `phy0`，持续报 `Failed to open phy phy0` / `Failed to set beacon parameters`，netifd 也还记着 `phy0-ap0`。运行期临时恢复顺序：`wifi reconf`（等价于 `ubus call network reload; ubus call network.wireless reconf`，`wifi reload` 只做前半段，不会重新配置 radio）然后再 `/etc/init.d/wpad restart` 清掉 hostapd 旧 phy 状态；`wifi status` 在坏状态下可能阻塞，别在脚本里无条件调。
- **0.13.24 `wifi-reconcile` 修复**：① 新增 `phy_of_path`、`radio_ap_up`、`all_ap_up`、`runtime_phy_drift`：按 `path` 找当前 phy，用 `iw dev <if> info` 校验当前 phy 上有 `type AP` 且配置的 SSID 确实出现（不再只 `grep 'type AP'` 认任意空口）；发现 netifd/hostapd 仍指向旧 phy（ifname 前缀不是当前 phy，或 `/var/run/hostapd-phy*.conf` 对应 phy 已不存在）才判定漂移。② 漂移时先 `/etc/init.d/wpad restart`、清掉不存在的旧 phy 的 `/var/run/hostapd-phy*` 文件，再 `wifi reconf`，最多 2 轮、每轮等 15 秒，用 `/tmp/wifi-reconcile.phy-tried` 记录 `radio:old:phy` 防循环，恢复成功后清掉 marker。③ 配置真的变更（`CHANGED=1`）时也改用 `wifi reconf`。④ `99-wifi-reconcile` USB 钩子在系统没有任何 `/sys/class/ieee80211/phy*` 且 `wireless` 里也没有 `wifi-device` 时直接退出，避免纯有线设备被 USB 上网卡插拔带着跑对账。
- **看门狗/热插拔脚本必须幂等**：`tether-up` 原来每 20 秒无条件 `ifup tether` 并打 `上游: ...`，23.1 日志里每 20 秒出现 `Interface 'tether' is setting up now`，ubus 的 uptime 只有几秒，同时 hostapd 约每 20 秒 `Reload all interfaces`（无线界面跟着抖）。0.13.24 起 `tether-up` 用 `ubus call network.interface.tether status` + `jsonfilter` 区分 `up / pending / down`：已 `up` 静默；`pending`（正在 DHCP）不再 `ifup`，只首次记一条；只有 `down` 才补拉且首次记录，状态写 `/var/run/tether-up.state`，日志只在状态变化时出现。`diskmgr` 的 `sync_shares` 同理：先判断 `is_desired_share` 保留已匹配的 `ksmbd.diskN`（原逻辑每轮先删 `disk*` 再重建，所以永远算变更），`set_share_opt` 逐项比较，只有 `SHARE_CHANGED=1` 才 `uci commit ksmbd` + `/etc/init.d/ksmbd reload` + 日志；block hotplug 触发的 `rescan` 不再每次重载 SMB。
- **首启默认配置（只补缺失、不覆盖用户）**：新增 `92-led-defaults`（`system` 缺 `blue:status` 时加 `config led`：`trigger=none`、`default=0`）和 `93-tailscale-defaults`（`tailscale.settings` 缺键时写 `service_enabled=1`、`fw_mode=nftables`、`accept_routes=1`、`exit_node_allow_lan_access=1`、`nosnat=1`，其余 `advertise_exit_node/runwebclient/shields_up/ssh/disable_fw_config/enable_relay=0`、`dns_mode=disabled`；`service_enabled=1` 时只对 `/etc/init.d/tailscale`、`tailscale-settings` 做 `enable` 建软链）。两脚本都遵守 uci-defaults 铁律：只写 UCI + commit，不调 start/reload/restart。已有设备在 LuCI 改过的设置不会被升级首启覆盖。
- **legacy 遗留**：`app/netstack.py` 里旧的 `AUTOAP_ENSURE` 健康检查写死 `/sys/class/net/wlan*`，在当前 `phyN-apM` 命名下永远判定"AP 未就绪"并触发破坏性重建；已改为 `iw dev` 枚举无线接口再按 `type AP` / `ssid` 校验（仅 legacy 分支使用，kwrt 不走这里）。
- **经验**：以后给网络/存储加"看门狗"或 hotplug 重试逻辑，必须先写幂等判定和状态文件：配置/运行态已匹配就完全静默；重载动作只有确认目标状态缺失才做一次，并用 marker 防失败循环；不要用"每轮重建配置"代替"比较后修正"。

### 0.13.25 经验补记（2026-12-22）

- **LED 首启默认失效的真实原因**：`92-led-defaults` 原先把 `uci -q set "system.$sec.sysfs='blue:status'"` 写在双引号里，POSIX shell 不会剥掉内层单引号，UCI 实际存成带字面单引号的 `'blue:status'`，`trigger` / `default` 同样；`/etc/init.d/led` 找不到 `/sys/class/leds/'blue:status'/brightness`，首启等于没生效。后来在 LuCI 手动改过，LuCI 写入干净值才恢复。
- **0.13.25 修复**：`92-led-defaults` 改为写干净值（`sysfs=blue:status`、`trigger=none`、`interval=50`、`default=0`），并兼容 0.13.24 旧配置：识别 `blue:status` 与带字面单引号的旧值，剥掉值外层单引号、补齐缺失的 `interval=50`，用户自定义的 `trigger` / `interval` 保留；仅变化时 commit。已在 23.1 临时 UCI 目录验证无段、旧版带引号、缺 interval、自定义值四类场景，二次运行不变。
- **通用坑**：shell 里 `uci set "pkg.sec.opt='value'"` 会把单引号当作值的一部分；应写 `uci set "pkg.sec.opt=value"` 或 `uci set pkg.sec.opt='value'`（单引号放双引号外）。验证 UCI 默认值脚本时要直接看 `uci show` 的值不带 `'\''`，不能只看文件里有没有那一行。

### 0.13.26 经验补记（2026-12-22）

- **构建进度不靠新事件通道，直接从 ImageBuilder 文本日志推导**：`_job_progress(job)` 只读 `job["log"]`、不改任务状态、不新增落盘字段；`/api/job/<id>` 每次轮询现算返回 `progress`。5 个阶段按稳定日志标记切分：`Installing packages...`（进入安装）、`Finalizing root filesystem...`（进入收尾）、`Building images...`（进入出盘）、`$ ... build_burn.py`（进入打包）、`OK ...`（校验完成），权重按典型成功日志（总 139.6s、540 个包处理记录、dd rootfs 约 13s）定为 8/54/12/16/10。
- **阶段内进度估算必须可退化**：安装阶段按 `Installing ... to root` 与 `Package ... installed in root is up to date` 两行累计，除以 540 并封顶 0.97（早期 480 包或包数变化也不会停在 100% 前不动）；无包时给 0.05 起步。出盘阶段按 `Created filesystem with`、`+ dd ... root.ext4`、`Calculating checksums` 三个标记给 0.5/0.75/0.95；打包阶段按 `[n/5]` 给 0.12/0.32/0.52/0.72/0.90，见到 `OK ` 给 0.98。运行中总进度封顶 99%，只有 `status=done` 才给 100%；失败冻结在当前估算并标红当前阶段，`job["stage"]=="打包烧录包"` 作为日志缺失时进入第 5 阶段的兜底。
- **前端实现要点（0.13.26 初版，0.13.27 已改为持久 DOM 局部更新）**：`PAGE` 内嵌 `.bp-*` 浅色流程卡片 CSS；5 张步骤卡（颜色 青 `#22d3ee` / 蓝 `#4f8cff` / 紫 `#a78bfa` / 橙 `#f5a524` / 绿 `#34d399`）+ 5 段按权重 `flex-grow` 的总进度条，已完成段由 `stage.fill` 决定点亮比例；日志区保持深色 `#0f172a` 高 230px。0.13.26 每次轮询用 `bpPanel(j,state,withLog)` 重新拼整块 HTML（0.13.27 已废弃该渲染路径，见下节）；所有动态文本（包括日志 tail）必须走 `esc()`，不把日志直接塞进 `innerHTML`。页面样式规范见 burn-img `references/web-style.md`。

### 0.13.27 经验补记（2026-12-22）

- **卡顿根因**：0.13.26 的 `poll()` 每 2.5 秒才更新一次构建用时，前端没有本地读秒，所以 “已用 X.Xs” 每 2.5 秒跳一大格；每次轮询还执行 `jbody.innerHTML = bpPanel(...)`，把 5 张步骤卡、总进度条、3 个信息盒和 `<pre>` 日志整块重建，导致呼吸点/流光动画反复重置、宽度过渡失效、日志滚动位置丢失，浏览器每次轮询整块 layout+paint；同时 `_job_progress()` 每次请求从 10MB 日志头部全量扫描，日志区每次强制滚到底，收尾 `[5/5] 校验` 仍按 2.5 秒轮询。这些叠在一起就是“一卡一卡、读秒不顺、99% 停住”的观感。
- **前端 0.13.27 修复**：① 静态骨架只创建一次（`bpEnsureView`），5 张步骤卡和总进度条节点缓存到 `bpView.steps/bars`，后续轮询只改 `textContent` / `className` / `style.width`，绝不重建节点；② 100ms `setInterval` 本地秒表更新“已用”与信息盒“构建用时”，轮询返回的 `j.elapsed` 只校准基准，若服务端值比本地估算低 0.05s 以内不回退，数字用 `font-variant-numeric: tabular-nums` 防宽度抖动；done 显示 `j.seconds` 的“用时”，failed 冻结在最后本地时间；③ 日志仅在 `j.tail` 变化时替换 `textContent`，替换前判断 `scrollTop + clientHeight >= scrollHeight - 24`：在底部才自动滚动，否则保留 `scrollTop`/`scrollLeft` 并提示“已暂停自动滚动”，用户回到底部自动恢复“自动滚动”；④ 收尾阶段（`stage_index >= 4`）轮询 1000ms，其余 2500ms；`visibilitychange` 时隐藏暂停定时器、恢复可见立即 `poll()`；`pollInFlight` 防重入，网络失败 2.5s 后重试；完成/失败后 `stopPolling()` 且弹窗只弹一次。
- **后端 0.13.27 修复**：`/api/job/<id>` 的 `progress` 改为 `_PROGRESS_CACHE` 增量解析，只在锁内读取新增字节；每任务缓存 offset/partial/阶段计数；用 inode、`st_size < offset`、mtime 和文件开头 64 字节指纹识别日志被截断或重写（任务日志 10MB 封顶是**同 inode 原地截断**，只看 inode 和 size 不够）；半截行留在 `partial`，补齐换行后再解析。接口字段与 0.13.26 完全兼容。
- **通用经验**：轮询式进度 UI 不要每轮重建 DOM——持久骨架 + 局部字段更新，本地高频时钟负责读秒、网络只负责低频校准；日志类滚动区默认吸底，但用户上翻时不得抢滚动；日志增量解析必须同时考虑 inode、文件大小回退、同 inode 原地截断/重写与跨轮询半行；收尾阶段和后台标签页要单独管理轮询节奏（加快 / 暂停 / 恢复立即刷新）。
- **验证**：Python 增量样本/截断/重写/半行测试通过；`node --check` 通过；无头 Chrome CDP 实测轮询前后面板/步骤卡/pre 节点为同一对象，360ms 内本地读秒 30.2s→30.5s，上滚后 scrollTop 保持且提示暂停，done/failed 复用同面板并正确显示 100% / 冻结读秒 / 文件区，收尾阶段轮询间隔 1000ms。0.13.27 镜像与线上部署验收见 burn-img `references/ops.md`。

### 0.13.28 经验补记（2026-12-23）

- **移除 offline 源的原因**：内网包缓存站（`repo.local.com:8080/kwrt`）已覆盖全部 7 条 `kwrt_*` 源，`/data/kwrt/dl` 只是 opkg 下载缓存却曾被 entrypoint 追加成 `src offline file:/data/kwrt/dl`。盘点 dl 里 119 个 ipk（97 个包名，123MB）全部能在缓存站索引中找到，没有独占包，且含大量旧版本（如 `ksmbd-server r1` 与 `r2`、两版 `luci`/`tailscale`）；当包源还会和页面缺包预检口径不一致（预检只统计 `http` 源）。
- **0.13.28 改动**：entrypoint 删除 4.5 追加 offline 与 4.6 给 dl 重建索引两段；改为由 `KWRT_REPO_BASE`（默认 `http://repo.local.com:8080/kwrt`，去尾部 `/`，校验 `http(s)://` 且无空白）与 `KWRT_KERNEL`（默认 `6.12.121`，校验安全字符）生成 7 条 `kwrt_*` + `src imagebuilder file:packages` 写入 `/data/kwrt/repositories.conf`；生成前后用 `cmp` 比较，源配置变化时清理 `/data/onlineidx/kwrt_*.txt` 与 `small_flash.txt` 预检缓存；`DATA_DIR` 在 entrypoint 中也开始生效。`/data/kwrt/dl` 目录与 Makefile 的 `opkg --cache dl` 保留，仅清理旧 `dl/Packages`、`dl/Packages.gz`、`dl/offline`。`docker-compose.yml` 与 `run.sh` 补齐 `STACK`、`KWRT_REPO_BASE`、`KWRT_KERNEL` 并更新默认镜像 tag。
- **取舍**：去掉 offline 后构建强依赖缓存站索引与缓存可用，不再有“断网靠本地 dl 拼包”的兜底；缓存站需要持久化与可用性保障。`repositories.conf` 每次启动按环境变量重写，宿主手改会被覆盖，改源统一改 compose / run.sh。
- **验证**：`sh -n entrypoint.sh`、`bash -n run.sh`、`json.load(changelog.json)` 通过；隔离目录测试确认默认生成 8 条 `src`（7 条 kwrt + imagebuilder）、无 `offline`、源变化清掉 `kwrt_*.txt` 但保留无关文件、源不变不清缓存、非法 `KWRT_REPO_BASE`/`KWRT_KERNEL` 启动报错退出；compose config 解析出 `STACK=kwrt` / `KWRT_REPO_BASE` / `KWRT_KERNEL`。镜像与线上部署验收见 burn-img `references/ops.md`。
