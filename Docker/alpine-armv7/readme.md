# alpine-armv7（内网 alpine 底座的 32 位 ARM 变体）

内网 registry 的 `repo.local.com/alpine:v3.23` 只有 amd64，armv7 机器（玩客云等）拉不动它。
这枚 `repo.local.com/alpine:v3.23-armv7` 用官方 `alpine-minirootfs-3.23.3-armv7.tar.gz` 解包后
`docker import --platform linux/arm/v7` 得到，版本与 amd64 那枚对齐（alpine-release 3.23.3）。

## 身份

- 镜像：`repo.local.com/alpine:v3.23-armv7`（arch=arm, variant=v7）
- 目录：`/root/git/maintenceSh/Docker/alpine-armv7/`
- 构建脚本：`build.sh`（下载 minirootfs 缓存在 `/root/bak/`，解包 → import）

## 做什么 / 不做什么

- 做：给 armv7 的镜像当 `FROM` 底座（`frpDocker/Dockerfile.armv7` 用它）。
- 不做：不在构建机上执行（构建机无 qemu）；不装任何额外包——需要的东西由上层 Dockerfile 的 builder 阶段交叉准备好后 COPY 进来。
- `/etc/apk/repositories` 已换成内网源（`http://repo.local.com:8080`，armv7 索引实测可用），只用于以后临时排障。

## 踩过的坑

- 构建机 buildx 只有 linux/amd64，binfmt 里没注册 qemu → 任何 `RUN` 执行 arm 二进制都会失败；所以 armv7 镜像的最终阶段只能 COPY（见 `frpDocker/Dockerfile.armv7`）。
- 内网 `docker pull --platform linux/arm/v7 repo.local.com/alpine:v3.23` 报 does not match：内网这枚是单架构 amd64。