#!/usr/bin/env python3
"""amltool —— Amlogic v2 烧录包（aml_upgrade_package）读写工具。

只做三件事：
  verify  读包 -> 原样重组 -> 与原文件逐字节比对（自证格式理解正确）
  list    打印条目表
  pack    以现成包为模板，替换 boot / rootfs 两个分区，重算 sha1 与头校验

格式（两份真实样本反推，已验证逐字节一致）：
  0x000  header 0x280
          0x00 crc32   = ~crc32(文件[4:]) & 0xFFFFFFFF   （含自身之后的全部字节）
          0x04 version = 2
          0x08 magic   = 0x27b51956
          0x0c size32  = 解压后整包字节数（不是 crc）
          0x14         = 4
          0x18         = 条目数 + 1
          0x50         = 条目表结束偏移
          0x58         = extra 段长度（u-boot SPL / DDR 初始化代码，原样透传）
  0x280  item 表，每项 0x240：
          +0x00 idx  +0x04 flags
          +0x10 offset(u64)  +0x18 size(u64)
          +0x20 type[0x100]  +0x120 name[0x100]
  header[0x50] .. +0x58  extra 段
  之后各 item payload 紧接排列，按 4 字节对齐
  VERIFY 条目内容 = "sha1sum <40 位十六进制>\n"（48 字节）
"""
import argparse
import gzip
import hashlib
import os
import struct
import sys
import zlib

ENTRY = 0x240
TABLE = 0x280
SPARSE_MAGIC = 0xED26FF3A
CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
BLK = 4096


def s(buf):
    return buf.split(b"\0")[0].decode("latin1")


def align4(n):
    return (n + 3) & ~3


# ---------------------------------------------------------------- 读
def parse(data):
    crc, ver, magic, size32 = struct.unpack_from("<4I", data, 0)
    if magic != 0x27B51956:
        raise SystemExit("不是 AML v2 包：magic=0x%08x" % magic)
    table_end = struct.unpack_from("<I", data, 0x50)[0]
    extra_len = struct.unpack_from("<I", data, 0x58)[0]
    n = (table_end - TABLE) // ENTRY
    items = []
    for i in range(n):
        base = TABLE + i * ENTRY
        raw = data[base:base + ENTRY]
        idx, flags = struct.unpack_from("<2I", raw, 0)
        off, size = struct.unpack_from("<2Q", raw, 0x10)
        items.append({
            "idx": idx, "flags": flags, "off": off, "size": size,
            "type": s(raw[0x20:0x40]), "name": s(raw[0x120:0x140]),
            "raw": raw, "payload": data[off:off + size] if size else b"",
        })
    return {"crc": crc, "ver": ver, "magic": magic, "size32": size32,
            "table_end": table_end, "extra_len": extra_len, "n": n,
            "prefix": data[:TABLE],
            "extra": data[table_end:table_end + extra_len],
            "items": items, "total": len(data)}


def rebuild(doc, payloads=None):
    out = bytearray(doc["prefix"])
    table = bytearray()
    body = bytearray()
    cur = doc["table_end"] + doc["extra_len"]
    for e in doc["items"]:
        raw = bytearray(e["raw"])
        pay = payloads[e["idx"]] if payloads and e["idx"] in payloads else e["payload"]
        if pay:
            struct.pack_into("<Q", raw, 0x10, cur)
            struct.pack_into("<Q", raw, 0x18, len(pay))
            body += pay + b"\0" * (align4(len(pay)) - len(pay))
            cur += align4(len(pay))
        table += raw
    out += table
    out += doc["extra"]
    out += body
    return bytes(out)


def seal(buf):
    """填回 header 的两个字段：0x0c = 总长度，0x00 = ~crc32(buf[4:])。"""
    b = bytearray(buf)
    struct.pack_into("<I", b, 0x0C, len(b))
    struct.pack_into("<I", b, 0x00, 0)
    c = zlib.crc32(bytes(b[4:])) ^ 0xFFFFFFFF
    struct.pack_into("<I", b, 0x00, c)
    return bytes(b)


# ---------------------------------------------------------------- Amlogic sparse
def make_sparse(payload, blk=BLK, keep_fill=True, max_blks=None):
    """把裸分区镜像包成 Amlogic sparse（0xed26ff3a）。

    keep_fill=True 时全零块用 FILL chunk，体积小、烧录端照样写满；
    否则整段一个 RAW chunk，最简单、不会算错。
    """
    if len(payload) % blk:
        payload += b"\0" * (blk - len(payload) % blk)
    total_blks = len(payload) // blk
    if max_blks is not None and total_blks > max_blks:
        raise SystemExit("分区 %d 块 > 允许 %d 块" % (total_blks, max_blks))
    chunks = []
    zero = b"\0" * blk
    i = 0
    while i < total_blks:
        cur = payload[i * blk:(i + 1) * blk]
        if keep_fill and cur == zero:
            j = i + 1
            while j < total_blks and payload[j * blk:(j + 1) * blk] == zero:
                j += 1
            chunks.append((CHUNK_FILL, j - i, b"\0" * 4))
            i = j
        else:
            j = i + 1
            while j < total_blks and (not keep_fill or payload[j * blk:(j + 1) * blk] != zero):
                j += 1
            chunks.append((CHUNK_RAW, j - i, payload[i * blk:j * blk]))
            i = j
    hdr = struct.pack("<IHHHHIIII", SPARSE_MAGIC, 1, 0, 28, 12, blk,
                      total_blks, len(chunks), 0)
    out = bytearray(hdr)
    for typ, nblk, data in chunks:
        out += struct.pack("<HHII", typ, 0, nblk, 12 + len(data))
        out += data
    return bytes(out)


def sparse_info(data):
    magic, major, minor, fh, ch, blk, total_blks, chunks, csum = struct.unpack_from("<IHHHHIIII", data, 0)
    return {"magic": magic, "blk": blk, "total_blks": total_blks,
            "bytes": total_blks * blk, "chunks": chunks}


def sha1_verify_text(payload):
    # 真包是 48 字节整、"sha1sum " + 40 位十六进制，结尾没有换行。
    # 多一个 \n 会变成 49 字节：表自洽但烧录工具按 48 字节比对 sha1，校验就过不去。
    return ("sha1sum %s" % hashlib.sha1(payload).hexdigest()).encode()


# ---------------------------------------------------------------- 命令
def cmd_verify(args):
    data = gzip.open(args.pkg, "rb").read() if args.pkg.endswith(".gz") else open(args.pkg, "rb").read()
    doc = parse(data)
    out = rebuild(doc)
    ok = out == data
    print("文件 %s" % args.pkg)
    print("版本 %d  magic 0x%08x  条目 %d  extra %d  解压 %d"
          % (doc["ver"], doc["magic"], doc["n"], doc["extra_len"], doc["total"]))
    print("header 声明长度 %d  实际 %d  %s" % (doc["size32"], doc["total"],
                                             "一致" if doc["size32"] == doc["total"] else "不一致"))
    sealed = seal(rebuild(doc))
    print("crc 重算: 0x%08x vs 原 0x%08x  %s"
          % (struct.unpack_from("<I", sealed, 0)[0], doc["crc"],
             "一致" if sealed == data else "不一致"))
    print("原样重组: %s" % ("逐字节一致 ✅" if ok else "不一致 ❌"))
    if not ok:
        for i in range(min(len(out), len(data))):
            if out[i] != data[i]:
                print("  首个差异 @0x%x rebuild=%02x orig=%02x" % (i, out[i], data[i]))
                break
        return 1
    return 0


def cmd_list(args):
    data = gzip.open(args.pkg, "rb").read() if args.pkg.endswith(".gz") else open(args.pkg, "rb").read()
    doc = parse(data)
    for e in doc["items"]:
        extra = ""
        if e["type"] == "PARTITION" and e["payload"][:4] == struct.pack("<I", SPARSE_MAGIC):
            si = sparse_info(e["payload"])
            extra = " [sparse blk=%d 分区=%dMB chunks=%d]" % (
                si["blk"], si["bytes"] >> 20, si["chunks"])
        print("#%-2d %-9s %-12s off=0x%-9x size=%-10d sha1=%s%s"
              % (e["idx"], e["type"], e["name"], e["off"], e["size"],
                 hashlib.sha1(e["payload"]).hexdigest()[:12], extra))
    return 0


def cmd_pack(args):
    data = gzip.open(args.template, "rb").read() if args.template.endswith(".gz") else open(args.template, "rb").read()
    doc = parse(data)
    payloads = {}
    for e in doc["items"]:
        if e["type"] != "PARTITION":
            continue
        if e["name"] == "boot" and args.boot:
            raw = open(args.boot, "rb").read()
            payloads[e["idx"]] = make_sparse(raw)
            print("boot    : %d -> sparse %d 字节" % (len(raw), len(payloads[e["idx"]])))
        elif e["name"] == "rootfs" and args.rootfs:
            raw = open(args.rootfs, "rb").read()
            payloads[e["idx"]] = make_sparse(raw)
            print("rootfs  : %d -> sparse %d 字节" % (len(raw), len(payloads[e["idx"]])))

    # VERIFY 条目跟着对应 PARTITION 一起刷新
    for e in doc["items"]:
        if e["type"] != "VERIFY":
            continue
        target = next((x for x in doc["items"]
                       if x["type"] == "PARTITION" and x["name"] == e["name"]), None)
        if target is None:
            continue
        pay = payloads.get(target["idx"], target["payload"])
        payloads[e["idx"]] = sha1_verify_text(pay)
        print("verify %-10s -> %s" % (e["name"], payloads[e["idx"]].decode().strip()))

    out = seal(rebuild(doc, payloads))
    with open(args.out, "wb") as fh:
        fh.write(out)
    # 自检：写得对不对，再读一遍
    doc2 = parse(out)
    assert rebuild(doc2) == out, "写出来的包自己都读不回来"
    print("\n输出 %s  %d 字节 (%.1f MB)" % (args.out, len(out), len(out) / 1048576))
    for e in doc2["items"]:
        if e["payload"][:4] == struct.pack("<I", SPARSE_MAGIC):
            si = sparse_info(e["payload"])
            print("  %-10s %dMB sparse, sha1 %s" % (e["name"], si["bytes"] >> 20,
                                                    hashlib.sha1(e["payload"]).hexdigest()[:12]))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("verify")
    p.add_argument("pkg")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("list")
    p.add_argument("pkg")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("pack")
    p.add_argument("--template", required=True)
    p.add_argument("--boot")
    p.add_argument("--rootfs")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_pack)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
