#!/usr/bin/env python3
"""回归: 前 5 条基础程序记录的 stage 指针/大小必须成对。

生成时 pt.bin 只重定位指针；找不到对应 blob 时指针写 0、大小字段留下，
会产生"有大小、没指针"的记录 —— 游戏能跑，但 REasy 等工具会拒读
（"<name> has incomplete vertex pointer/size"）。
"""
import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from material_toolkit.lib import mmtr_build as MB  # noqa: E402
from material_toolkit.lib import mmtr_nogen as NG  # noqa: E402
from material_toolkit.lib import material_pass as MP  # noqa: E402


def pairs(buf):
    """[(记录下标, 指针偏移, 指针, 大小)]，覆盖 5 条基础记录的全部 stage。"""
    out = []
    for i in range(MB.BASE_REC_N):
        o = MB.BASE_REC_LO + i * MB.BASE_REC_SIZE
        for po, so in MB.BASE_STAGE_FIELDS:
            ptr = struct.unpack_from("<Q", buf, o + po)[0]
            size = struct.unpack_from("<I", buf, o + so)[0]
            out.append((i, po, ptr, size))
    return out


def assert_paired(buf, where):
    for i, po, ptr, size in pairs(buf):
        assert (ptr == 0) == (size == 0), (where, i, hex(po), hex(ptr), hex(size))


def w64(buf, off, v):
    struct.pack_into("<Q", buf, off, v)


def w32(buf, off, v):
    struct.pack_into("<I", buf, off, v)


# ---- 1) 合成缓冲: 只修不成对的，成对的原样保留 ----
buf = bytearray(MB.BASE_REC_LO + MB.BASE_REC_N * MB.BASE_REC_SIZE)
# 记录 0: 顶点成对(应保留)
o0 = MB.BASE_REC_LO + 0 * MB.BASE_REC_SIZE
w64(buf, o0 + 0x08, 0x1000)
w64(buf, o0 + 0x10, 0x1000)
w32(buf, o0 + 0xB8, 0x100)
w32(buf, o0 + 0xBC, 0x100)
# 记录 1: 全 0(应保留)
# 记录 2: 有大小没指针(应清零)
o2 = MB.BASE_REC_LO + 2 * MB.BASE_REC_SIZE
w32(buf, o2 + 0xB8, 0x40)
w32(buf, o2 + 0xBC, 0x40)
# 记录 3: 像素指针有、大小 0(应成对清零)
o3 = MB.BASE_REC_LO + 3 * MB.BASE_REC_SIZE
w64(buf, o3 + 0x30, 0x2000)
# 记录 4: 顶点两份指针只写了一份(应成对清零)
o4 = MB.BASE_REC_LO + 4 * MB.BASE_REC_SIZE
w64(buf, o4 + 0x08, 0x3000)
w32(buf, o4 + 0xB8, 0x50)
w32(buf, o4 + 0xBC, 0x50)

fixed_buf, fixed = MB.normalize_base_records(bytes(buf))
assert_paired(fixed_buf, "synthetic")
assert (0, "vertex") not in fixed, fixed
assert (2, "vertex") in fixed, fixed
assert (3, "stage@0x30") in fixed, fixed
assert (4, "vertex") in fixed, fixed
# 成对的那条没被动
assert struct.unpack_from("<Q", fixed_buf, o0 + 0x08)[0] == 0x1000
assert struct.unpack_from("<I", fixed_buf, o0 + 0xBC)[0] == 0x100
# 记录 2/3/4 都被清成 0
assert struct.unpack_from("<I", fixed_buf, o2 + 0xBC)[0] == 0
assert struct.unpack_from("<Q", fixed_buf, o3 + 0x30)[0] == 0
assert struct.unpack_from("<Q", fixed_buf, o4 + 0x08)[0] == 0
assert struct.unpack_from("<I", fixed_buf, o4 + 0xBC)[0] == 0

# ---- 2) 真实生成: 默认材质的所有基础记录也必须成对 ----
data, rep = NG.build(MP.default_material("deferred_std"), "Deferred", "deferred_std")
assert data[:4] == b"SDF\0", data[:4]
assert isinstance(rep.get("base_fixed"), list), rep.get("base_fixed")
assert_paired(data, "default build")
print("base_fixed (default build):", rep["base_fixed"])

# ---- 3) DX11 CreateInputLayout 不变量(v0.1.7 崩溃回归) ----
#   基础记录若带 InputLayout 元素表指针(+0x40), 就必须带 VS(+0x08/+0x10 + 大小),
#   否则 DX11 下 CreateInputLayout 拿到空字节码 → E_INVALIDARG → 游戏崩溃。
#   4 个 272 条区块(引擎按设备能力位选 1 份用)都要满足, 且 4 份逐字节一致。
BLK = 272 * 264
blocks = [data[0x10 + b * BLK: 0x10 + (b + 1) * BLK] for b in range(4)]
assert all(blk == blocks[0] for blk in blocks), "4 个区块不一致"
for b in range(4):
    for i in range(MB.BASE_REC_N):
        o = 0x10 + b * BLK + i * MB.BASE_REC_SIZE
        il = struct.unpack_from("<I", data, o + 0x40)[0]
        vp = struct.unpack_from("<Q", data, o + 0x08)[0]
        vs = struct.unpack_from("<I", data, o + 0xB8)[0]
        if il:
            assert vp and vs, ("有 InputLayout 却没有 VS", b, i, hex(il))
print("base_filled (default build):", rep.get("base_filled"))

# ---- 4) 与真实 donor 对照: 基础记录"非零字段集合"不得少于原版(有 donor 才跑) ----
DONOR = (r"E:\Project\Other\Mod\REEngine\DMC\DMC5\Unpack\natives\x64"
         r"\mastermaterial\master\character_default.mmtr.1808168797")
if os.path.isfile(DONOR):
    don = open(DONOR, "rb").read()

    def nz(buf, i):
        o = 0x10 + i * MB.BASE_REC_SIZE
        return {k * 4 for k in range(MB.BASE_REC_SIZE // 4)
                if struct.unpack_from("<I", buf, o + k * 4)[0]}
    for i in range(MB.BASE_REC_N):
        miss = nz(don, i) - nz(data, i)
        assert not miss, ("基础记录缺少原版有值的字段", i, sorted(hex(m) for m in miss))
    print("donor 对照: 5 条基础记录字段齐全")
else:
    print("(跳过 donor 对照: 本机没有", DONOR, ")")

print("PASS test_mmtr_base_records: 指针/大小成对(合成 + 真实生成)")
