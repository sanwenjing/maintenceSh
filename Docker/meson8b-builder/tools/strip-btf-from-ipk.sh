#!/bin/bash
# 把包库里所有 kmod ipk 里的 .ko 去掉 .BTF/.BTF.ext —— 内核 6.18 校验模块 BTF 失败会整模块加载失败
# 注意：data.tar.gz 只能装 rootfs 树，不能把 debian-binary/control.tar.gz 卷进去
set -e
OC=${OC:-$(ls /root/build/lede/staging_dir/toolchain-*/bin/*-objcopy | head -1)}
PKG=${PKG:-/data/ib/packages}
ALLKO=${ALLKO:-/tmp/allko}
rm -rf $ALLKO && mkdir -p $ALLKO /tmp/repack
n=0; mod=0; total=$(ls $PKG/kmod-*.ipk | wc -l)
for f in $PKG/kmod-*.ipk; do
  n=$((n+1))
  w=/tmp/repack/w
  rm -rf $w && mkdir -p $w && cd $w
  tar xzf "$f"
  [ -f ./data.tar.gz ] || { echo "SKIP(no data) $f"; continue; }
  tar xzf ./data.tar.gz
  rm -f ./data.tar.gz
  found=0
  for ko in $(find . -name "*.ko"); do
    "$OC" --remove-section=.BTF --remove-section=.BTF.ext "$ko" 2>/dev/null || true
    cp -f "$ko" $ALLKO/
    found=1
  done
  [ $found -eq 0 ] && continue
  tar czf /tmp/repack/data.tar.gz --exclude=./debian-binary --exclude=./control.tar.gz ./
  cp -f /tmp/repack/data.tar.gz ./data.tar.gz
  tar czf /tmp/repack/new.ipk ./debian-binary ./control.tar.gz ./data.tar.gz
  cp -f /tmp/repack/new.ipk "$f"
  mod=$((mod+1))
  [ $((n % 40)) -eq 0 ] && echo "  scanned $n/$total, repacked $mod"
done
echo "repacked $mod of $n, ko count $(ls $ALLKO | wc -l)"
cd $ALLKO && tar czf /tmp/allko-btf-stripped.tar.gz ./*.ko
ls -lh /tmp/allko-btf-stripped.tar.gz
