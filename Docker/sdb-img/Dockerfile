# repo.local.com/sdb:1.0
#
# AI 表格 agent 的代码执行沙箱：收一段 JSON 网格 + 一段 Python，跑完回一段 JSON 网格。
#
# 为什么单独一个镜像、不塞进 web：
#   模型写的代码是"不可信输入"，必须与站点彻底隔离 —— 不共享网络、不共享文件系统、
#   不与 php-fpm 同权限，跑飞了只能伤到自己。当初"升级包不许执行任意代码"那条红线，
#   在这里不是被放弃，而是换了个守法：代码只能进这个隔离间。
#
# 体积：目标 150MB 上下（alpine 8 + python3 ~55 + numpy ~25 + pandas ~50），
#   全是大件但每一个都在干正事：pandas 是模型写表格变换代码成功率最高的载体，
#   没有它，模型只能手写循环，出错率高一个数量级。
#
# 构建：docker build -t repo.local.com/sdb:1.0 .

FROM repo.local.com/alpine:v3.23

# 内网源，唯一允许的改写方向
RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories && \
    apk add --no-cache python3 py3-pandas py3-numpy tzdata && \
    rm -rf /var/cache/apk/* /root/.cache

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY app/ /app/

# 不用 root 跑：任务子进程继承这个身份，能写的地方只有 /tmp
RUN addgroup -g 1000 job && \
    adduser -D -u 1000 -G job -s /bin/sh job && \
    chown -R job:job /app
USER job

EXPOSE 8099

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8099/health || exit 1

ENTRYPOINT ["python3", "/app/server.py"]
