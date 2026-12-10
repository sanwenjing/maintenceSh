# llamacppDocker

把 `192.168.31.33:18181` 上那套 llama.cpp 推理服务做成镜像。当前线上跑的是 systemd
单元 `llama-server.service`，本目录是它的容器化版本。

## 现状（2026-12-10 实测）

| 项 | 值 |
|---|---|
| 镜像（内网） | `repo.local.com/llamacpp:0.1` / `:0.1-9a278b02b` |
| 镜像（阿里云） | `registry.cn-hangzhou.aliyuncs.com/sanwenjing/llamacpp:0.1`，同 digest `sha256:a6294b06…`（2026-12-11 由内网转推） |
| 体积 | 946 MB |
| 其中 llama-server 本体 | **65.6 MB**（只编 sm_61） |
| 其中 NVIDIA GEMM 库 | **828 MB**（cublas 111 MB + cublasLt 717 MB） |
| 其中 runtime/glibc/busybox | ~10 MB |
| 模型 | 不进镜像，只读挂 `/opt/models` → `/models` |

## 体积构成，以及为什么砍不动

看上去 946 MB 不像「短小精悍」，但拆开看，**我们自己产出的东西只有 65 MB**：

- `llama-server` 65.6 MB —— 单二进制、只含 sm_61 的 CUDA 内核、不带任何 `.so` 碎片
- `libcublas.so.12` 111 MB + `libcublasLt.so.12` 717 MB —— NVIDIA 的矩阵乘库

试过的两条减重路，都堵死：

1. **`GGML_CUDA_FORCE_MMQ=ON` 不链 cublas**：编译能过，但 `libcublas` 自己就
   `NEEDED libcublasLt.so.12`（`readelf -d` 实测），而视觉编码器的 conv 路径必须用
   cublas。只要保留图片输入，这两块就都在。
2. **打补丁摘掉 cublasLt**：做了，dry-run 通过、也编过了，但 `ldd` 里 cublasLt 仍在
   —— 因为它是 cublas 的传递依赖，白掉 717 MB 的同时丢掉 FP8 加速。补丁已撤，
   镜像保持贴近上游。

结论：**946 MB 是「CUDA + 视觉」这套组合的体积下沿**，不是没优化。真要再小，只能
砍掉 CUDA（CPU 推理）或砍掉视觉（不做图），那是另一个取舍，得单独定。

## 为什么这么设计（都是踩过或验过的）

| 决定 | 原因 |
|---|---|
| 底座用 `repo.local.com/ssh-ubuntu:1.0` 而不是 `nvidia/cuda:*` | 本网络 `registry-1.docker.io` 实测超时（`context deadline exceeded`），Docker Hub 整条路不通 |
| apt 走 `mirrors.cloud.tencent.com` | aliyun 会落到一个 78 KB/s 的 CDN 节点（apt 一包 60 秒），腾讯云实测 13.6 MB/s |
| CUDA 固定 12.8 | 目标卡 P102-100 是 Pascal `sm_61`，**CUDA 13 已不支持 Pascal** |
| 只编 `sm_61` | 别的架构编了也用不上 |
| `build --network host` | 桥接网络下 apt 只有几十 KB/s，host 网络才能跑满（构建期不需要隔离） |
| 源码由 build.sh 打包进上下文 | 本网络到 GitHub 限速约 **32 KB/s**（39 MB 的源码包拉了 20 分钟），构建期 clone 不可接受 |
| `FROM scratch` + 只拷 `ldd` 结果 | 不装任何多余包，`libcuda.so.1` 由 nvidia-container-toolkit 启动时注入 |
| 不做全静态 | cudart 运行时要 `dlopen("libcuda.so.1")`，glibc 静态化后没有 dlopen |
| `ENTRYPOINT /bin/busybox sh entrypoint.sh` | scratch 层不能 `RUN chmod`，本机又是 legacy builder（不支持 `COPY --chmod`），用 sh 显式解释执行，不依赖可执行位 |

## 目录内容

```
Dockerfile            两阶段：builder 编译 + scratch 组装
entrypoint.sh         启动时把 /etc/llama-build.json 打进日志
docker-compose.yml    与线上 systemd 参数逐项对齐的部署清单
env.example           运行期变量说明（.env 不入库）
versions.env          钉死的源码 commit / CUDA 版本 / 架构
build.sh              打包源码 + 构建 + 打双 tag + 体检
```

## 构建

```bash
# 源码（只下一次，之后复用；本网络约 20 分钟）
cd /root/build && curl -L -o llama.tar.gz \
  https://codeload.github.com/ggml-org/llama.cpp/tar.gz/9a278b02b
tar xzf llama.tar.gz && mv llama.cpp-9a278b02b llama.cpp-src

# 构建（约 15–18 分钟，其中 CUDA 内核编译是主体）
cd /root/git/maintenceSh/Docker/llamacppDocker
./build.sh                 # BUILD_ID 默认 0.1，-j 8
```

产出 tag：`repo.local.com/llamacpp:0.1` 与 `:0.1-<commit>`。前者给 compose 引用，
后者用于精确回滚。**禁止用 latest。**

## 验证

已通过（不需要 GPU）：

```bash
docker run --rm repo.local.com/llamacpp:0.1 --version
# 输出首行为 [llama-server] build: {"build":"0.1","commit":"9a278b02b",...}
```

未通过 / 待验（需要 GPU，而显存只剩 2.8 GB，跑不了第二个实例）：
**必须和切换放在同一个窗口里做**，三项：`/health`、中文对话、**带图请求**。

对比基线：native 版实测 16 token 输入 / 31 token 输出，生成 44 tok/s。

## 切换与回滚

顺序是硬约束，反了 compose 会端口占用起不来：

```bash
systemctl stop llama-server          # 先停（单元保留，不 disable 不删）
cd /root/git/maintenceSh/Docker/llamacppDocker && docker compose up -d
```

回滚（30 秒）：

```bash
docker compose down
systemctl start llama-server
```

`/etc/systemd/system/llama-server.service` 及那几个 `.bak.*` 一律不动。

## 已知限制

- **Flash Attention 仍是关的**：Pascal 不支持 FA over K/V rows，这是卡的问题，镜像化解决不了。
- **单并发**：`--parallel 1`，只有一个 slot，多人同时用会排队。
- **无鉴权**：未设 `--api-key`，与现状一致；要对外暴露需单独立项（会打到所有调用方）。
- **env 变量名未逐个核对**：compose 用显式 `command` 保证与线上参数一致，`LLAMA_ARG_*`
  的完整映射需在容器内跑一次 `--help` 才敢确认，尚未做。

## 十一、首次实机切换（2026-12-10 22:30 起）

从 systemd 切到容器，真机上跑通，数字如下。

### 切换步骤与耗时

1. `systemctl stop llama-server`（端口随即释放）
2. `docker-compose up -d`
3. `/health` 返回 ok：**约 30 秒**（模型 5.8GB mmap 从盘读，与原 systemd 同量级）

### 验收数字（与 systemd 版本对照）

| 项 | systemd 原版 | 容器版 |
| --- | --- | --- |
| 生成速度 | 44 tok/s | **44.16 tok/s** |
| 预填充 | 86 tok/s | 134.8 tok/s（短 prompt 31 token，样本小） |
| 显存占用 | 7469 MiB / 10240 | 7381 MiB / 10240 |
| 容器/进程内存 | MemoryMax 8G，峰值 8.0G | 4.25 GiB（cgroup 统计，含 page cache） |
| 首字延迟 | — | 0.85s（27 token 回答） |

内容验收：

- 文字：问「用一句中文介绍你自己，再算 37*58」→ 正确答 2146
- 看图：白底 3 个红圆 + 1 个绿方块 → 「红色圆形 3 个、绿色正方形 1 个」，完全正确（1.44s）

### 两个与初版不同的地方

1. **GPU 写法换了**：31.33 上只有 `docker-compose 1.29`（v1），**不认 `deploy.resources.devices`，会被静默忽略**，容器会拿不到卡。
   改成 `runtime: nvidia` + `NVIDIA_VISIBLE_DEVICES=all`（宿主机 `docker info` 里 `nvidia` runtime 已注册，默认 runtime 仍是 runc）。
   以后装了 compose v2，可以换回 `deploy.resources.reservations.devices`。
2. **systemd 已 disable**：unit 文件与 `override.conf`、各 `.bak` 全部保留，只是不再开机自启，避免重启后与容器抢 18181。

### 回滚

```bash
cd /root/git/maintenceSh/Docker/llamacppDocker
docker-compose down
systemctl enable --now llama-server
```

### 已知现象（不是故障）

- 日志首行打印 build 0.1 / commit 9a278b02b；但 `--version` 报 `build 0`、`commit unknown`——tarball 不带 `.git`，取不到版本哈希，属已知瑕疵。
- `blk.32.* 未使用张量`、`Flash Attention 不可用`（Pascal 不支持 FA over K/V）——上游原版同样如此。
- 无 API key + CORS 全开：与切换前一致，未改。