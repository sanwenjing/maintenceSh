# =============================================================================
# llamacppDocker —— llama.cpp（CUDA / MMQ）推理服务镜像
#
# 为什么长这样，改之前先读：
# 1) 底座不用 nvidia/cuda:*：本网络 registry-1.docker.io 不可达（实测超时），
#    底座用内网已有的 repo.local.com/ssh-ubuntu:1.0（Ubuntu 24.04）。
#    apt 走 aliyun，CUDA 工具链走 developer.download.nvidia.com（实测可达）。
# 2) 目标卡 P102-100 是 Pascal sm_61。CUDA 13 已不支持 Pascal，工具链固定 12.8，
#    且只编 sm_61 一个架构。
# 3) GGML_CUDA_FORCE_MMQ=ON（C 方案）：矩阵乘走 ggml 自带 MMQ 内核，不链
#    cublas / cublasLt，省约 400MB。代价是视觉编码器也走 MMQ，必须实测验过。
# 4) 最终层 FROM scratch，只拷运行必需的库；libcuda.so.1 由 nvidia-container-toolkit
#    启动时注入，不进镜像。模型一律不进镜像，运行期只读挂到 /models。
# 5) 不能做全静态：cudart 运行时要 dlopen("libcuda.so.1")，glibc 静态化后没有
#    dlopen。所以必须留动态 glibc，这也是最终层要拷那几个 .so 的原因。
# 6) 源码由 build.sh 打包成 llama.cpp-src.tar.gz 放进构建上下文，镜像里不再
#    git clone —— 本网络到 GitHub 限速约 30KB/s，构建期拉源码不可接受。
# =============================================================================

ARG UBUNTU_BASE=repo.local.com/ssh-ubuntu:1.0

FROM ${UBUNTU_BASE} AS builder
SHELL ["/bin/bash", "-c"]
ENV DEBIAN_FRONTEND=noninteractive

ARG CUDA_VER=12.8
ARG CUDA_ARCH=61
ARG CMAKE_JOBS=8
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown

# --- 基础工具链：只走内网可达源 ---
# 镜像源选腾讯云：本机实测 13.6MB/s，而 aliyun 会落到一个只有 78KB/s 的 CDN 节点上
# （2026-12-10 实测，apt 一个包 60 秒，换源后秒下）。别随手改回 aliyun。
RUN set -eux; \
    rm -f /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; \
    printf '%s\n' \
      'deb https://mirrors.cloud.tencent.com/ubuntu/ noble main restricted universe multiverse' \
      'deb https://mirrors.cloud.tencent.com/ubuntu/ noble-updates main restricted universe multiverse' \
      'deb https://mirrors.cloud.tencent.com/ubuntu/ noble-security main restricted universe multiverse' \
      > /etc/apt/sources.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      build-essential cmake ca-certificates curl gnupg busybox-static patch \
      libnvidia-ml-dev; \
    rm -rf /var/lib/apt/lists/*

# --- CUDA 12.8：只装编译所需。注意仍要 cublas（视觉的 conv 路径要用，
#     111MB），但 cublasLt 靠下面的补丁摘掉（717MB） ---
RUN set -eux; \
    curl -fsSL -o /tmp/cuda-keyring.deb \
      https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64/cuda-keyring_1.1-1_all.deb; \
    dpkg -i /tmp/cuda-keyring.deb; \
    apt-get -o Acquire::Retries=10 update; \
    apt-get -o Acquire::Retries=10 install -y --no-install-recommends \
      "cuda-nvcc-${CUDA_VER/./-}" "cuda-cudart-dev-${CUDA_VER/./-}" \
      "cuda-cccl-${CUDA_VER/./-}" "libcublas-dev-${CUDA_VER/./-}"; \
    rm -rf /var/lib/apt/lists/* /tmp/*.deb

# --- 源码：由 build.sh 预先打包，避免构建期访问 GitHub ---
COPY llama.cpp-src.tar.gz /src/llama.tar.gz
RUN set -eux; mkdir -p /src/app; tar xzf /src/llama.tar.gz -C /src/app --strip-components=1

# 说明：曾经试过打补丁摘掉 libcublasLt（717MB），实测无效 —— libcublas 自己就
# NEEDED libcublasLt.so.12，只要链 cublas（视觉的 conv 路径必须用）就绕不开。
# 所以镜像保持贴近上游，不做源码补丁。详见 readme「体积构成」。


WORKDIR /src/app
RUN set -eux; \
    cmake -B build -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_CUDA_COMPILER=/usr/local/cuda-${CUDA_VER}/bin/nvcc \
      -DCUDAToolkit_ROOT=/usr/local/cuda-${CUDA_VER} \
      -DGGML_CUDA=ON \
      -DGGML_CUDA_FORCE_MMQ=ON \
      -DCMAKE_CUDA_ARCHITECTURES=${CUDA_ARCH} \
      -DGGML_NATIVE=OFF \
      -DGGML_CPU_ALL_VARIANTS=OFF \
      -DBUILD_SHARED_LIBS=OFF \
      -DLLAMA_BUILD_TESTS=OFF \
      -DLLAMA_BUILD_EXAMPLES=OFF; \
    cmake --build build --target llama-server -j "${CMAKE_JOBS}"; \
    ls -l build/bin/llama-server; \
    ldd build/bin/llama-server

# --- 组装最小 rootfs：只拷 ldd 出来且不是驱动库的那些 ---
RUN set -eux; \
    mkdir -p /rootfs/usr/local/bin /rootfs/bin /rootfs/etc /rootfs/tmp /rootfs/dev /rootfs/models; \
    install -m 0755 build/bin/llama-server /rootfs/usr/local/bin/llama-server; \
    for lib in $(ldd build/bin/llama-server | awk '/=> \//{print $3} /ld-linux/{print $1}'); do \
      case "$lib" in */libcuda.so*) echo "skip driver lib: $lib"; continue;; esac; \
      mkdir -p "/rootfs$(dirname "$lib")"; cp -L "$lib" "/rootfs$lib"; \
      echo "copied: $lib"; \
    done; \
    install -m 0755 /bin/busybox /rootfs/bin/busybox; \
    ln -sf busybox /rootfs/bin/sh; \
    printf '%s\n' 'root:x:0:0:root:/root:/bin/sh' 'llama:x:10001:10001:llama:/tmp:/bin/sh' > /rootfs/etc/passwd; \
    printf '%s\n' 'root:x:0:' 'llama:x:10001:' > /rootfs/etc/group; \
    chmod 1777 /rootfs/tmp; \
    printf '{"build":"%s","commit":"%s","time":"%s","cuda":"%s","arch":"sm_%s","backend":"cuda-mmq","source":"github-archive"}\n' \
      "${BUILD_ID}" "${BUILD_COMMIT}" "${BUILD_TIME}" "${CUDA_VER}" "${CUDA_ARCH}" \
      > /rootfs/etc/llama-build.json; \
    cat /rootfs/etc/llama-build.json

# -----------------------------------------------------------------------------

FROM scratch
ARG BUILD_ID=dev
ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown

LABEL org.opencontainers.image.title="llama-server" \
      org.opencontainers.image.description="llama.cpp CUDA (MMQ) inference server, Pascal sm_61" \
      org.opencontainers.image.version="${BUILD_ID}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}"

COPY --from=builder /rootfs/ /
COPY entrypoint.sh /usr/local/bin/entrypoint.sh

ENV HOME=/tmp
EXPOSE 18181
USER 10001:10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
  CMD ["/bin/busybox","wget","-q","-O","/dev/null","http://127.0.0.1:18181/health"]

# scratch 层没法 RUN chmod，这台 docker 又是 legacy builder（不支持 COPY --chmod），
# 所以用 busybox sh 显式解释执行脚本，不依赖文件的可执行位，git 换行/权限变了也不炸。
ENTRYPOINT ["/bin/busybox", "sh", "/usr/local/bin/entrypoint.sh"]
CMD ["--host", "0.0.0.0", "--port", "18181"]
