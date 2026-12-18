# 31.33 语音服务镜像（SenseVoice ASR + MeloTTS）

把 31.33 上 `9100` 那个 FastAPI 服务（`/opt/sensevoice`）打成镜像，2026-12-11 已在真机切换上线。

镜像：内网 `repo.local.com/sensevoice:0.1` / `:0.1-39ba603979d5`；阿里云 `registry.cn-hangzhou.aliyuncs.com/sanwenjing/sensevoice:0.1`（同 digest `sha256:12e8726d…`，2026-12-11 由内网仓库转推）

## 一、设计取舍

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| 模型 | **不进镜像**，`/opt/sensevoice/models` 只读挂载 | 405MB，且换模型不该重建镜像（跟 llamacppDocker 同一条纪律） |
| 底座 | `repo.local.com/ssh-ubuntu:1.0` | Docker Hub 在 31.33 上不通；本机 python 3.12 对得上 |
| 依赖 | 只在镜像里 `pip install` 9 个固定版本包 | 不搬宿主的 venv，路径干净、可复现 |
| ffmpeg | fs-voice 镜像里那个 **3.1MB 静态版** | apt 整套 54MB；小丽只取 wav，编码不需要 ffmpeg |
| 网络 | `network_mode: host` | `LLM_BASE=127.0.0.1:18181` 必须命中宿主上的 llama 容器；小丽从 31.150 直连 9100 |
| 入口 | `ENTRYPOINT []` | 底座自带 `/bin/sh /np.start`，会把 CMD 吃掉 |

## 二、体积账（567MB，逐层）

```
342MB  repo.local.com/ssh-ubuntu:1.0   底座
 42MB  apt: libsndfile1 + ca-certificates + python3.12-venv
177MB  venv: 9 个包（fastapi/uvicorn/sherpa-onnx/numpy/soundfile/requests/
       python-multipart/uvloop/httptools）+ 自动带进来的 20 个传递依赖
3.1MB  ffmpeg-static（musl 静态，Ubuntu 上实测可跑）
13KB   asr_app.py
```

要再小，只有两条：换 debootstrap 精简底座（省约 250MB），或把 venv 里的 pip/setuptools 删掉（省 18MB）。

## 三、构建

```bash
cd /root/git/maintenceSh/Docker/voiceDocker
./build.sh                       # 打 0.1
BUILD_ID=0.2 ./build.sh          # 打 0.2
```

- 外部网络只依赖两处：apt 与 pypi 都走 `mirrors.cloud.tencent.com`（实测 200MB/s 级）
- `ffmpeg-static` 从 `repo.local.com/fs-voice:2.12` 里抠出来，**不入库**，build.sh 会校验 md5
  `3e3fddad98ad83f2eb0675ac6daf21cc`——换来源必须显式改这个预期值
- 产物双 tag：`:0.1` 和 `:0.1-39ba603979d5`（后者是 asr_app.py 内容哈希前 12 位）
- 构建指纹写进 `/etc/voice-build.json`，并打印在容器日志第一行

## 四、部署与回滚

```bash
docker-compose up -d                                   # 起
docker-compose down && systemctl enable --now sensevoice   # 回滚到 systemd（venv 版）
```

- `sensevoice.service` 已 `disable`（unit、`venv-slim.conf` drop-in、旧 venv 全部保留）
- 8 个 env 是 systemd unit + drop-in 两层合并后的最终值，写在 `compose` 的 `environment` 里。
  **少一个 ASR_THREADS/OMP_NUM_THREADS 就会静默退回默认值**，延迟变了没人知道
- 健康检查验的是「模型加载完成」（`load_sec` 有值且 TTS 无 error），不是端口通

## 五、验收（2026-12-11，影子 19100 双跑后才切）

| 项 | 结果 |
| --- | --- |
| ASR wav | 与线上**逐字一致** |
| ASR mp3 / mka | 与线上**逐字一致**（证明静态 ffmpeg 够用） |
| ASR rtf | 老 0.059 / 新 0.040（容器内反而更快） |
| TTS | 同文本字节数完全相同，rtf 0.27 |
| `/v1/audio/chat/completions` | 通，容器内确实连到了宿主 18181 的 llama |
| 启动到 healthz | 约 8 秒 |
| 跨机（31.150 → 31.33:9100） | 真实 8k 电话录音 ASR rtf 0.015，TTS 正常 |

TTS 音频**不能拿 md5 判**：melo 合成带随机噪声，同一服务连跑两次字节就不同。要比就比长度 + 8k 回灌比字。

## 六、已知限制

- `response_format` 只支持 `wav` / `pcm`。`mp3` / `opus` / `aac` 需要 ffmpeg 编码器，静态版没有——小丽只用 wav，已确认
- `HEALTHCHECK` 固定探 `127.0.0.1:9100`。用 host 网络在别的端口（如 19100）起影子实例时，它会探到宿主上真正的 9100，
  健康状态会假阳性——影子测试请看 `curl :19100/healthz`，别信 docker 的 healthy
- 容器内以 root 运行（未降权）。模型目录只读挂载、`no-new-privileges` 已开

## 七、踩过的坑（别重踩）

1. `sed -E 's|...(archive|security)...|...|'` —— 括号里的 `|` 会和分隔符打架，报 `unknown option to 's'`，换 `#` 做分隔符
2. `.dockerignore` 里写了 `ffmpeg-static`，构建时 `COPY` 直接找不到文件——**被 ignore 的文件不能 COPY**
3. 底座 `ENTRYPOINT /bin/sh /np.start` 会吞掉 CMD，容器起来只打印一行 `/etc/hosts` 就退出，必须 `ENTRYPOINT []`
4. `ARG BASE_IMAGE` 在 `FROM` 前声明，进 stage 后要**再声明一次**，否则写进 build.json 是空串
5. 构建脚本里 `./build.sh | tail -30` 会把失败吞掉（管道退出码是 tail 的），日志要 `> file 2>&1` 再 echo `$?`
