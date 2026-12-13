#!/bin/bash
# 构建前置检查：确认 feed/ 里的 kmod ipk 全部已剥掉 .BTF/.BTF.ext
# 背景：内核 6.18 开了 CONFIG_DEBUG_INFO_BTF，模块 .BTF 校验失败(-22)会整模块拒绝加载，
#      表现为刷机后无 /sys/class/ieee80211、无线起不来。
# 注意：必须剥在 feed/（会打进镜像的 /opt/feed），只剥 /data/ib/packages 会被 entrypoint 的 rsync 覆盖回去。
set -e
cd "$(dirname "$0")/.."
FEED=${FEED:-feed}
bad=0
n=0
for f in "$FEED"/kmod-*.ipk; do
  n=$((n+1))
  if tar xzOf "$f" ./data.tar.gz 2>/dev/null | tar xzO 2>/dev/null | grep -qa '^\.BTF'; then
    echo "  ✗ 未剥 BTF: $(basename "$f")"
    bad=$((bad+1))
  fi
done
if [ "$bad" -gt 0 ]; then
  echo "feed 中有 $bad/$n 个 kmod 仍带 .BTF，先跑 tools/strip-btf-from-ipk.sh（PKG=$FEED）"
  exit 1
fi
echo "  ✓ feed 中 $n 个 kmod 均已剥 BTF"
