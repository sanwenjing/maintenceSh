#!/usr/bin/env python3
"""把 ImageBuilder 出的 emmc.img.gz 变成 USB Burning Tool 能吃的 Amlogic v2 烧录包。

用法：
    build_burn.py --img <…-ext4-emmc.img.gz> --outdir <job 输出目录> [--template <模板包>]

和 0.3 的区别（这一版是照 openwrt.ai 的 kwrt 12.08 玩客云包对出来的）：
  * 引导分区从模板里拿（现在是 32MB），不再用 IB 自己那 16MB 的；
  * 内核从 IB 的 boot 分区里取出来，如果有压缩就解开，重打 uImage 头（comp=0），
    再原地写回 32MB 的 FAT —— 16MB 装不下 19.98MB 的内核，当初才压成 gzip，
    而 gzip 的 uImage 在这台机器的 u-boot 上起不来；
  * boot.scr / DTB 沿用模板里那份（设备实测可用），不自己生成。

校验不过就退出非 0，不产出可下载的文件——宁愿报错，不给半成品。
"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import amltool  # noqa: E402

MB = 1 << 20
CHUNK_RAW, CHUNK_FILL, CHUNK_DONT_CARE = 0xCAC1, 0xCAC2, 0xCAC3
SPARSE_MAGIC = 0xED26FF3A
UIMAGE_MAGIC = 0x27051956


def die(msg):
    print("FAIL: " + msg, flush=True)
    sys.exit(2)


# ---------------------------------------------------------------- 裸盘镜像

def split(img_gz, outdir):
    """按 MBR 切出 boot(FAT) / rootfs(ext4) 两个分区。"""
    opener = gzip.open if img_gz.endswith(".gz") else open
    with opener(img_gz, "rb") as fh:
        mbr = fh.read(512)
        if struct.unpack_from("<H", mbr, 510)[0] != 0xAA55:
            die("不是盘镜像（没有 0x55AA 签名）")
        parts = []
        for i in range(4):
            e = mbr[0x1BE + i * 16:0x1BE + (i + 1) * 16]
            if not any(e):
                continue
            typ = e[4]
            lba, nsec = struct.unpack_from("<II", e, 8)
            name = {0x0C: "boot", 0x0B: "boot", 0x83: "rootfs"}.get(typ)
            if name:
                parts.append((name, lba * 512, nsec * 512))
        got = {p[0] for p in parts}
        if got != {"boot", "rootfs"}:
            die("分区表不对，期望 boot+rootfs，实际 %s" % sorted(got))
        out = {}
        for name, off, size in parts:
            fh.seek(off)
            path = os.path.join(outdir, name + ".bin")
            left = size
            with open(path, "wb") as w:
                while left > 0:
                    buf = fh.read(min(left, 8 * MB))
                    if not buf:
                        die("%s 读到文件尾，镜像不完整" % name)
                    w.write(buf)
                    left -= len(buf)
            out[name] = (path, size)
            print("  切出 %-6s %8.1f MB" % (name, size / MB), flush=True)
        return out


# ---------------------------------------------------------------- uImage

def uimage_at(buf, off):
    m, hcrc, t, size, load, ep, dcrc, os_, arch, typ, comp = struct.unpack(
        ">IIIIIIIBBBB", buf[off:off + 32])
    if m != UIMAGE_MAGIC:
        return None
    return dict(off=off, hcrc=hcrc, time=t, size=size, load=load, ep=ep, dcrc=dcrc,
                os=os_, arch=arch, typ=typ, comp=comp,
                name=buf[off + 32:off + 64].rstrip(b"\0").decode("latin-1"),
                payload=buf[off + 64:off + 64 + size])


def find_kernel(buf):
    """在 boot 分区里找内核 uImage（boot.scr 也是 uImage，但 typ=3，要跳过）。"""
    pos = 0
    while True:
        off = buf.find(struct.pack(">I", UIMAGE_MAGIC), pos)
        if off < 0:
            return None
        h = uimage_at(buf, off)
        if h and h["typ"] == 2 and h["size"] > 500000:
            return h
        pos = off + 1


def uimage_build(h, payload):
    head = bytearray(64)
    struct.pack_into(">IIIIIIIBBBB", head, 0, UIMAGE_MAGIC, 0, h["time"], len(payload),
                     h["load"], h["ep"], zlib.crc32(payload), h["os"], h["arch"], h["typ"], 0)
    name = h["name"].encode("latin-1")[:31]
    head[32:32 + len(name)] = name
    struct.pack_into(">I", head, 4, zlib.crc32(bytes(head)))
    return bytes(head) + payload


# ---------------------------------------------------------------- FAT16

def fat_layout(boot):
    bps, spc, rsv, nfat, rootent, tot16 = struct.unpack_from("<HBHBHH", boot, 11)
    fatsz = struct.unpack_from("<H", boot, 22)[0]
    # 32MB 的卷扇区数超过 65535，会走 TotalSectors32 那个字段，tot16 就是 0，
    # 这仍然是 FAT16 —— 判断依据是 FAT 表大小，不是扇区数字段。
    if fatsz == 0:
        die("引导分区不是 FAT16（FAT 表大小=0，看起来是 FAT32）")
    root_off = (rsv + nfat * fatsz) * bps
    return dict(bps=bps, spc=spc, clus=bps * spc, fatsz=fatsz, fat_off=rsv * bps,
                root_off=root_off, rootent=rootent,
                data_off=root_off + rootent * 32)


def fat_list(boot, lay):
    out = []
    for i in range(lay["rootent"]):
        e = lay["root_off"] + i * 32
        name = bytes(boot[e:e + 11])
        if name[:1] in (b"\x00", b"\xe5") or boot[e + 11] == 0x0F:
            continue
        clus = struct.unpack_from("<H", boot, e + 26)[0]
        size = struct.unpack_from("<I", boot, e + 28)[0]
        out.append(dict(entry=e, name=name.decode("latin-1").strip(), attr=boot[e + 11],
                        clus=clus, size=size,
                        off=lay["data_off"] + (clus - 2) * lay["clus"] if clus else lay["data_off"]))
    return out


def fat_chain_bytes(boot, lay, first):
    n, clus = 0, first
    while 2 <= clus < 0xFFF8 and n < 40000:
        n += 1
        clus = struct.unpack_from("<H", boot, lay["fat_off"] + clus * 2)[0]
    return n * lay["clus"]


def fat_put_uimage(boot, uimage):
    """把 UIMAGE 换成新的（只允许变小，簇链够用就原地写）。"""
    lay = fat_layout(boot)
    ent = [f for f in fat_list(boot, lay) if f["name"].upper().startswith("UIMAGE")]
    if not ent:
        die("模板引导分区里没有 UIMAGE")
    ent = ent[0]
    if uimage_at(boot, ent["off"]) is None:
        die("UIMAGE 数据偏移算错了，magic 不匹配")
    cap = fat_chain_bytes(boot, lay, ent["clus"])
    print("  模板 UIMAGE：%d 字节，簇链可容 %d 字节；新内核 %d 字节"
          % (ent["size"], cap, len(uimage)), flush=True)
    if len(uimage) > cap:
        die("新内核 %d 字节 > 簇链容量 %d 字节，需要重排 FAT（不做，以免写坏别的文件）"
            % (len(uimage), cap))
    boot[ent["off"]:ent["off"] + len(uimage)] = uimage
    struct.pack_into("<I", boot, ent["entry"] + 28, len(uimage))
    chk = uimage_at(boot, ent["off"])
    if chk is None or chk["size"] != len(uimage) - 64 or chk["comp"] != 0:
        die("写回后 uImage 头不对")
    if zlib.crc32(chk["payload"]) != chk["dcrc"]:
        die("写回后 data crc 不对")
    if struct.unpack_from("<I", boot, ent["entry"] + 28)[0] != len(uimage):
        die("写回后目录项长度不对")
    print("  ✓ 引导分区已换成未压缩内核：comp=0 size=%d 目录项=%d"
          % (chk["size"], len(uimage)), flush=True)
    for f in fat_list(boot, fat_layout(boot)):
        print("    %-10s %8d 字节" % (f["name"], f["size"]), flush=True)
    return boot


# ---------------------------------------------------------------- 模板

def sparse_decode(sp):
    magic, _maj, _mn, fh, ch, blk, tb, nchunks, _cs = struct.unpack_from("<IHHHHIIII", sp, 0)
    if magic != SPARSE_MAGIC:
        return None
    out = bytearray()
    pos = fh
    for _ in range(nchunks):
        typ, _r, nblk, tot = struct.unpack_from("<HHII", sp, pos)
        body = sp[pos + ch:pos + tot]
        nbytes = nblk * blk
        if typ == CHUNK_RAW:
            out += body
        elif typ == CHUNK_FILL:
            out += body[:4] * (nbytes // 4)
        else:
            out += b"\0" * nbytes
        pos += tot
    return bytes(out)


def template_boot(template_pkg):
    """从模板烧录包里把 boot 分区（含 kwrt 的 boot.scr / DTB）解出来。"""
    opener = gzip.open if template_pkg.endswith(".gz") else open
    with opener(template_pkg, "rb") as fh:
        doc = amltool.parse(fh.read())
    for e in doc["items"]:
        if e["type"] == "PARTITION" and e["name"] == "boot":
            raw = sparse_decode(e["payload"])
            if raw is None:
                die("模板的 boot 分区不是 sparse")
            print("  模板 boot 分区 %d 字节 (%.0f MB)" % (len(raw), len(raw) / MB), flush=True)
            return bytearray(raw)
    die("模板包里没有 boot 分区")


# ---------------------------------------------------------------- 校验

def _hash_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for buf in iter(lambda: fh.read(8 * MB), b""):
            h.update(buf)
    return h.hexdigest()


def _hash_sparse_chunks(payload):
    magic, _maj, _min, fh, ch, blk, total_blks, nchunks, _cs = struct.unpack_from("<IHHHHIIII", payload, 0)
    if magic != SPARSE_MAGIC:
        return None, 0, 0
    h = hashlib.sha1()
    pos, zeros, written = fh, None, 0
    for _ in range(nchunks):
        typ, _r, nblk, tot = struct.unpack_from("<HHII", payload, pos)
        body = payload[pos + ch:pos + tot]
        nbytes = nblk * blk
        if typ == CHUNK_RAW:
            h.update(body)
        elif typ == CHUNK_FILL:
            h.update(body[:4] * (nbytes // 4))
        elif typ == CHUNK_DONT_CARE:
            if zeros is None:
                zeros = b"\0" * (4 * MB)
            left = nbytes
            while left > 0:
                step = min(left, len(zeros))
                h.update(zeros[:step])
                left -= step
        written += nbytes
        pos += tot
    return h.hexdigest(), written, total_blks * blk


def check(pkg, parts):
    data = open(pkg, "rb").read()
    doc = amltool.parse(data)
    if doc["size32"] != len(data):
        die("头里声明长度 %d 与实际 %d 不符" % (doc["size32"], len(data)))
    if (zlib.crc32(data[4:]) ^ 0xFFFFFFFF) != struct.unpack_from("<I", data, 0)[0]:
        die("头 crc 不一致")
    want = {"boot": _hash_file(parts["boot"][0]),
            "rootfs": _hash_file(parts["rootfs"][0])}
    for e in doc["items"]:
        if e["type"] != "PARTITION" or e["name"] not in want:
            continue
        got, written, declared = _hash_sparse_chunks(e["payload"])
        if got is None:
            die("%s 不是 sparse" % e["name"])
        if written != parts[e["name"]][1]:
            die("%s 解回 %d 字节，原分区 %d 字节，对不上" % (e["name"], written, parts[e["name"]][1]))
        if got != want[e["name"]]:
            die("%s 内容跟原分区 sha1 不一致" % e["name"])
        print("  ✓ %-6s sparse %6.1f MB -> 解回 %6.1f MB，分区 %4d MB，sha1 %s 与原分区一致"
              % (e["name"], len(e["payload"]) / MB, written / MB, declared / MB, got[:12]), flush=True)
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--img", required=True)
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--template", default=os.path.join(HERE, "template", "meson8b-burn-template.img.gz"))
    ap.add_argument("--rootfs", default="", help="用外部 root.ext4 替换切出来的 rootfs 分区")
    a = ap.parse_args()

    if not os.path.isfile(a.template):
        die("模板包不在：%s" % a.template)
    os.makedirs(a.outdir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="burn-", dir=os.environ.get("TMPDIR") or "/tmp")
    try:
        print("[1/5] 拆 IB 出的盘镜像", flush=True)
        parts = split(a.img, tmp)
        if a.rootfs:
            print("  用外部 rootfs：%s (%d 字节)" % (a.rootfs, os.path.getsize(a.rootfs)), flush=True)
            # 原镜像原样复制一份再修：e2fsck 会把"未检查"标记清掉，
            # 否则设备首挂会报 "mounting unchecked fs"，紧接着一点写入就可能被判成损坏而转只读。
            rf = os.path.join(tmp, "rootfs.ext4")
            shutil.copyfile(a.rootfs, rf)
            print("  e2fsck -fy 修文件系统", flush=True)
            fsck = subprocess.run(["e2fsck", "-fy", rf], capture_output=True, text=True)
            tail = (fsck.stdout or "").strip().splitlines()[-3:]
            for line in tail:
                print("    " + line, flush=True)
            if fsck.returncode not in (0, 1):
                die("e2fsck 失败（rc=%d），不给半成品" % fsck.returncode)
            parts["rootfs"] = (rf, os.path.getsize(rf))

        print("[2/5] 取内核并去压缩", flush=True)
        ib_boot = open(parts["boot"][0], "rb").read()
        kern = find_kernel(ib_boot)
        if not kern:
            die("IB 的 boot 分区里没找到内核 uImage")
        print("  IB 内核 uImage：comp=%d size=%d name=%s"
              % (kern["comp"], kern["size"], kern["name"]), flush=True)
        if kern["comp"] == 1:
            payload = gzip.decompress(kern["payload"])
        elif kern["comp"] == 0:
            payload = kern["payload"]
        else:
            die("不认识的 uImage 压缩方式 comp=%d" % kern["comp"])
        print("  解开 / 原样：%d -> %d 字节 (%.2f MB)"
              % (kern["size"], len(payload), len(payload) / MB), flush=True)
        uimage = uimage_build(kern, payload)

        print("[3/5] 套模板引导分区", flush=True)
        boot32 = template_boot(a.template)
        if len(uimage) > len(boot32) * 0.95:
            die("内核 %d 字节装不进 %d 字节的引导分区" % (len(uimage), len(boot32)))
        fat_put_uimage(boot32, uimage)
        boot_path = os.path.join(tmp, "boot32.bin")
        with open(boot_path, "wb") as w:
            w.write(boot32)
        parts["boot"] = (boot_path, len(boot32))

        print("[4/5] 打包", flush=True)
        raw_pkg = os.path.join(tmp, "burn.img")
        amltool.cmd_pack(argparse.Namespace(template=a.template, boot=parts["boot"][0],
                                           rootfs=parts["rootfs"][0], out=raw_pkg))
        print("[5/5] 校验", flush=True)
        check(raw_pkg, parts)

        base = os.path.basename(a.img)
        for suffix in ("-ext4-emmc_burn.img.gz", "-ext4-emmc.img.gz", "_burn.img.gz", ".img.gz"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        out = os.path.join(a.outdir, base + "_burn.img.gz")
        with open(raw_pkg, "rb") as src, \
                gzip.GzipFile(filename="", mode="wb", fileobj=open(out, "wb"),
                              compresslevel=9, mtime=0) as dst:
            shutil.copyfileobj(src, dst, 4 * MB)
        sha = hashlib.sha256(open(out, "rb").read()).hexdigest()
        info = {"file": os.path.basename(out), "size": os.path.getsize(out), "sha256": sha,
                "kernel_mb": round(len(payload) / MB, 2), "boot_mb": len(boot32) // MB,
                "kernel_comp": 0}
        print("OK " + json.dumps(info, ensure_ascii=False), flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
