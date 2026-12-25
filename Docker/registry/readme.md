# registry-admin（官方 Docker Registry + 管理 API / 网页 / 真正的垃圾回收 / 项目部署站）

在官方 `registry:3` 镜像里加一个 Go 管理进程（纯标准库、单二进制、前端单页内嵌）：管镜像与 tag、删 tag 后跑 GC 真释放磁盘、按项目存 docker-compose / env.example / readme.md 等多架构部署文件、生成一键部署命令、带一个像 GitHub 公开仓库一样的公开项目首页、多用户 + API 令牌 + 内置 API 文档。

镜像 `repo.local.com/registry-admin:0.3`，容器 `registry-admin`，目录 `/root/git/maintenceSh/Docker/registry/`。端口 `5000`（registry）/ `8080`（管理 API + 网页 + 文档）。

## 做什么 / 不做什么

做：
- 以官方 distribution v3（`registry:3`）为底座，管理进程当 PID 1，把 `/bin/registry serve <配置>` 当子进程拉起；GC 时切只读配置 → 跑 `/bin/registry garbage-collect` → 切回可写。
- 仓库/标签浏览（大小、层数、共享同一 digest 的其它 tag、创建时间）；删除 tag：同一 digest 只勾选部分 = 只 untag（其余 tag 照常可拉），全部勾选才删 manifest；随后可立即 GC 并按前后目录大小差报告 `freed_bytes`。
- **空仓库清理（仅 admin）**：仓库列表「清理空仓库」按钮先列出 0 tag 仓库及其数据目录大小、残留 `_uploads` 文件；只有 catalog 中存在、实时无 tag 且 `_manifests/` 下没有任何文件的仓库才允许整目录删除，含未打 tag manifest 的标为跳过并给出原因。删除时与 GC 共用互斥锁并临时切只读，完成后恢复可写；支持批量 dry-run 和单个删除接口。
- 多用户（固定 `admin` + 普通用户）、首启设置 admin 密码、PBKDF2 密码、恢复码（每次启动新码，只打 stdout，5 分钟、一次有效）、登录限速、会话、API 令牌（`rak_` 前缀、只存 sha256、full/read、30/90/180 天）、审计日志。
- Registry 访问控制：匿名可 pull（token auth，仅发 pull 权限，不含 catalog）；push 需 `docker login`（管理台账号密码，或 API 令牌当密码；read 令牌只能拉）；**普通用户只能推送自己用户名命名空间下的镜像（`<用户名>/...`）**，admin 可推任意仓库；Docker 客户端拿不到 delete 权限。
- 项目文件与归属：`common/`（readme.md 等）+ `<架构>/`（docker-compose.yml、env.example、Dockerfile…）；单文件 PUT、tar.gz 整包导入、编辑/删除；只存不构建。普通用户有自己的项目：命名空间 `用户名/项目名`（目录 `projects/<用户名>/<项目名>/`，镜像 `repo.local.com/<用户名>/<项目名>:<tag>`），可在「我的项目」（`/my`）新建、上传/编辑/删除；历史/管理员单段项目保留，owner 缺省为 admin。项目所有者或 admin 可管理该项目；admin 可管理/删除所有项目。
- 删除项目（所有者或 admin）：先 `delete-preview` 预览文档文件数/字节、同名 registry 仓库的 tag 数/标签/占用；确认后级联删除 `projects/<项目>/` 整个目录、同名仓库全部 tag/manifest 及未打 tag 的 revision、清理空仓库目录，并在有 manifest 被删时异步触发 GC；不删除 compose 引用的其他共享镜像。
- `common/readme.md` 格式规范：front matter（format/title/summary/archs/license 必填，tags/version/status/visibility/maintainer/source 可选）+ 5 个必填 `##` 章节；上传即校验，不过不保存（400 + 行号/原因）；通过且 visibility≠internal 自动上公开首页。
- 部署：网页/API 选架构（或 auto）+ 按 env.example 表单填值 + **容器重启策略单选（默认 `unless-stopped`，可选 `always` / `on-failure` / `no`）** → 生成**自包含部署命令**（`printf '%s' '<base64脚本>' | base64 -d | sh`，页面默认自动复制）并同时返回脚本正文（页面可下载 `.sh`）。**不保存部署档案、不落盘**：0.3 移除 `deploy-profiles` 存储/API 与 `/d/{id}`。脚本在目标机自动创建 `/srv/<项目>` 文件夹及部署文件（备份旧 .env）、`docker compose pull && up -d`，最后 `docker update --restart=<策略> $($DC ps -q)`。管理端**不** SSH 到目标机。
- 公开站：`/`（统一发现页：有文档项目 + 仅镜像仓库自动卡片；搜索 name/title/summary/tags/标签/latest_tag/架构、类型/架构/状态筛选、排序 最近更新/最多拉取/最多点赞/名称）、`/p/<名称>`（名称支持 `alice/notes` 命名空间；统一详情页：有文档项目=说明/文件/镜像/部署；裸仓库=镜像元数据/拉取命令，所有者或管理员多「管理 / 补充文档」「删除项目」）、`/my`（登录用户「我的项目」：新建/打开/删除自己的项目）、`/docs`（免登录可看的 API 文档）；登录入口在首页右上角，登录后同一站内出现 我的项目 / 仓库 / 用户（admin）/ 令牌 / 审计 / 全站设置。
- **发现页统计与镜像元数据**：登录用户可点赞 / 取消（一人一赞，匿名只看数）；拉取次数在 `/auth/token` 签发<b>纯 pull 授权</b>时按 `(repo, IP, 5 分钟)` 去重计数（push 令牌不计；近似“拉取会话数”，匿名与登录都算）；存 `ADMIN_DATA_DIR/discovery.json`（0600），仓库被删/GC 后下次 scan 自动清孤儿记录（纯文档项目与仍有 tag 的仓库的统计/点赞保留；只剩目录的空仓库不公开展示）。tag 额外解析 `platforms[]{os,architecture,variant,digest,size}`、`archs[]`、`image{created,architecture,os,variant,exposed_ports[],env[],entrypoint[],cmd[],working_dir,user}`（读镜像 config，带缓存），详情页展示 `docker pull --platform=…`、端口、入口命令、环境变量并支持一键复制。
- **全站页脚**（主站所有页面 + `/docs`）：`registry-admin v版本 · commit · registry 底层版本 · ● 状态` + `N 个仓库（M 个有文档）· T 个镜像 Tag · 占用 X · API 文档`（无文档/无仓库时按实际只写存在的类型）及站点信息；admin 登录后额外显示磁盘剩余与上次 GC（时间 + 释放字节）。状态点：正常 / 垃圾回收中（暂停推送）/ 异常（registry 不可达或磁盘不足）。底层 registry 版本启动时执行 `/bin/registry --version` 解析。
- **全站设置**（顶栏「全站设置」→ `/settings`，仅 admin）：站点名称（顶栏品牌 + 浏览器标题）、工信部备案号（页脚链接 beian.miit.gov.cn）、公安备案号（自动抽数字生成 beian.mps.gov.cn 查询链接）、版权/主办单位、合规提示、反馈方式（均留空不显示）；开放注册总开关 + 邮箱域名白名单；邮件服务 SMTP（host/port/security=none|starttls|ssl/username/password/from_addr/from_name + 发送测试邮件）。存 `ADMIN_DATA_DIR/site.json`（0600，原子写），保存立即生效；**SMTP 密码只写不读**（GET 只回 `password_set`）。
- **开放注册 + 邮箱找回 + 邮箱绑定**：纯标准库 `net/smtp` 发 6 位数字验证码（10 分钟、一次性、错 5 次作废、60s 冷却、5 封/小时/邮箱、20 封/小时/IP，内存存储重启失效）；自助注册固定建 `role:user` 并自动登录（可限邮箱域名白名单）；忘记密码无论邮箱是否存在都回同一句话（防枚举），成功则改密 + 清全部会话 + 作废该用户全部 API 令牌（admin 不参与邮箱找回，仍走恢复码）；登录用户可在「账号设置」里验证码绑定/修改邮箱；admin 可在用户页直接代设/清空邮箱。
- 健康检查 `/api/v1/healthz`：registry 可达、storage 磁盘剩余 ≥ MIN_FREE_MB、token 签名器就绪；`/api/v1/ping` 报版本/commit/运行时配置摘要。

不做：
- 不替registry本体做主：已有 registry 的替换/迁移是单独动作（见「已知取舍」）。
- 不做项目文件历史版本/回滚快照；不做 Dockerfile 解析与镜像构建（只存、只看、只随部署命令下发）。
- 不做「被部署引用的 tag 删除保护」；不做管理端 SSH 执行部署。
- 不做 HTTPS 终结（内网纯 HTTP；token 流程在 insecure registry 下工作）。

## 接口

全部 JSON 接口在 `/api/v1/`，信封 `{"ok":true,"data":…}` / `{"ok":false,"error":{"code","message","details"}}`，真实 HTTP 状态码。完整逐接口文档（参数表 + curl 示例 + 错误码速查 + Docker 拉取/推送说明）在服务内 `/docs`（免登录可看，随镜像内嵌同版本）。要点：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/ping` / `/api/v1/healthz` | 版本自述 / 健康检查（503 表示磁盘不足或 registry 不可达） |
| POST | `/api/v1/auth/setup` `/login` `/logout` `/change-password` `/recover` | 初始化 / 登录 / 退出 / 改密 / 恢复码重置 admin |
| GET | `/api/v1/me` `/auth/state` `/auth/recover-info` | 当前身份 / 是否已初始化 / 恢复码窗口 |
| GET | `/api/v1/overview` `/repos` `/tags?repo=` `/gc` | 概览 / 仓库 / tag 明细 / GC 状态 |
| POST | `/api/v1/delete` | 删除 tag：`{items:[{repo,tags}],dry_run,gc,delete_untagged}`，返回逐 tag 处置 + 预计可回收字节 |
| POST | `/api/v1/gc` | 异步启动 GC（只读窗口 + garbage-collect + 切回），409 表示已在跑 |
| GET | `/api/v1/repos/empty` | admin：列出所有 0 tag 仓库，标记 `deletable`、`manifest_files`、`upload_files`、`dir_bytes` 与跳过原因 |
| POST | `/api/v1/repos/cleanup-empty` | admin：批量清理空仓库，body `{names?,dry_run?}`；返回逐仓库结果、`deleted`、`skipped`、`freed_bytes`、`readonly_restored`；与 GC 互斥，运行中返回 409 |
| DELETE | `/api/v1/repos/{name}` | admin：单个删除空仓库；有 tag 或含未打 tag manifest 返回 409 `not_empty`，不存在 404 |
| GET | `/api/v1/public/projects` `/public/projects/{name}` `/public/projects/{name}/files/{scope}/{path}` | 公开统一实体列表（项目 + 裸仓库，含 owner/can_manage/pulls/stars/starred/latest_tag/kind/has_repo 等）/ 详情（含 images 元数据、engagement、kind）/ 文件原文；`{name}` 是单路径段，命名空间项目 `alice/notes` 在 URL 中编码为 `alice%2Fnotes` |
| POST | `/api/v1/public/projects/{name}/star` | 登录用户点赞 / 取消点赞，body `{"starred":true\|false}` |
| POST | `/api/v1/public/projects/{name}/deploy-command` `/projects/{name}/deploy-command` | 匿名（可关）/ 登录，生成自包含部署命令，`{arch,values,restart_policy?}`（默认 unless-stopped）；不落盘；返回 `command/script/filename/size` |
| GET | `/api/v1/my/projects` | 登录用户：自己的项目（含未发布、仅镜像项目） |
| POST | `/api/v1/projects` | 登录用户：新建空项目（普通用户自动加 `<用户名>/` 前缀；admin 可传完整合法名）；201 / 409 |
| GET | `/api/v1/projects` `/projects/{name}/files` | admin：全部项目（含未发布+校验错误）/ 所有者或 admin：文件清单 |
| PUT / GET / DELETE | `/api/v1/projects/{name}/files/{scope}/{path}` | 所有者或 admin：上传（raw body，≤2MB）/ 下载 / 删除；`common/readme.md` 上传即校验；普通用户仅限自己命名空间 |
| POST | `/api/v1/projects/{name}/import` | 所有者或 admin：tar.gz 整包导入（路径 `common/…`、`amd64/…`），整包先校验后写 |
| GET / DELETE | `/api/v1/projects/{name}/delete-preview` `/projects/{name}` | 所有者或 admin：删除前预览（文档数/字节、tag 数/标签/占用）/ 确认后级联删除文档目录 + 同名镜像仓库全部 tag/manifest/revision、清理空仓库目录并触发 GC；GC 中 409，非所有者 403 |
| GET / POST | `/api/v1/users` `/users/{u}/reset-password` `/users/{u}/status` `DELETE /users/{u}` | admin：普通用户管理（创建/重置密码/禁用/删除） |
| GET / POST | `/api/v1/tokens` `/tokens/{id}/revoke` `DELETE /tokens/{id}` | API 令牌（明文只显示一次；删除只对已作废开放） |
| GET | `/api/v1/audit?limit=&offset=` | admin：审计（最新在前，不记密码/令牌明文） |
| GET | `/api/v1/site` | 页脚/站点公开信息 + 统计 + 状态（`ok|gc|degraded`）；admin 会话/令牌额外返回 `admin{disk_free_bytes,disk_total_bytes,min_free_mb,gc,uptime_seconds}` |
| GET / PUT | `/api/v1/site/admin` | admin：读/整体保存全站设置（站点信息、`registration_open`、`email_domains`、`smtp`）；`smtp.password` 留空=不变；开注册但 SMTP 未就绪返回 400；审计 `site_update` |
| POST | `/api/v1/site/test-mail` | admin：用已保存 SMTP 配置发测试邮件 `{to}`，失败 502 `mail_send_failed`；审计 `smtp_test` |
| POST | `/api/v1/auth/register/send-code` `/auth/register` | 匿名（开放注册时）：发注册验证码 / 校验验证码建普通用户并自动登录；审计 `email_code` / `register` |
| POST | `/api/v1/auth/forgot-password/send-code` `/auth/forgot-password/reset` | 匿名：发重置验证码（统一回同一句话防枚举）/ 验证码 + 新密码重置（清会话 + 作废全部令牌）；审计 `email_code` / `password_reset_email` |
| POST | `/api/v1/me/email/send-code` `/me/email` | 登录用户：发绑定验证码 / 验证码确认绑定或修改自己的邮箱；审计 `email_code` / `email_bind` |
| POST | `/api/v1/users/{u}/email` | admin：直接代设（`{"email":"a@b.com"}`）或清空（`{"email":""}`）某用户邮箱；审计 `user_email_set` |
| GET | `/auth/token` | distribution token auth 的 realm：匿名只发 pull，登录后发 pull,push（read 令牌只 pull；普通用户仅对自己命名空间 `<用户名>/...` 的仓库发 push，admin 不限） |

## 目录与挂载

| 宿主机 | 容器内 | 读写 | 内容 |
|---|---|---|---|
| `${REGISTRY_HOST_DIR:-/srv/registry-admin/registry}` | `/var/lib/registry` | 读写 | registry 镜像层 / manifests（官方 distribution 存储布局）；已有数据目录可直接指向原路径 |
| `${ADMIN_HOST_DIR:-/srv/registry-admin/admin}` | `/var/lib/registry-admin` | 读写 | `users.json`、`sessions.json`、`tokens.json`、`audit.jsonl`、`site.json`（全站设置/邮件配置，0600）、`signing.key`（0600）/`signing.crt`（token 签名，registry 的 rootcertbundle 指向它）、`projects/<项目>/…`（命名空间项目为 `projects/<用户名>/<项目名>/…`，含 `project.json` 元数据/owner） |
| 镜像内 `/etc/distribution/config.yml`、`config-readonly.yml` | 同左 | 启动时生成 | 管理进程按环境变量生成的两份 registry 配置（常规 / 只读） |

## 启动

```bash
docker compose up -d          # 旧环境可用 docker-compose up -d（compose 文件保留 version: "2"）
docker compose logs -f
# 日志里找「管理员恢复码」：docker logs registry-admin | grep 恢复码
curl -s http://127.0.0.1:8080/api/v1/healthz        # 探活（应 HTTP 200 且 ok:true）
docker compose down                                   # 数据在宿主机目录，不丢
```

首次打开首页会要求设置 admin 密码（不预置默认密码）。忘记密码：打开 `/recover` → `docker restart registry-admin` → 看日志新恢复码 → 回填。

Docker 客户端（目标机需把 `主机:5000` 加进 `insecure-registries`）：

```bash
docker pull <registry_addr>/<repo>:<tag>              # 匿名可拉
docker login <registry_addr>                          # 账密 = 管理台账号，或 API 令牌当作密码
docker push <registry_addr>/<repo>:<tag>              # 必须登录；普通用户仅可推 <用户名>/... 仓库
```

## 配置（对应 env.example）

| key | 默认 | 作用 |
|---|---|---|
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8080` | 管理端对外地址：Docker token auth 的 realm、生成部署命令的默认说明。**必须改成浏览器/目标机真能访问的地址** |
| `PUBLIC_REGISTRY_ADDR` | 空 | registry 对外「主机:端口」，只用于页面显示 pull 命令；空则前端用当前主机名:5000 |
| `REGISTRY_HOST_DIR` | `/srv/registry-admin/registry` | 宿主机上的 registry 数据目录（挂到 `/var/lib/registry`）；沿用已有 registry 数据时指向原目录 |
| `ADMIN_HOST_DIR` | `/srv/registry-admin/admin` | 宿主机上的管理数据目录（挂到 `/var/lib/registry-admin`） |
| `REGISTRY_PORT` / `ADMIN_PORT` | 5000 / 8080 | 宿主机端口映射 |
| `MIN_FREE_MB` | 300 | 磁盘剩余低于此值时 healthz 503（容器 unhealthy） |
| `ALLOW_ANON_DEPLOY` | 1 | 是否允许未登录生成部署命令（0=必须登录） |
| `TOKEN_TTL` | 300 | registry Bearer token 有效期（秒）；禁用/改密后旧 token 最多再活这么久 |
| `TZ` | Asia/Shanghai | 时区（日志/时间展示） |

镜像内还可覆盖（一般不用）：`LISTEN_ADDR`、`REGISTRY_URL`、`REGISTRY_BIN`、`DIST_DIR`、`STORAGE_DIR`、`ADMIN_DATA_DIR`、`TOKEN_SERVICE`、`TOKEN_ISSUER`。

## 踩过的坑

- 症状：仓库列表里出现 `0 tag / 0 B` 的仓库。原因：`docker push` 开始/失败会创建仓库目录，删除全部 tag/manifest 后 distribution 的删除接口与 GC 都不删空的仓库目录。解法：仓库列表点「清理空仓库」；含未打 tag manifest 的需先删 manifest 或跑 GC `--delete-untagged`，确认无 manifest 后再清理。
- 症状：删了 tag、registry 里也删了 manifest，但 `du` 看存储目录没变小。原因：distribution 的 blob 按内容寻址、全局共享，删 manifest 只是断引用；必须跑 `garbage-collect`（mark-sweep）才真删层。解法：`POST /api/v1/delete` 带 `gc:true` 或网页勾选「删除后立即 GC」。
- 症状：并发 push 时跑 GC，推成功的镜像之后拉不下来（`blob unknown`）。原因：GC 与写入并发会误删刚上传的层。解法：GC 前把 registry 切到只读配置并重启子进程（`storage.maintenance.readonly.enabled: true`），gc 完切回；只读窗口内管理端删除接口返回 409，push 会被 registry 拒绝。
- 症状：两个 tag 指向同一 digest，删其中一个导致另一个也拉不到。原因：registry API 只有按 digest 删 manifest，会把指向它的 tag 一起删。解法：只勾选一部分时先取 manifest 原文 → 删 digest → 用剩余 tag 逐个 PUT 回去（即只 untag）；全部勾选才真删 manifest。
- 症状：`docker pull` 匿名能拉，但 `docker push` 报 `no basic auth credentials` / `denied`。原因：本镜像启用了 distribution token auth（匿名只发 pull 权限）。解法：先 `docker login`（用管理台账号密码，或 full 权限的 API 令牌当密码）。
- 症状：`docker login` 时卡住或 401。原因：`PUBLIC_BASE_URL` 写的是 `127.0.0.1` 或容器内地址，docker 客户端取不到 token（realm）。解法：改成客户端能访问的地址；同时把 `主机:5000` 加入 `insecure-registries`。
- 症状：改 `PUBLIC_BASE_URL` 后 docker 仍走旧地址。原因：配置在启动时生成。解法：改 `.env` 后 `docker compose up -d` 重建容器。
- 症状：README 上传返回 400 `readme_invalid`。原因：front matter 缺必填字段（format/title/summary/archs/license）或 archs 声明的架构目录还没上传文件，或缺 5 个必填 `##` 章节。解法：按网页「管理」页签里的模板补；响应 `details` 有行号和原因。
- 症状：`/healthz` 503。原因：磁盘剩余 < `MIN_FREE_MB`，或 registry 子进程没起来（看 `docker logs`）。解法：清理磁盘或跑 GC；确认 `GET /api/v1/overview` 里 `registry_alive`。

## 已知取舍

- **单容器两进程**（管理进程 PID 1 + registry 子进程）：为了 GC 能切配置、停写、重启都在一个容器内完成；代价是「一个镜像一个主进程」被打破，registry 挂了由管理进程的监管循环 700ms 后拉起。
- **纯 HTTP**（内网）：token auth 的 realm 和 registry 都是明文 HTTP；令牌在链路上可被同网段嗅探。要上公网需自行在前面加 TLS 反向代理并同时改 `PUBLIC_BASE_URL` 为 https。
- **GC 是 stop-the-world**：只读窗口内推送会失败（返回 503/405 类错误），窗口从几秒到几十秒取决于层数；官方没有在线 GC API，这是唯一正确做法。
- **`--delete-untagged` 默认关**：勾选后会清掉没有 tag 引用的 manifest（含构建缓存类残留），有误删风险。
- **令牌明文只显示一次**，服务端只存 sha256；丢了只能作废重建。
- **账号禁用 / 改密后**，已经签发给 docker 客户端的 Bearer token 最多还能活 `TOKEN_TTL` 秒（默认 300s），不是立刻失效。
- **部署命令是一次性自包含凭据**：命令/脚本不落盘、服务端不保存（0.3 已移除部署档案与 `/d/{id}`），谁拿到命令或下载的 `.sh` 谁就能在目标机部署。命令里携带填好的配置（可能含敏感值），不要外传；关掉页面后只能靠你自己保留的命令或脚本。
- **重启策略用 `docker update` 写在容器上**：部署页单选（默认 `unless-stopped`），脚本在 `compose up -d` 后对本次启动的容器执行 `docker update --restart=<策略>`，不改项目 compose 文件；若之后手工执行 `docker compose up -d` 重建容器，会按 compose 文件里的 `restart` 原值重新生效。
- **普通用户项目归属按命名空间隔离**：普通用户项目固定 `<用户名>/<项目名>`，只能创建/管理/删除自己的项目并只能推 `<用户名>/...` 镜像；admin 可管理/删除所有项目（含历史单段项目）。删除项目会同时删同名镜像仓库全部 tag/manifest/revision 并触发 GC，不检查其他 compose 是否引用同名镜像（同名即级联删，删前有预览确认）。
- **项目文件不保存历史版本**，覆盖即覆盖；不解析 Dockerfile、不构建镜像（构建走你自己的 CI / `docker build`）。
- **readme 渲染是自写极简 Markdown**（标题/列表/表格/代码块/链接），不支持图片、内嵌 HTML、脚本（防 XSS）。
- **未做 OpenAPI 文件**：`/docs` 是手写并与实现同版内嵌的文档页；`/api/v1/openapi.json` 尚未提供。
- **邮箱验证码只存内存**：容器重启后未使用的验证码全部失效（重新发一次即可）；单实例部署天然一致。
- **SMTP 密码明文存 `site.json`**（0600，容器内可读，接口只写不读）；`none` 加密仅适合内网中继，公网邮箱请用 `starttls` 或 `ssl`。
- **admin 不参与邮箱找回**：即使绑定了邮箱也不会收到重置码（避免邮箱被盗后绕过恢复码）；admin 忘记密码只能走容器日志恢复码 `/recover`。
- **邮箱域名白名单只约束注册**，不限制登录后绑定/修改邮箱和 admin 代设邮箱；白名单匹配同时放行子域名。
- **开放注册的用户即普通用户**（只读仓库/项目、部署命令、自己的令牌/密码/邮箱，并可创建/管理/删除自己的 `<用户名>/<项目名>` 项目、只推自己命名空间镜像），删任意 tag、GC、管用户、全站设置仍只有 admin。
- **单实例**：会话/限速/邮箱验证码/GC 状态都在进程内存 + 数据目录里，不能多副本同时跑同一份数据目录。