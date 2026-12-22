# alpine-repo-cache（通用仓库按需缓存站）

面向内网的多包管理器镜像缓存站：nginx 对外提供 8080 仓库入口，`/_admin/` 内嵌管理页面与管理 API。所有仓库统一按「通道（channel）」匹配「前缀 + 多个上游 + 元数据/包两档 TTL」按需回源，拉过一次即缓存；`/` 返回当前启用通道的轻量索引页。默认启用 27 个通道模板（另有 1 个实验性 Docker 通道未启用），覆盖 Alpine / KWRT(OpenWrt) / Termux / Debian/Ubuntu / CentOS/EPEL/Rocky/Alma/Fedora / Arch / PyPI / npm / Maven / Google Maven / Gradle / Android SDK / F-Droid / Go / Rust crates / Conda / RubyGems / NuGet 等。

镜像 `repo.local.com/alpine-repo-cache:0.3`，源码目录 `/root/git/maintenceSh/Docker/alpine-repo-cache/`。

## 做什么

- 单端口 8080：按需缓存通道、`/_admin/` 管理页面与 API、`/healthz`、`/` 通道索引页全部走同一个入口。
- 纯通道缓存：没有本地静态仓库特殊层；所有路径先匹配已启用通道前缀，匹配不到返回 404。每个通道独立前缀、独立上游列表、独立缓存 zone（`/data/cache/ch_<id>`）、独立配额（`quota_mb`，0 表示用全局上限）。
- 多上游与失效切换：同一通道可配置最多 16 个上游；按顺序尝试，连接失败/超时/5xx/404 自动切到下一个上游（`error_page` 链），任一上游失败不影响其它上游。
- 健康探测：每 120 秒（`HEALTH_INTERVAL`）对启用通道的 `probe_path` 做一次 `Range: 0-127` 探测，结果保存在内存；重排序时把健康上游放前、不健康上游排最后作后备；状态变化触发配置重载，`nginx -t` 失败自动保留旧配置。
- 两档 TTL：元数据（索引/清单，命中 `meta_pattern` 正则）与包文件分别设置 TTL；`0` 表示永久（nginx `36500d`）。全局闲置淘汰 `inactive_days=0` 同样表示不因闲置淘汰。
- 响应改写（`rewrite`）：对命中元数据的响应做 `sub_filter` 改写，把上游返回的绝对下载地址改成本站地址。预置：
  - `pypi`：`https://files.pythonhosted.org` → `$scheme://$http_host/pypi-packages`
  - `npm`：`https://registry.npmjs.org` → `$scheme://$http_host/npm`
  - `cargo-index`：`https://static.crates.io/crates` → `$scheme://$http_host/crates-dl`
  - `nuget`：`https://api.nuget.org`、`https://nuget.azure.cn` → `$scheme://$http_host/nuget`
- 自定义：管理页和 API 可增删改通道、改上游、改正则/改写/TTL/配额/探测路径，可导入导出 `settings.json`；已有旧版 settings 首次启动会自动补入内置 `kwrt` 通道（一次性迁移，不覆盖现有通道）。
- 统计：管理页展示命中率、已缓存对象数与占用、回源节省、24 小时命中/未命中趋势、各通道缓存分布与请求统计、全局热门对象 TOP；数据来自 nginx access log（记录原始请求 URI），持久化到 `/data/config/stats.json`，服务重启后保留并在启动时继续扫描新日志。

## 不做什么

- 不做正向代理（只匹配已配置的通道前缀）。
- 不提供本地静态目录托管或静态文件上传，本地文件型仓库也要通过上游通道缓存。
- 不做多用户/分权：固定单管理员 `admin`；管理 API 用 `read`/`manage` 两档 token。
- 不做 TLS 终止。
- Docker Registry 通道为实验性模板，默认不启用；对 401/token 挑战型仓库支持有限。

## 认证与管理 API

前缀 `/_admin/api/v1/`，统一信封 `{"ok":true,"data":…}` / `{"ok":false,"error":{"code","message"}}`。

- 人：首次启动无 `auth.json` 时只出首次设置页；密码 PBKDF2-HMAC-SHA256 200000 轮加盐存 `/data/config/auth.json`(600)；登录换 12 小时滑动会话 cookie `rc_session`（HttpOnly/SameSite=Lax）。
- token：`Authorization: Bearer arc_…`，只存哈希；范围 `read`（读配置/状态/统计/健康/模板）与 `manage`（改配置、清缓存、管理 token、读审计）；ttl 30/90/180 天，可延期但自创建起硬上限 2 年。
- 恢复码：每次启动新生成，只打印在 `docker logs` 的 `RECOVERY CODE:` 行，5 分钟内有效、一次性，用于重设管理员密码；忘密码入口 `/_admin/recover`（登录页右上角也有链）。
- 会话写操作（POST/PUT/DELETE）要求同源 `Origin`/`Referer`，或带 `X-Requested-With: repo-cache-admin`。
- 审计：`/data/config/audit.log`，记录时间、actor、caller_ip、动作、结果码。

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/healthz` | 无 | nginx 在跑 + 缓存目录可写 → 200，否则 503 |
| POST | `setup` | 无 | `{"password"}` 首次设置（已设置 → 409） |
| POST | `sessions` | 无 | `{"password"}` 登录，发 cookie；失败 401/429 |
| DELETE | `sessions` | 会话 | 退出登录 |
| POST | `recover` | 无 | `{"code","new_password"}` 恢复码重设密码 |
| POST | `password` | 会话 | `{"old_password","new_password"}` 改密（作废其他会话） |
| GET | `settings` | read | 返回 `{"settings":{schema,cache,channels}, "rev"}` |
| PUT | `settings` | manage | 传 settings 对象（或 `{"settings":{…}}`）；校验→渲染→`nginx -t`→reload，失败 400 且旧配置保留 |
| GET | `catalog` | read | 返回 28 个通道模板（`templates`），含默认上游、正则、TTL、rewrite、客户端配置片段 |
| GET | `status` | read | build、uptime、nginx 状态、缓存文件数/占用/上限、通道数、caller_ip |
| GET | `stats` | read | 统计汇总（见上文） |
| GET | `upstreams/health` | read | 各通道上游最近探测结果（ok、latency_ms、detail、fails、last_check 等），带 `interval_sec` |
| POST | `upstreams/probe` | read | 立即探测，body 可带 `{"channel":"alpine"}`；返回 `{changed,results}`，状态变化时异步 reload |
| POST | `cache/purge` | manage | 清缓存；body 带 `{"channel":"nuget"}` 只清该通道 `/data/cache/ch_<id>`，不带则清全部 `ch_*` |
| GET | `tokens` | manage | token 列表（active/expired/revoked） |
| POST | `tokens` | manage | `{"name","scopes":["read"|"manage"],"ttl_days":30|90|180}`，明文只回一次 |
| POST | `tokens/{id}/revoke` | manage | 作废 |
| POST | `tokens/{id}/extend` | manage | `{"days":30|90|180}`，受 2 年硬上限约束 |
| DELETE | `tokens/{id}` | manage | 仅已作废的 token 可删 |
| GET | `audit?limit=N` | manage | 最近 N 条审计（默认 50） |

## settings 结构（schema 3）

```json
{
  "schema": 3,
  "cache": {"max_size_mb": 30720, "inactive_days": 0},
  "channels": [
    {
      "id": "alpine",
      "label": "Alpine Linux",
      "enabled": true,
      "prefix": "/alpine/",
      "upstreams": [
        "https://mirrors.aliyun.com/alpine",
        "https://mirrors.tuna.tsinghua.edu.cn/alpine"
      ],
      "meta_pattern": "APKINDEX\\.tar\\.gz(\\.sig)?$|/Packages(\\.gz)?$",
      "meta_ttl_minutes": 30,
      "artifact_ttl_minutes": 0,
      "rewrite": "none",
      "quota_mb": 0,
      "probe_path": "/v3.23/main/armv7/APKINDEX.tar.gz"
    }
  ]
}
```

- `cache.max_size_mb`：全局缓存上限（MB）；`cache.inactive_days`：闲置淘汰天数，0 = 永久不因闲置淘汰。
- 通道字段：`id` 唯一且只能用字母数字下划线，`prefix` 形如 `/name/` 且不能与其它通道前缀重叠，`upstreams` 1..16 条（可带路径，如 `https://mirrors.aliyun.com/alpine`），`meta_pattern` 为对通道内路径匹配的单行正则（不能含双引号），`meta_ttl_minutes`/`artifact_ttl_minutes` 为分钟、0 = 永久，`rewrite` 取 `none/pypi/npm/cargo-index/nuget` 之一（非 none 要求固定前缀），`quota_mb` 0..204800（0 用全局），`probe_path` 空或 `/` 开头。
- 旧版 v1（`upstream`/`whitelist`/`index_ttl_minutes`/`apk_ttl_days`）启动或 PUT 时自动迁移为 alpine 单通道。
- 缓存键为原始请求 URI（`$rc_orig_uri`），按通道分 zone；每个请求带 `X-Cache-Status: HIT/MISS/STALE/...` 响应头。
- 路径规则：请求 URI 匹配任一启用通道前缀后，进入对应通道；同一通道内先匹配元数据正则（短 TTL/改写），其余走包文件缓存（长 TTL/永久）；未匹配任何通道返回 404。`/` 返回启用通道索引页。
- 上游故障切换：每个上游一个命名 location，`proxy_intercept_errors on` 将 404/500/502/503/504 转到下一个上游命名 location；后续 location 按前一上游的基础路径重写回原路径，并继续使用原始 URI 作缓存键，成功结果写回同一缓存槽。

## 默认通道模板（28）

Alpine（6 上游：aliyun/tuna/ustc/bfsu/tencent/dl-cdn，meta 30m，覆盖 v3.23 等新版，不含归档 v3.9）、KWRT（`/kwrt/`，上游 `https://dl.openwrt.ai/releases/25.12`，Packages 元数据 30m、ipk 永久，供 opkg 使用）、Termux、Debian、Debian Security、Ubuntu、CentOS、EPEL、Rocky、AlmaLinux、Fedora、Arch Linux、PyPI 索引（`/pypi/`，rewrite `pypi`，meta 10m）、PyPI 包（`/pypi-packages/`，永久）、npm（`/npm/`，rewrite `npm`，meta 5m）、Maven Central、Google Maven、Gradle Plugins、Android SDK、F-Droid、Go Module Proxy（`/go/`，meta 10m）、Rust crates 索引（`/crates/`，rewrite `cargo-index`，meta 10m）、Rust crates 包（`/crates-dl/`，永久）、Conda（tuna/aliyun/ustc）、Conda Forge、RubyGems、NuGet（`/nuget/`，上游优先 `nuget.azure.cn` + `api.nuget.org`，rewrite `nuget`，meta 5m）、Docker（`/docker/` 实验性，默认关闭）。默认包文件 TTL 多为 `0`（永久），元数据 TTL 按通道 5~60 分钟；不可达或超时的上游会被健康探测标 DOWN 并自动排到后备位。

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `/home/data/repo-cache/cache`（`DATA_DIR/cache`） | `/data/cache` | 读写 | 各通道缓存 `ch_<id>/`、`index.html` 根索引页、统计用 `stats/access.log` |
| `/home/data/repo-cache/config`（`DATA_DIR/config`） | `/data/config` | 读写 | `settings.json`、`auth.json`、`sessions.json`、`tokens.json`、`audit.log`、`stats.json` |
| — | `/etc/nginx/conf.d/repo.conf` | 容器内生成 | 由 manager 按 settings 渲染，重启/改配置/健康状态变化时重建并 reload |

## 启动

```bash
docker compose up -d
docker compose logs -f                 # 看 RECOVERY CODE 与启动日志
docker compose down
curl -s http://127.0.0.1:8080/healthz
```

首次访问 `http://<host>:8080/_admin/` 设置管理员密码。忘记密码：打开 `/_admin/recover` → 重启容器 → 看 `docker logs` 新恢复码 → 5 分钟内提交。

客户端使用示例（复制管理页通道卡片里的片段，或按下表）：

| 包管理器 | 客户端地址 |
|---|---|
| apk (Alpine) | `http://<host>:8080/alpine/v3.23/main`、`.../community` |
| opkg (KWRT) | `http://<host>:8080/kwrt/packages/arm_cortex-a5_vfpv4/base` 等 feed |
| pip | `-i http://<host>:8080/pypi/simple`（依赖走 `/pypi-packages`，自动改写） |
| npm | `npm config set registry http://<host>:8080/npm/` |
| cargo | `[source.crates-io] replace-with = "local"`，`[source.local] registry = "sparse+http://<host>:8080/crates/"` |
| NuGet | 源 `http://<host>:8080/nuget/v3/index.json` |
| Debian/Ubuntu | sources 里 `deb http://<host>:8080/debian ...` |
| yum/dnf | baseurl 指到 `http://<host>:8080/centos/...` 等对应通道前缀 |

## 环境变量（`env.example` 可覆盖）

`docker-compose.yml` 使用 `${VAR:-默认值}` 写法，默认值就是生产值（8080、`/home/data/repo-cache`），需要覆盖时在同目录放 `.env`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 时区 |
| `BIND_ADDR` | `0.0.0.0` | 宿主机监听地址 |
| `PORT` | `8080` | 宿主机映射端口 |
| `DATA_DIR` | `/home/data/repo-cache` | 宿主机缓存与配置目录 |
| `HEALTH_INTERVAL` | `120` | 上游健康探测周期（秒），镜像内默认 |