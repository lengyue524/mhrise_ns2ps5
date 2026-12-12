#!/usr/bin/env python3
"""MHRise NS (Switch) -> PS5 存档转换工具 (Windows, 纯标准库, 无需 pip 安装)。

管线 (与实测可进入游戏的版本逐字节一致, 已对 CoolMoon / Sakura 曙光版 / Sakura 基础版验证):
  1. 系统档: 槽位摘要对齐 (把 NS 占用猎人的摘要换到目标槽) + V4 模板合并;
  2. 猎人档: 模板形状对齐合并 (短数组按模板长度补齐, 类哈希不一致时强制按模板字段合并);
  3. 物品箱条目 [6] 清理: 未被证明能在 PS5 加载的物品编号改为名槽哨兵, 第二字段清零
     (可用 --no-filter 关闭; 已证明编号见 proven_item_ids.json);
  4. 按 PS5 容器打包 (DSSS + MurmurHash3), 输出完整解密目录树 + core 两个 bin,
     用你原有的 PS5 工具按卷导入即可。

用法示例:
  python ns2ps5.py --ns-dir "J:\\PS5存档\\MHRise\\CoolMoon"
  python ns2ps5.py "J:\\...\\怪物猎人曙光 毕业存档\\MHR SB" --template "J:\\...\\PPSA08035_saves_dec\\PPSA08035" --out "J:\\out_sb"
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import shutil
import struct
import sys
import zlib
from dataclasses import dataclass, field as dc_field
from pathlib import Path

# ---------------- 常量 (与上游 mhrise-save-converter 及实测管线一致) ----------------
ARRAY_MARKER = 0xFFEEFFEE
FT_ARRAY, FT_STRING, FT_CLASS = -1, 0x0F, 0x11
BASE_OFFSET = 12  # DSSS 头长; 类流对齐原点
EF10_FIELD = 0xEF10B158  # 每类版本字段: 始终保留 PS5 模板值
PRESERVE_TOP_NATIVES = {0x85E904C1, 0x1322883A, 0x1F613294, 0xA81238C6, 0xE2A3EA98}
PRESERVE_FIELDS = {
    (0x0918A30E, 0xC85AF19A),
    (0xD41CBF69, 0xEA58BBFE),
    (0xD41CBF69, 0x4009B7E0),
    (0x44541321, 0x85EF5B34),
    (0x44541321, 0x9BBCA62B),
    (0x44541321, 0xCCE8505F),
    (0xAF6EA643, 0x0A960102),
    (0xAF6EA643, 0x07378F29),
    (0xAF6EA643, 0xCCE8505F),
    (0xAF6EA643, 0xF29D836B),
    (0xFDB8053D, 0xA291E6F1),
    (0x34C5D174, 0x94284F65),
    (0xDC892E15, 0x2A41BA2E),
    (0x5766F30B, 0xB385B976),
}
EMPTY_NAME = "(仮)名無し"
# 物品箱条目与 [6] 数组、元素字段 (清理用)
ITEMBOX_NATIVE = 0xE825861B
ITEMBOX_HOLDER_FIELD = 0x3E2DC92F
ITEMBOX_SUB6_FIELD = 0x22AB1EE8
ITEM_ID_FIELD = 0xAF485D0F
ITEM_G_FIELD = 0x55C4CD3C

REGISTERED: set[int] = set()
V4_REPLACEMENTS: list[str] = []
AL_REPLACEMENTS: list[str] = []


# ---------------- MurmurHash3 x86_32 (校验和) ----------------
def _rotl32(x: int, r: int) -> int:
    return ((x << r) | (x >> (32 - r))) & 0xFFFFFFFF


def murmur3_32(data: bytes, seed: int = 0xFFFFFFFF) -> int:
    length = len(data)
    h = seed & 0xFFFFFFFF
    c1 = 0xCC9E2D51
    c2 = 0x1B873593
    nblocks = length // 4
    for i in range(nblocks):
        k = struct.unpack_from("<I", data, i * 4)[0]
        k = (k * c1) & 0xFFFFFFFF
        k = _rotl32(k, 15)
        k = (k * c2) & 0xFFFFFFFF
        h ^= k
        h = _rotl32(h, 13)
        h = (h * 5 + 0xE6546B64) & 0xFFFFFFFF
    tail = data[nblocks * 4:]
    k = 0
    if len(tail) >= 3:
        k ^= tail[2] << 16
    if len(tail) >= 2:
        k ^= tail[1] << 8
    if len(tail) >= 1:
        k ^= tail[0]
        k = (k * c1) & 0xFFFFFFFF
        k = _rotl32(k, 15)
        k = (k * c2) & 0xFFFFFFFF
        h ^= k
    h ^= length
    h ^= h >> 16
    h = (h * 0x85EBCA6B) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 0xC2B2AE35) & 0xFFFFFFFF
    h ^= h >> 16
    return h & 0xFFFFFFFF


def checksum_ok(data: bytes) -> bool:
    stored = struct.unpack_from("<I", data, len(data) - 4)[0]
    return stored == murmur3_32(data[:-4], 0xFFFFFFFF)


# ---------------- 类流解析/编码 ----------------
class Reader:
    def __init__(self, data: bytes, alignment_offset: int):
        self.data = data
        self.off = 0
        self.align_off = alignment_offset

    def remaining(self):
        return len(self.data) - self.off

    def align(self, a: int):
        absolute = self.align_off + self.off
        aligned = ((absolute + a - 1) // a) * a
        self.off = aligned - self.align_off

    def align_sized(self, size: int):
        absolute = self.align_off + self.off
        aligned = (absolute + size - 1) & ~(size - 1)
        self.off = aligned - self.align_off

    def u32(self):
        v = struct.unpack_from("<I", self.data, self.off)[0]
        self.off += 4
        return v

    def i32(self):
        v = struct.unpack_from("<i", self.data, self.off)[0]
        self.off += 4
        return v

    def u16(self):
        v = struct.unpack_from("<H", self.data, self.off)[0]
        self.off += 2
        return v

    def peek_u32(self):
        if self.off + 4 > len(self.data):
            return None
        return struct.unpack_from("<I", self.data, self.off)[0]

    def bytes(self, n: int) -> bytes:
        v = self.data[self.off:self.off + n]
        if len(v) != n:
            raise EOFError(f"eof at {self.off:#x} need {n}")
        self.off += n
        return v


@dataclass
class Class:
    hash: int
    fields: list = dc_field(default_factory=list)


@dataclass
class NativeClass:
    native_hash: int
    cls: Class


@dataclass
class Field:
    hash: int
    field_type: int
    value: object


@dataclass
class Array:
    member_type: int
    member_size: int
    array_type: int
    class_hashes: list | None
    values: list


def read_sized(r: Reader, size: int) -> bytes:
    if size == 0:
        raise ValueError("zero sized")
    if size != 1:
        r.align_sized(size)
    return r.bytes(size)


def read_string(r: Reader) -> list[int]:
    r.align(4)
    n = r.u32()
    return [r.u16() for _ in range(n)]


def read_array(r: Reader) -> Array:
    r.align(4)
    member_type = r.i32()
    member_size = r.u32()
    length = r.u32()
    array_type = r.i32()
    if array_type not in (0, 1):
        raise ValueError(f"bad array_type {array_type}")
    class_hashes = None
    if array_type == 1 and r.peek_u32() == ARRAY_MARKER:
        r.u32()
        class_hashes = [r.u32() for _ in range(length)]
    values = []
    for _ in range(length):
        if array_type == 1:
            values.append(read_class(r))
        elif member_type == FT_ARRAY:
            values.append(read_array(r))
        elif member_type == FT_STRING:
            values.append(read_string(r))
        else:
            values.append(read_sized(r, member_size))
    r.align(4)
    return Array(member_type, member_size, array_type, class_hashes, values)


def read_class(r: Reader) -> Class:
    field_count = r.u32()
    chash = r.u32()
    fields = []
    for _ in range(field_count):
        fh = r.u32()
        ft = r.i32()
        if ft == FT_ARRAY:
            val = read_array(r)
        elif ft == FT_CLASS:
            val = read_class(r)
        elif ft == FT_STRING:
            val = read_string(r)
        else:
            r.align(4)
            size = r.u32()
            val = read_sized(r, size)
        r.align(4)
        fields.append(Field(fh, ft, val))
    return Class(chash, fields)


def parse_payload(data: bytes, alignment_offset: int = BASE_OFFSET) -> list[NativeClass]:
    r = Reader(data, alignment_offset)
    out: list[NativeClass] = []
    while r.remaining() > 0:
        if r.remaining() < 12 and all(b == 0 for b in data[r.off:]):
            break
        native = r.u32()
        out.append(NativeClass(native, read_class(r)))
    return out


class Writer:
    def __init__(self, alignment_offset: int):
        self.buf = bytearray()
        self.align_off = alignment_offset

    def align(self, a: int):
        absolute = self.align_off + len(self.buf)
        aligned = ((absolute + a - 1) // a) * a
        self.buf.extend(b"\x00" * (aligned - self.align_off - len(self.buf)))

    def align_sized(self, size: int):
        absolute = self.align_off + len(self.buf)
        aligned = (absolute + size - 1) & ~(size - 1)
        self.buf.extend(b"\x00" * (aligned - self.align_off - len(self.buf)))

    def u32(self, v):
        self.buf += struct.pack("<I", v & 0xFFFFFFFF)

    def i32(self, v):
        self.buf += struct.pack("<i", v)

    def u16(self, v):
        self.buf += struct.pack("<H", v)

    def bytes(self, b: bytes):
        self.buf += b


def write_sized(w: Writer, size: int, b: bytes):
    if size != 1:
        w.align_sized(size)
    w.bytes(b)


def write_string(w: Writer, units: list[int]):
    w.align(4)
    w.u32(len(units))
    for u in units:
        w.u16(u)


def write_array(w: Writer, arr: Array):
    w.align(4)
    w.i32(arr.member_type)
    w.u32(arr.member_size)
    w.u32(len(arr.values))
    w.i32(arr.array_type)
    if arr.class_hashes is not None:
        w.u32(ARRAY_MARKER)
        for h in arr.class_hashes:
            w.u32(h)
    for v in arr.values:
        if arr.array_type == 1:
            write_class(w, v)
        elif arr.member_type == FT_ARRAY:
            write_array(w, v)
        elif arr.member_type == FT_STRING:
            write_string(w, v)
        else:
            write_sized(w, arr.member_size, v)
    w.align(4)


def write_class(w: Writer, cls: Class):
    w.u32(len(cls.fields))
    w.u32(cls.hash)
    for f in cls.fields:
        write_field(w, f)


def write_field(w: Writer, f: Field):
    w.u32(f.hash)
    w.i32(f.field_type)
    if f.field_type == FT_ARRAY:
        write_array(w, f.value)
    elif f.field_type == FT_CLASS:
        write_class(w, f.value)
    elif f.field_type == FT_STRING:
        write_string(w, f.value)
    else:
        w.align(4)
        w.u32(len(f.value))
        write_sized(w, len(f.value), f.value)
    w.align(4)


def encode_payload(entries: list[NativeClass], alignment_offset: int = BASE_OFFSET) -> bytes:
    w = Writer(alignment_offset)
    for e in entries:
        w.u32(e.native_hash)
        write_class(w, e.cls)
    return bytes(w.buf)


# ---------------- DSSS 容器 ----------------
def align_up(v, a):
    return ((v + a - 1) // a) * a


def unpack_deflate_core(data: bytes) -> bytes:
    metadata_offset = align_up(12, 8)
    compressed_size = struct.unpack_from("<I", data, metadata_offset + 12)[0]
    decompressed_size = struct.unpack_from("<Q", data, metadata_offset + 16)[0]
    off = metadata_offset + 24
    payload = zlib.decompress(data[off:off + compressed_size], -zlib.MAX_WBITS)
    assert len(payload) == decompressed_size
    return payload


def ps5_payload_of(data: bytes) -> bytes:
    assert data[:4] == b"DSSS" and struct.unpack_from("<I", data, 8)[0] == 0
    return data[12:-4]


def payload_of(path: Path) -> bytes:
    """NS 存档载荷: 先试 DEFLATE, 失败按明文 payload 取 (兼容 flags=8 与 flags=2 两种导出)。"""
    data = path.read_bytes()
    try:
        return unpack_deflate_core(data)
    except Exception:
        return ps5_payload_of(data)


def pack_ps5(payload: bytes) -> bytes:
    out = bytearray(b"DSSS")
    out += struct.pack("<II", 2, 0)
    out += payload
    out += b"\x00" * (align_up(len(out), 4) - len(out))
    out += struct.pack("<I", murmur3_32(bytes(out), 0xFFFFFFFF))
    return bytes(out)


def find_entry(entries, native: int) -> NativeClass | None:
    return next((e for e in entries if e.native_hash == native), None)


def get_field(cls: Class, fh: int) -> Field | None:
    return next((f for f in cls.fields if f.hash == fh), None)


def preserves_target(class_hash: int, field_hash: int) -> bool:
    if field_hash == EF10_FIELD:
        return True
    return (class_hash, field_hash) in PRESERVE_FIELDS


def collect_hashes(entries) -> set[int]:
    out: set[int] = set()

    def walk_class(cls):
        out.add(cls.hash)
        for f in cls.fields:
            walk_value(f.value)

    def walk_value(v):
        if isinstance(v, Class):
            walk_class(v)
        elif isinstance(v, Array):
            for e in v.values:
                walk_value(e)

    for e in entries:
        walk_class(e.cls)
    return out


# ---------------- V4 合并 (系统档用) ----------------
def merge_class_v4(src, tgt, path):
    if src.hash == 0 and tgt.hash != 0:
        return copy.deepcopy(tgt)
    if src.hash != tgt.hash or src.hash == 0:
        if tgt.hash == 0 and src.hash != 0 and src.hash not in REGISTERED:
            V4_REPLACEMENTS.append(f"{path}: class {src.hash:08x} (foreign) -> template class0")
            return copy.deepcopy(tgt)
        return copy.deepcopy(src)
    out = []
    for tf in tgt.fields:
        if preserves_target(tgt.hash, tf.hash):
            out.append(copy.deepcopy(tf))
            continue
        sf = next((x for x in src.fields if x.hash == tf.hash and x.field_type == tf.field_type), None)
        if sf is None:
            out.append(copy.deepcopy(tf))
        else:
            out.append(Field(tf.hash, tf.field_type, merge_value_v4(sf.value, tf.value, path + (tf.hash,))))
    return Class(tgt.hash, out)


def merge_value_v4(src, tgt, path):
    if isinstance(src, Class) and isinstance(tgt, Class):
        return merge_class_v4(src, tgt, path)
    if isinstance(src, Array) and isinstance(tgt, Array):
        return merge_array_v4(src, tgt, path)
    return copy.deepcopy(src)


def merge_array_v4(src: Array, tgt: Array, path):
    if src.member_type != tgt.member_type or src.array_type != tgt.array_type:
        return copy.deepcopy(tgt)
    values = []
    for i, sv in enumerate(src.values):
        if isinstance(sv, Class):
            tc = None
            if i < len(tgt.values) and isinstance(tgt.values[i], Class) and tgt.values[i].hash == sv.hash:
                tc = tgt.values[i]
            else:
                tc = next((x for x in tgt.values if isinstance(x, Class) and x.hash == sv.hash), None)
            if tc is not None:
                values.append(merge_class_v4(sv, tc, path + (i,)))
            elif sv.hash not in REGISTERED and i < len(tgt.values):
                V4_REPLACEMENTS.append(f"{path}[{i}]: class {sv.hash:08x} (foreign) -> template elem")
                values.append(copy.deepcopy(tgt.values[i]))
            else:
                values.append(copy.deepcopy(sv))
        else:
            values.append(copy.deepcopy(sv))
    return Array(src.member_type, src.member_size, src.array_type, copy.deepcopy(src.class_hashes), values)


def merge_top_v4(source, target):
    out = []
    for te in target:
        if te.native_hash in PRESERVE_TOP_NATIVES:
            out.append(copy.deepcopy(te))
            continue
        se = next((x for x in source if x.native_hash == te.native_hash and x.cls.hash == te.cls.hash), None)
        if se is None:
            out.append(copy.deepcopy(te))
        else:
            out.append(NativeClass(te.native_hash, merge_class_v4(se.cls, te.cls, (te.native_hash,))))
    return out


# ---------------- 模板形状对齐合并 (猎人档用) ----------------
def merge_class_al(src, tgt, path):
    if src.hash == 0 and tgt.hash != 0:
        return copy.deepcopy(tgt)
    if tgt.hash == 0 and src.hash != 0:
        if src.hash not in REGISTERED:
            AL_REPLACEMENTS.append(f"{path}: foreign class {src.hash:08x} -> template class0")
            return copy.deepcopy(tgt)
        return copy.deepcopy(src)
    out = []
    for tf in tgt.fields:
        if preserves_target(tgt.hash, tf.hash):
            out.append(copy.deepcopy(tf))
            continue
        sf = next((x for x in src.fields if x.hash == tf.hash), None)
        if sf is None:
            out.append(copy.deepcopy(tf))
        else:
            out.append(Field(tf.hash, tf.field_type, merge_value_al(sf.value, tf.value, path + (tf.hash,))))
    return Class(tgt.hash, out)


def merge_value_al(src, tgt, path):
    if isinstance(src, Class) and isinstance(tgt, Class):
        return merge_class_al(src, tgt, path)
    if isinstance(src, Array) and isinstance(tgt, Array):
        return merge_array_al(src, tgt, path)
    return copy.deepcopy(src)


def merge_array_al(src: Array, tgt: Array, path):
    if src.member_type != tgt.member_type or src.array_type != tgt.array_type:
        return copy.deepcopy(tgt)
    values = []
    n = max(len(src.values), len(tgt.values))
    for i in range(n):
        if i >= len(src.values):
            values.append(copy.deepcopy(tgt.values[i]))
            continue
        sv = src.values[i]
        if isinstance(sv, Class):
            tc = None
            if i < len(tgt.values) and isinstance(tgt.values[i], Class) and tgt.values[i].hash == sv.hash:
                tc = tgt.values[i]
            else:
                tc = next((x for x in tgt.values if isinstance(x, Class) and x.hash == sv.hash), None)
            if tc is not None:
                values.append(merge_class_al(sv, tc, path + (i,)))
            elif sv.hash not in REGISTERED and i < len(tgt.values):
                AL_REPLACEMENTS.append(f"{path}[{i}]: foreign class {sv.hash:08x} -> template elem")
                values.append(copy.deepcopy(tgt.values[i]))
            elif sv.hash not in REGISTERED:
                values.append(Class(0, []))
            else:
                values.append(copy.deepcopy(sv))
        else:
            values.append(copy.deepcopy(sv))
    return Array(src.member_type, src.member_size, src.array_type, copy.deepcopy(src.class_hashes), values)


def merge_top_al(source, target):
    out = []
    for te in target:
        if te.native_hash in PRESERVE_TOP_NATIVES:
            out.append(copy.deepcopy(te))
            continue
        se = next((x for x in source if x.native_hash == te.native_hash), None)
        if se is None:
            out.append(copy.deepcopy(te))
        else:
            out.append(NativeClass(te.native_hash, merge_class_al(se.cls, te.cls, (te.native_hash,))))
    return out


# ---------------- 摘要/槽位与物品箱清理 ----------------
def summary_names(entries) -> list[str]:
    e = find_entry(entries, 0x0B19F75B)
    if e is None:
        return ["<no 0b19f75b>"]
    arr = get_field(e.cls, 0x01B05969).value
    out = []
    for elem in arr.values:
        f = get_field(elem, 0xF79F3AF6)
        out.append("".join(chr(u) for u in f.value).strip("\x00") if f and isinstance(f.value, list) else "?")
    return out


def filter_itembox(entries, proven: set[int]) -> tuple[int, int]:
    """[6] 中未证明编号 -> 哨兵 (-1); 所有元素第二字段清零。返回 (保留实物数, 剔除数)。"""
    e = find_entry(entries, ITEMBOX_NATIVE)
    if e is None:
        return (0, 0)
    holder_f = get_field(e.cls, ITEMBOX_HOLDER_FIELD)
    if holder_f is None or not isinstance(holder_f.value, Class):
        return (0, 0)
    arr_f = get_field(holder_f.value, ITEMBOX_SUB6_FIELD)
    if arr_f is None or not isinstance(arr_f.value, Array):
        return (0, 0)
    kept = dropped = 0
    for el in arr_f.value.values:
        if not isinstance(el, Class):
            continue
        fid = get_field(el, ITEM_ID_FIELD)
        fg = get_field(el, ITEM_G_FIELD)
        if fid is not None and isinstance(fid.value, bytes) and len(fid.value) >= 4:
            v = struct.unpack("<i", fid.value)[0]
            if v != -1:
                if v in proven:
                    kept += 1
                else:
                    fid.value = struct.pack("<i", -1)
                    dropped += 1
        if fg is not None and isinstance(fg.value, bytes):
            fg.value = struct.pack("<i", 0)
    return (kept, dropped)


# ---------------- 路径发现 ----------------
def normalize_template(p: Path) -> Path:
    if any(p.glob("sdimg_SAVESERVICE-*")):
        return p
    inner = p / "PPSA08035"
    if inner.is_dir():
        return inner
    return p


def find_volume(root: Path, pattern: str) -> Path | None:
    hits = sorted(d for d in root.glob(pattern) if d.is_dir())
    return hits[0] if hits else None


def find_ns_hunter(ns_dir: Path, ns_slot: int | None, ns_hunter: str | None) -> tuple[Path, int]:
    if ns_hunter:
        p = Path(ns_hunter)
        m = re.search(r"data00(\d)Slot\.bin$", p.name)
        return p, int(m.group(1)) if m else (ns_slot or 1)
    if ns_slot is not None:
        return ns_dir / f"data00{ns_slot}Slot.bin", ns_slot
    cands = []
    for p in sorted(ns_dir.glob("data00*Slot.bin")):
        m = re.fullmatch(r"data00(\d)Slot\.bin", p.name)
        if m:
            cands.append((p, int(m.group(1))))
    if not cands:
        raise SystemExit(f"错误: 在 {ns_dir} 找不到猎人档 data00<n>Slot.bin")
    if len(cands) > 1:
        print("提示: 目录中有多个猎人档, 默认取第一个:", [c[0].name for c in cands], "可用 --ns-slot 指定")
    return cands[0]


DEFAULT_TEMPLATE_CANDIDATES = [
    Path(r"J:\PS5存档\MHRise\PPSA08035_saves_dec\PPSA08035"),
    Path("PPSA08035_saves_dec") / "PPSA08035",
    Path("PPSA08035"),
]


def resolve_template(arg: str | None) -> Path:
    if arg:
        return normalize_template(Path(arg))
    for c in DEFAULT_TEMPLATE_CANDIDATES:
        if c.is_dir():
            return normalize_template(c)
    raise SystemExit("错误: 找不到 PS5 解密模板目录, 请用 --template 指定 (含 sdimg_SAVESERVICE-* 卷的 PPSA08035 解密目录)")


# ---------------- 主转换 ----------------
def convert(ns_dir: Path, template_dir: Path, out_root: Path, target_slot: int,
            ns_slot: int | None, ns_hunter: str | None, use_filter: bool, proven_ids: set[int]) -> None:
    template_dir = normalize_template(template_dir)
    sys_vol = find_volume(template_dir, "*LINE-0--1*")
    hun_vol = find_volume(template_dir, f"*LINE-0-{target_slot}Slot*")
    if sys_vol is None or hun_vol is None:
        raise SystemExit(f"错误: 模板目录 {template_dir} 中找不到系统卷 (LINE-0--1) 或目标猎人卷 (LINE-0-{target_slot}Slot)")
    tpl_sys_path = sys_vol / "data00-1.bin"
    tpl_hun_path = hun_vol / f"data00{target_slot}Slot.bin"
    if not tpl_hun_path.exists():
        hits = sorted(hun_vol.glob("data00*Slot.bin"))
        if hits:
            tpl_hun_path = hits[0]
    ns_sys_path = ns_dir / "data00-1.bin"
    ns_hun_path, detected_slot = find_ns_hunter(ns_dir, ns_slot, ns_hunter)
    print(f"模板系统档: {tpl_sys_path}")
    print(f"模板猎人档: {tpl_hun_path} (目标槽 {target_slot})")
    print(f"NS 系统档:  {ns_sys_path}")
    print(f"NS 猎人档:  {ns_hun_path} (源槽 {detected_slot})")

    ps_sys = parse_payload(ps5_payload_of(tpl_sys_path.read_bytes()))
    ps_hun = parse_payload(ps5_payload_of(tpl_hun_path.read_bytes()))
    REGISTERED.clear()
    REGISTERED.update(collect_hashes(ps_hun) | collect_hashes(ps_sys))

    src_sys = parse_payload(payload_of(ns_sys_path))
    src_hun = parse_payload(payload_of(ns_hun_path))

    # 系统档: 摘要槽位对齐到目标槽
    names = summary_names(src_sys)
    print("NS 系统摘要:", names)
    occ = next((i for i, n in enumerate(names) if n != EMPTY_NAME), None)
    target_idx = target_slot - 1
    if occ is not None and occ != target_idx:
        e = find_entry(src_sys, 0x0B19F75B)
        arr = get_field(e.cls, 0x01B05969).value
        arr.values[target_idx], arr.values[occ] = arr.values[occ], arr.values[target_idx]
        print(f"摘要已交换: 索引 {occ} -> {target_idx}; 现在:", summary_names(src_sys))
    V4_REPLACEMENTS.clear()
    merged_sys = merge_top_v4(src_sys, ps_sys)
    print("合并后系统摘要:", summary_names(merged_sys), "sys 外来类替换:", len(V4_REPLACEMENTS))
    assert len(merged_sys) == len(ps_sys)
    sys_packed = pack_ps5(encode_payload(merged_sys))
    assert checksum_ok(sys_packed) and parse_payload(sys_packed[12:-4]) == merged_sys, "系统档自检失败"
    print(f"系统档: size={len(sys_packed)} sha256={hashlib.sha256(sys_packed).hexdigest()}")

    # 猎人档: 对齐合并 + 物品箱清理
    AL_REPLACEMENTS.clear()
    merged_hun = merge_top_al(src_hun, ps_hun)
    print("猎人外来类替换:", len(AL_REPLACEMENTS))
    if use_filter:
        kept, dropped = filter_itembox(merged_hun, proven_ids)
        print(f"物品箱清理: 保留实物 {kept} 个, 剔除未证明编号 {dropped} 个")
    assert len(merged_hun) == len(ps_hun)
    hun_packed = pack_ps5(encode_payload(merged_hun))
    assert checksum_ok(hun_packed) and parse_payload(hun_packed[12:-4]) == merged_hun, "猎人档自检失败"
    foreign = collect_hashes(merged_hun) - REGISTERED - {0}
    print(f"猎人档: size={len(hun_packed)} sha256={hashlib.sha256(hun_packed).hexdigest()} foreign={foreign or 'none'}")

    # 输出
    out_root = out_root.resolve()
    if out_root in (ns_dir.resolve(), template_dir.resolve()):
        raise SystemExit("错误: 输出目录不能与源目录相同")
    if out_root.exists():
        shutil.rmtree(out_root)
    dec_out = out_root / "PPSA08035_dec" / "PPSA08035"
    shutil.copytree(template_dir, dec_out)
    (dec_out / sys_vol.name / "data00-1.bin").write_bytes(sys_packed)
    (dec_out / hun_vol.name / tpl_hun_path.name).write_bytes(hun_packed)
    core = out_root / "core"
    core.mkdir(parents=True)
    (core / "data00-1.bin").write_bytes(sys_packed)
    (core / tpl_hun_path.name).write_bytes(hun_packed)
    print(f"完成: {out_root}")
    print("core/ 下是两个核心 bin; PPSA08035_dec/ 是完整解密目录树, 用你的 PS5 工具按卷导入 (先备份现有 PS5 存档)。相册卷保持模板原样。")


def main() -> None:
    ap = argparse.ArgumentParser(description="MHRise NS 存档 -> PS5 存档转换")
    ap.add_argument("ns_dir_pos", nargs="?", help="NS 存档导出目录 (含 data00-1.bin 与 data00<n>Slot.bin)")
    ap.add_argument("--ns-dir", dest="ns_dir", default=None, help="NS 存档导出目录 (与位置参数二选一)")
    ap.add_argument("--template", default=None, help="PS5 解密模板目录 (PPSA08035 解密树); 缺省自动查找")
    ap.add_argument("--out", default=None, help="输出目录; 缺省为 NS 目录同级 <目录名>_ps5")
    ap.add_argument("--ns-slot", type=int, default=None, help="NS 猎人槽位 1/2/3 (缺省自动探测)")
    ap.add_argument("--ns-hunter", default=None, help="直接指定 NS 猎人档文件路径 (优先于 --ns-slot)")
    ap.add_argument("--target-slot", type=int, default=1, help="PS5 目标猎人槽 (缺省 1)")
    ap.add_argument("--no-filter", action="store_true", help="关闭物品箱未证明编号清理 (不推荐: 可能进游戏崩溃)")
    ap.add_argument("--proven-ids", default=None, help="已证明编号 JSON 路径 (缺省为脚本同目录 proven_item_ids.json)")
    args = ap.parse_args()

    ns_dir_s = args.ns_dir or args.ns_dir_pos
    if not ns_dir_s:
        ap.error("需要 NS 存档目录: 位置参数或 --ns-dir")
    ns_dir = Path(ns_dir_s)
    if not ns_dir.is_dir():
        raise SystemExit(f"错误: NS 目录不存在: {ns_dir}")
    out_root = Path(args.out) if args.out else ns_dir.with_name(ns_dir.name + "_ps5")
    template_dir = resolve_template(args.template)

    proven: set[int] = set()
    if not args.no_filter:
        pfile = Path(args.proven_ids) if args.proven_ids else Path(__file__).resolve().parent / "proven_item_ids.json"
        if not pfile.exists():
            raise SystemExit(f"错误: 找不到已证明编号表 {pfile}, 可用 --no-filter 关闭清理或用 --proven-ids 指定")
        proven = set(json.loads(pfile.read_text(encoding="utf-8"))["ids"])
        print(f"已证明编号: {len(proven)} 个 ({pfile})")

    convert(ns_dir, template_dir, out_root, args.target_slot, args.ns_slot, args.ns_hunter,
            use_filter=not args.no_filter, proven_ids=proven)


if __name__ == "__main__":
    main()
