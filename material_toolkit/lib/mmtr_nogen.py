#!/usr/bin/env python3
"""无 donor 构建: 预设(骨架/记录模式/标准银行/desc/PT) + 我们的 PS -> mmtr(v0x01100004)。

不依赖任何 master 文件(版本级常量见 presets/v01100004/, 由 scripts/gen_presets.py 抽取)。
- 程序: 标准槽从"银行"取, 目标主 pass 的材质 PS 用我们编译的(zero-declaration 模板);
- 尾段: pool/cbuffer/param/string **由 RDEF 派生**; desc 用预设**原样**(整段移植; 靠计数取 VS 前缀);
- 记录: 程序指针/大小/计数(binding)/名字/各 desc·表指针 按预设相对偏移写。
已知 v1 简化: GAP(0x540/0x548=槽0 VS, 已写); PT 已按预设重定位。
程序字节码大小字段: PS=+0x9C, VS=+0x88/+0x8C, CS=**+0xA0**(HS/DS/GS=+0x90/+0x94/+0x98, DMC5 标准 master 全 0)。
"""
import hashlib
import json
import os
import re
import struct

try:
    from . import mmtr_blobs as B
    from . import mmtr_presets as P
    from . import material_pass as MP
    from . import material_gen as MG
    from . import material_inputs_model as MIM
    from . import rdef as R
    from . import mmtr_tail as T
    from . import vs_gen as VG
    from .mmtr_build import (SKELETON_HI, REC_LO, REC_SIZE, normalize_base_records,
                             BASE_STAGE_FIELDS)
    from .hashes import ascii_hash
except ImportError:  # 允许脚本直接 import
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mmtr_blobs as B
    import mmtr_presets as P
    import material_pass as MP
    import material_gen as MG
    import material_inputs_model as MIM
    import rdef as R
    import mmtr_tail as T
    import vs_gen as VG
    from mmtr_build import (SKELETON_HI, REC_LO, REC_SIZE, normalize_base_records,
                            BASE_STAGE_FIELDS)
    from hashes import ascii_hash

_UAV_TYPES = (4, 6, 8, 9, 10, 11)   # 不含 7(BYTEADDRESS=SRV)

# 标准 VS 自生结果缓存: 银行键 -> (kind, dxbc); kind ∈ {"gen","bank","none"}。
# 自生需编译 HLSL(较慢) ⇒ 按键全局缓存, 同一键在多槽/多次构建间复用。
_vs_cache = {}
_vs_fail = {}          # (key, hook_h, upg, full, vo_kind) -> 失败原因(生成失败回退银行时记录)

# 引擎 post 表区: InputLayout 元素表等(PT 指针指向此处); 记录栅格尾部与其交叠。
POST_LO = 0x46210


def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def _uav_order(blob):
    """RDEF 里 UAV(type∈UAV 集) 的名字, 按数组序。"""
    if not blob:
        return []
    info = R.rdef_bind_info(blob) or []
    return [nm for nm, t, _bp, _d, _r in info if t in _UAV_TYPES]


def _variant_name(r):
    return (r.get("prefix") or "") + r["tech"]


# 极简"深度/阴影态 PS"(对齐原版 env_sea#5: `ps_5_0/dcl_globalFlags/ret`, 仅 SV_POSITION
# 输入, RDEF 零绑定)。用途: depth/cutout 族槽(`ps_kind==cutout_ps`)不再用银行的"带
# alpha/dissolve"深度 PS, 而用此极简 PS ⇒ 记录/池/计数/desc 由 `derive_group(VS, 此 PS)`
# 自动派生成"VS-only"干净形态(ATOS/UserMaterial/环境参数不再出现)。
# 依据: 自编译产物与 env_sea#5 逐字节同构(408B, 同反汇编/同签名); 实测产物渲染/穿模不崩。
_MIN_DEPTH_PS_SRC = "void main(in float4 p : SV_POSITION) {}\n"
_min_depth_ps = None


def minimal_depth_ps():
    """返回极简深度 PS 的 DXBC 字节(首次编译后缓存)。"""
    global _min_depth_ps
    if _min_depth_ps is None:
        ps, err = B.compile_hlsl(_MIN_DEPTH_PS_SRC, "main", "ps_5_0",
                                 name="mindepth.hlsl")
        if err:
            raise ValueError("极简深度 PS 编译失败:\n%s" % err)
        _min_depth_ps = ps
    return _min_depth_ps


# 深度族"带效果"自生: 材质源含 `MaterialDepth` 钩子时, 用 deferred_depth 模板 + 钩子编译
# (RDEF 绑定由钩子引用决定 ⇒ 记录绑定自动回归 ATOS/UserMaterial 等)。缺省(无钩子)走极简 PS。
_DEPTH_HOOK_RE = re.compile(r"\bvoid\s+MaterialDepth\s*\(")


def has_depth_hook(material_src):
    """材质源是否定义了深度族钩子 `MaterialDepth`。"""
    return bool(_DEPTH_HOOK_RE.search(material_src or ""))


def depth_hook_ps(material_src, iface, minput=None, presets=None):
    """编译深度族 PS(deferred_depth 模板 + MaterialDepth 函数)。

    效果的资源绑定由钩子自身的引用决定; 插值声明由 `material_pass.build_source`
    按 passes.json + 本 pass 预设注入(uv0 条件化 / Phase 3 材质族)。
    minput: `{def, build}`(DepthInput 由本 pass 预设生成); None 时按 `presets` 自动生成。
    """
    if minput is None:
        from . import semantic_inputs as SI
        _p = [n for n in (presets or [])
              if n not in SI.unsupported_in_stage(presets or [], "depth")]
        _d = SI.resolve(_p, set(), stage="depth", struct_name="DepthInput", recv="di")
        minput = {"def": _d["def"], "build": _d["build"]}
    ps, err = MP.compile_shading(material_src, "deferred_depth", iface=iface,
                                 keepalive="", minput=minput, presets=presets)
    if err:
        raise ValueError("深度钩子 PS 编译失败:\n%s" % err)
    return ps


def _hlsl_fn_span(src, name):
    """定位 `TYPE NAME(...) {...}` 的 [start, end); 无则 None(简单大括号计数)。

    TYPE 不限 `void`(如 VS 钩子 `float3 MaterialVertex(...)`); 限定在**行首**(定义),
    避免误匹配调用(`= NAME(` / `return NAME(`)。
    """
    m = re.search(r"^[ \t]*[A-Za-z_]\w*\s+%s\s*\(" % re.escape(name), src or "",
                  re.MULTILINE)
    if not m:
        return None
    i = src.index("{", m.start())
    d = 0
    for j in range(i, len(src)):
        c = src[j]
        if c == "{":
            d += 1
        elif c == "}":
            d -= 1
            if d == 0:
                return (m.start(), j + 1)
    return None


def _strip_hlsl_fn(src, name):
    """删除 src 中的某函数定义(保留其余: 辅助函数/声明)。未含该名时原样返回。"""
    sp = _hlsl_fn_span(src, name)
    return src if not sp else (src[:sp[0]] + src[sp[1]:])


def require_fn(material_src, name):
    """确保材质源定义了必需函数 `void name(...)`; 缺失即报错(每个 pass 都必须提供)。

    默认材质源已自带各 pass 的默认实现; 用户手删时在此报错(而非静默回退/默认填充)。
    """
    if _hlsl_fn_span(material_src or "", name) is None:
        raise ValueError("材质源缺少必需函数 `void %s(...)`: 每个 pass 都必须提供其函数"
                         % name)


# 材质源**只允许**这三个函数(MaterialMain/MaterialDepth/MaterialVertex)。
# 额外的用户函数一律拒绝 —— 因为编译某一 pass 时会保留其它函数, 它们可能引用别的 pass 的
# 类型/资源 ⇒ 造成 pass 间“串味”。暂不支持用户自定义辅助函数(之后若需要, 须带“按 pass 归属”
# 另行设计)。匹配形如 `TYPE NAME(...) {` 的函数定义(行首; 行内 `//` 注释天然不匹配)。
_ALLOWED_FUNCS = ("MaterialMain", "MaterialDepth", "MaterialVertex")

# 控制关键字: `else if (...) {` 也会满足 `TYPE NAME(...) {` 的形，必须排除。
# （控制语句不是函数定义; HLSL 本身完全支持 `else if`。）
_CTRL_KEYWORDS = frozenset((
    "if", "else", "for", "while", "do", "switch", "case", "default",
    "return", "break", "continue", "discard", "typedef", "struct", "cbuffer"))

_FUNC_DEF_RE = re.compile(
    r"(?m)^\s*([A-Za-z_][\w<>]*)\s+([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{")


def enforce_functions(material_src, allowed=_ALLOWED_FUNCS):
    """材质源不得定义除 `allowed` 外的函数; 否则报错(保证三 pass 完全独立)。"""
    extra = []
    for m in _FUNC_DEF_RE.finditer(material_src or ""):
        ret, nm = m.group(1), m.group(2)
        # `else if (...) {` / `do {` 等控制结构: 不是函数定义
        if ret in _CTRL_KEYWORDS or nm in _CTRL_KEYWORDS:
            continue
        if nm not in allowed and nm not in extra:
            extra.append(nm)
    if extra:
        raise ValueError(
            "材质源出现不允许的函数: %s\n  仅允许 %s(用户自定义辅助函数暂不支持, "
            "以免某 pass 编译时保留其它函数导致串味)。" % (", ".join(extra), "/".join(allowed)))


def strip_line_map(src, name):
    """删除 `void name(...) {...}` 并返回 (新源, 行映射函数)。

    行映射: 新源第 L 行(1基) -> 原源行号(被删段之后的行整体上移, 映射时加回)。
    未含该函数时返回 (src, 恒等)。供 GUI 把编译错误行号映射回编辑器源码。
    """
    sp = _hlsl_fn_span(src, name)
    if not sp:
        return src, (lambda ln: ln)
    start_line = src.count("\n", 0, sp[0]) + 1
    end_line = src.count("\n", 0, sp[1]) + 1
    deleted = end_line - start_line
    stripped = src[:sp[0]] + src[sp[1]:]

    def _m(ln):
        return ln + deleted if ln >= start_line else ln

    return stripped, _m


def strip_line_map_multi(src, names):
    """连续删除多个函数, 并把行映射合成为“新源行 -> 原源行”。

    用于 PS 编译: 须同时剥掉其它 pass 的函数(`MaterialMain`/`MaterialDepth`/`MaterialVertex`)。
    """
    cur, maps = src, []
    for nm in names:
        cur, m = strip_line_map(cur, nm)
        maps.append(m)

    def _m(ln):
        for m in reversed(maps):
            ln = m(ln)
        return ln
    return cur, _m


def vs_hook_source(material_src):
    """材质源 -> VS 钩子源(剥掉两个 PS 函数 MaterialMain/MaterialDepth)。"""
    return _strip_hlsl_fn(_strip_hlsl_fn(material_src, "MaterialMain"), "MaterialDepth")


def extra_text(extra, pass_name):
    """某 pass 的“附加内容”文本(拼在材质源之前; 规范化: 去尾空行 + 后接空行); 空则 ""。

    附加内容 = 用户在该 pass 写的额外 HLSL(struct/typedef/helper 函数); 模板**不主动使用**,
    由用户在入口函数里调用; 可引用接口作用域内的引擎资源/参数/贴图。
    """
    s = ((extra or {}).get(pass_name) or "").rstrip("\n")
    return (s + "\n\n") if s else ""


def _load_bank():
    data = open(P.standard_path(), "rb").read()
    idx = json.load(open(P.standard_index_path(), encoding="utf-8"))
    return data, idx


def standard_variants():
    """distinct 标准 VS 变体 [(label, bank_key)]; 按 blob 内容去重(保序)。供 GUI 预览选择。"""
    data, idx = _load_bank()
    seen, out = set(), []
    for k in idx:
        if not k.startswith("standard_vs|"):
            continue
        e = idx[k]
        h = hashlib.md5(bytes(data[e[0]:e[0] + e[1]])).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        _, pre, tech = k.split("|", 2)
        out.append(("%s · %s" % (pre, tech) if pre else tech, k))
    return out


_d30_map_cache = None


def d30_map():
    """(prefix, family, world) -> 记录 d30(相对 desc 偏移)。由版本目录(records+银行 VS)派生。

    d30 = 记录 `+0x30` = **输入布局码**指针; 其码块随 (family, world) 变。
    "补输入"换族后, 该槽 d30 须重指到"目标 family+world"的码块 ⇒ 需本映射(取自同族 donor 槽)。
    """
    global _d30_map_cache
    if _d30_map_cache is None:
        data, idx = _load_bank()
        recs = json.load(open(P.records_path(), encoding="utf-8"))
        m = {}
        for r in recs:
            if not r.get("vs_kind") or not r.get("d30"):
                continue
            pre, tech = r.get("prefix") or "", r["tech"]
            e = idx.get("standard_vs|%s|%s" % (pre, tech))
            if not e:
                continue
            sp = VG.spec_from_blob(bytes(data[e[0]:e[0] + e[1]]))
            if not sp or not sp.get("family"):
                continue
            m.setdefault((pre, sp["family"], sp["world"]), r["d30"])
        _d30_map_cache = m
    return _d30_map_cache


def build_standard_vs(material_src, bank_key, inputs=None, extra=None, vo_kind="offset"):
    """组装+编译一个标准 VS 变体(注入 material_src 的顶点钩子)。-> (src, dxbc, err)。

    与 `build()` 的口径一致但**不模拟 `depth_full`**: 同一个 bank 键(prefix+tech)
    在多个槽里可以既是 `material_ps` 又是 `cutout_ps`, `pack` 选择无法由键唯一确定,
    而预览只关心“钩子是否被正确注入且能编译”。
    """
    data, idx = _load_bank()
    e = idx.get(bank_key)
    if not e:
        return "", None, "无此变体: %s" % bank_key
    ref = bytes(data[e[0]:e[0] + e[1]])
    spec = VG.spec_from_blob(ref)
    if not spec or not spec.get("family"):
        return "", None, "无法从银行 blob 反推 spec"
    from . import semantic_inputs as SI
    # “补输入”换族: 与 build() 同口径。reduced 族(深度/阴影/拾取)没有 NORMAL/TANGENT
    # 属性, 而顶点预设若引用它们(如 NormalWS/TangentWS)会报 invalid subscript ⇒
    # 预览/编译校验必须与真实构建用同一套换族, 否则会误报大量“编译失败”。
    # 触发条件也要一致: 顶点预设缺属性 **或** 深度族预设需插值(build 里两者都会 _upg)。
    _need = SI.presets_need_upgrade(MIM.presets(inputs, "vertex"))
    if not _need:
        _need = SI.presets_need_interp(MIM.presets(inputs, "depth"))
    if _need and spec["family"] in VG.FULLMAP:
        spec = dict(spec)
        spec["family"] = VG.FULLMAP[spec["family"]]
    _union = set(VG.union_resources()[0]) | set(VG.union_resources()[1])
    vs_in = SI.resolve(MIM.presets(inputs, "vertex"), _union, stage="vs",
                       struct_name="VertexInput", recv="vi")
    # 与 build() 同口径: 只在某 pass 可用的项被写进其它 pass 时, 直接报清楚的原因
    # (否则会退化成 HLSL“未定义标识符”, 难定位)。
    if vs_in.get("unsupported"):
        return "", None, "顶点预设依赖的值无法在 VS 供值: %s" % vs_in["unsupported"]
    vs_iface, _, _ = _vs_iface(inputs, vs_in)
    from . import custom_functions as CF
    _hook = CF.injection_text(MIM.funcs(inputs, "vertex"), "vs", "vertex") + \
        extra_text(extra, "vertex") + (vs_hook_source(material_src) or "")
    src = VG.build_from_spec(spec, hook=_hook or None, vs_in=vs_in, vs_iface=vs_iface,
                             vo_kind=vo_kind)
    dxbc, err = VG.compile_vs(src)
    return src, dxbc, err


def _vs_iface(inputs, vs_in):
    """顶点 pass 的**用户新增**资源接口(engine/param/tex)。与内置并集在 vs_gen 按名去重。"""
    from . import material_inputs as INP
    return INP.build_iface_and_keepalive(
        {"cbuffers": [], "textures": [], "samplers": []},
        engine_names=list(MIM.engine(inputs, "vertex")) + list(vs_in.get("engine") or []),
        params=MIM.params(inputs), textures=MIM.textures(inputs, "vertex"),
        presets=[], stage="vs", struct_name="VertexInput", recv="vi",
        all_params=MIM.all_params(inputs), pass_name="vertex")


def build(material_src, pass_name="Deferred", template="deferred_bare", iface=None,
          force_full_inputs=False, inputs=None, extra=None, vo_kind=None):
    """-> (mmtr bytes, report)。

    inputs: 结构化输入注册(`material_inputs_model`; = `.mmat.json` 的 `inputs`)。None = 空。
    iface: 主 pass 接口覆写(来自 material_iface); None 时按 inputs 自动生成。
    force_full_inputs: 为 True 时**强制**把 reduced 族(depth/shadow/pick)补输入到完整族
           (`full`/`skin_full`); 默认 False(仅当顶点预设依赖缺属性时自动补)。
    extra: 每 pass 的“附加内容”(`{pass: HLSL}`; `.mmat.json` 的 `shading.extra`)——拼在材质源之前。
    寄存器由 d3dcompiler **自动紧凑**分配(不写 `register`; 见 `material_pass` 文件头)。
    """
    inputs = MIM.from_dict(inputs)
    if not P.has_preset():
        raise RuntimeError("缺少预设: 先跑 scripts/gen_presets.py <ref.mmtr>")
    skeleton = P.skeleton()
    recs = json.load(open(P.records_path(), encoding="utf-8"))
    desc = P.desc()
    info = json.load(open(P.info_path(), encoding="utf-8"))
    bank_data = open(P.standard_path(), "rb").read()
    bank = json.load(open(P.standard_index_path(), encoding="utf-8"))

    def bank_blob(key):
        e = bank.get(key)
        return bytes(bank_data[e[0]:e[0] + e[1]]) if e else None

    # 标准 VS: **优先自生**(vs_gen 反推 spec→生成→编译 vs_5_0), 失败/无键回退银行字节。
    # 引擎只看签名+绑定组(离线 62/62 已证自生与银行等价) ⇒ 属行为等价的内部替换。
    vs_stat = {"gen": 0, "bank": 0, "none": 0, "upgraded": 0, "failed": []}
    _vs_fail_seen = set()          # 本次 build 已告警的 bank 键(去重)

    def vs_for(key, full=False):
        """键 -> (kind, dxbc, spec_used, orig_family); kind ∈ {"gen","bank","none"}。

        结果全局缓存(键含钩子签名 + 补输入标志 + full)。_upg 时对 reduced 族做"补输入"(换完整族);
        full=True(深度族需插值) 时深度 VS 也输出材质族插值(pack=mat, 见 Phase 3)。
        """
        # 键必须含 _vo_kind: 同一进程内切换光照模式后, "偏移式"与"完整式"
        # 的 VS 字节完全不同, 漏掉它会让第二次构建整批命中旧模式的缓存(且不报错)。
        ck = (key, _hook_h, _upg, full, _vo_kind)
        c = _vs_cache.get(ck)
        if c is None:
            ref = bank_blob(key)
            if not ref:
                c = ("none", None, None, None)
            else:
                gen, spec_used, orig_fam = None, None, None
                _fail = None
                try:
                    spec = VG.spec_from_blob(ref)
                    if spec and spec.get("family"):
                        orig_fam = spec["family"]
                        spec_used = spec
                        if _upg and orig_fam in VG.FULLMAP:
                            spec_used = dict(spec)
                            spec_used["family"] = VG.FULLMAP[orig_fam]
                        gen, _err = VG.compile_vs(
                            VG.build_from_spec(spec_used, hook=vs_hook_src or None,
                                               vs_in=vs_in, depth_full=full,
                                               vs_iface=vs_iface, vo_kind=_vo_kind))
                        if not gen:
                            _fail = _err or "编译返回空"
                    else:
                        _fail = "spec 反推失败(银行 blob 无 family)"
                except Exception as _ex:  # noqa: BLE001
                    gen = None
                    _fail = str(_ex)
                if gen:
                    c = ("gen", gen, spec_used, orig_fam)
                else:
                    c = ("bank", ref, None, None)
                    # 生成失败 -> 静默回退银行(保留健壮性); 但**记录原因**(模块级缓存键), 供告警。
                    _m = re.search(r"error[^\n]*", _fail or "")
                    _vs_fail[ck] = (_m.group(0) if _m else (_fail or "?"))[:200]
            _vs_cache[ck] = c
        # 失败信息按 bank 键去重收集(缓存命中也能复现告警)。
        if c[0] == "bank" and ck in _vs_fail and key not in _vs_fail_seen:
            _vs_fail_seen.add(key)
            vs_stat["failed"].append((key, _vs_fail[ck]))
        return c

    # Pick 族的 PS 全语料唯一(与材质/前缀无关, 恒 3148B) => 预取银行里任意一条 Pick 槽的 key
    pick_key = next((k for k in bank if k.startswith("cutout_ps|") and "|Pick" in k), None)

    # 1) 我们的 PS (接口 + 保活: 材质声明 -> 规范发射; 引擎资源声明 -> 声明即保活)
    from . import material_inputs as INP
    # 每个 pass 函数都必须存在(MaterialMain/MaterialDepth/MaterialVertex; 之后新增 pass 同理)
    require_fn(material_src, "MaterialMain")
    require_fn(material_src, "MaterialDepth")
    require_fn(material_src, "MaterialVertex")
    # 只允许这三个函数(多余函数 -> 报错): 保证三 pass 组装完全独立、不串。
    enforce_functions(material_src)
    # --- 自定义函数(纯函数库; 逐 pass 显式导入) ---
    from . import custom_functions as CF

    def _entry_body(name):
        sp = _hlsl_fn_span(material_src, name)
        return material_src[sp[0]:sp[1]] if sp else ""

    def _check_missing_funcs():
        """入口调用了库函数却未导入到该 pass -> 清晰报错(而非 HLSL 未声明报错)。"""
        known = set(CF.list_names())
        if not known:
            return
        _ent = {"main": "MaterialMain", "depth": "MaterialDepth",
                "vertex": "MaterialVertex"}
        for p in ("main", "depth", "vertex"):
            direct = CF.calls_in(_entry_body(_ent[p]), known)
            if not direct:
                continue
            need = CF.closure(direct)
            imported = set(MIM.funcs(inputs, p))
            miss = sorted(n for n in need if n not in imported)
            if miss:
                raise ValueError(
                    "pass '%s' 调用了**未导入**的自定义函数: %s\n"
                    "  (请在输入页的「函数」里导入到该 pass)" % (p, ", ".join(miss)))

    def _funcs_text(pass_name, stage):
        """该 pass 要注入的定义文本(导入闭包, 依赖在前; 分阶段校验, 含依赖)。"""
        return CF.injection_text(MIM.funcs(inputs, pass_name), stage, pass_name)
    # 材质参数命名校验: RDEF 名(声明名)唯一 + 裸名(mdf2/参数表)唯一。
    _confl = MG.param_name_conflicts(MIM.params(inputs))
    if _confl:
        raise ValueError("材质参数命名冲突:\n  " + "\n  ".join(_confl))
    # 每 pass 一份源(剥掉别的 pass 的函数: 未调用函数里的资源引用既不被 DCE、也会影响保活)。
    #   PS 编译须再剥 `MaterialVertex`(VS 钩子用到 VertexInput, PS 侧无此类型)。
    mp_src = _strip_hlsl_fn(_strip_hlsl_fn(material_src, "MaterialDepth"), "MaterialVertex")
    d_src = _strip_hlsl_fn(_strip_hlsl_fn(material_src, "MaterialMain"), "MaterialVertex")
    # VS 钩子源 = 材质源剥掉两个 PS 函数(`MaterialVertex` + 辅助函数; `//!` 是注释, 无害)。
    vs_hook_src = _strip_hlsl_fn(_strip_hlsl_fn(material_src, "MaterialMain"),
                                 "MaterialDepth")
    # 自定义函数(逐 pass 导入): 先查"调用了未导入的函数", 再注入"导入闭包(依赖在前)"。
    _check_missing_funcs()
    mp_src = _funcs_text("main", "ps") + extra_text(extra, "main") + mp_src
    d_src = _funcs_text("depth", "ps") + extra_text(extra, "depth") + d_src
    vs_hook_src = _funcs_text("vertex", "vs") + extra_text(extra, "vertex") + vs_hook_src
    _hook_h = hashlib.md5(vs_hook_src.encode("utf-8")).hexdigest()
    # 顶点预设(stage="vs"): 归属 `@vertex` 的启用集 -> 生成 VertexInput(字段=已启用预设) + 构造行(v.xxx=...);
    #   同时给出 vs_attrs(需用到的顶点属性) 供"补输入"依赖判定。
    from . import semantic_inputs as SI
    _vp = MIM.presets(inputs, "vertex")
    _union = set(VG.union_resources()[0]) | set(VG.union_resources()[1])
    vs_in = SI.resolve(_vp, _union, stage="vs", struct_name="VertexInput", recv="vi")
    if vs_in.get("unsupported"):
        raise ValueError("顶点预设依赖的值无法在 VS 供值: %s" % vs_in["unsupported"])
    vs_iface, _, _vrep = _vs_iface(inputs, vs_in)
    # "补输入": reduced 族(深度/阴影/拾取)换到完整族。
    # 触发 = 手动开关 / 顶点预设依赖缺属性(NORMAL/TANGENT/UV0) / 深度族需插值。
    _auto_upg = SI.presets_need_upgrade(_vp)
    # Phase 3: 深度族预设若依赖插值值(几何值), 深度 VS 改为输出材质族插值(需 NORMAL/TANGENT ⇒ 补输入)。
    _dp = MIM.presets(inputs, "depth")
    _depth_full = SI.presets_need_interp(_dp)
    _upg = bool(force_full_inputs) or _auto_upg or _depth_full
    # 顶点输出形态：显式传入优先(调用方知道 lighting_mode); 否则按模板名推断。
    _vo_kind = vo_kind or ("full" if "custom" in (template or "") else "offset")
    # 主 pass: 基座 = 该 pass 的引擎资源依赖(默认模式); 声明/参数**按 main 的 inputs**。
    base = iface if iface is not None else INP.base_iface_for_pass("main", template)
    iface, ka, _rep = INP.build_iface_and_keepalive(
        base, engine_names=MIM.engine(inputs, "main"), params=MIM.params(inputs),
        textures=MIM.textures(inputs, "main"), presets=MIM.presets(inputs, "main"),
        stage="ps", struct_name="MaterialInput", recv="mi",
        all_params=MIM.all_params(inputs), pass_name="main")
    minput = _rep.get("minput")
    ps_blob, err = MP.compile_shading(mp_src, template, iface=iface,
                                      keepalive=ka, minput=minput)
    if err:
        raise ValueError("HLSL 编译失败:\n%s" % err)

    # 1b) 逐实例材质("…Instancing2")槽: 引擎绑 UserMaterialInstances(结构化), 与 cbuffer 风格
    #     主 PS 不自洽 ⇒ 用 **instance 风格 PS**(读 UserMaterialInstances, 纹理 +1,
    #     实例索引 NOINTERPOLATOR0)。判定按**预设里该槽 PS 是否用 UMI**(records.ps_inst)。
    #     instance PS 的意义就是读 UMI(=UserMaterial) ⇒ **仅当材质确有 UserMaterial(声明了参数)
    #     且模板有 `<template>_instance` 对应件时才另编**; 否则该槽复用主 PS。
    inst_tpl = template + "_instance"
    inst_slots = [r for r in recs if r.get("ps_inst")]
    has_um = any(c["name"] == "UserMaterial" for c in (iface or {}).get("cbuffers", []))
    ps_inst = None
    if (inst_slots and has_um
            and os.path.exists(os.path.join(MP._TDIR, inst_tpl + ".hlsl"))):
        ps_inst, err_inst = MP.compile_shading(mp_src, inst_tpl, iface=iface,
                                               style="instance", keepalive=ka,
                                               minput=minput)
        if err_inst:
            raise ValueError("instance PS 编译失败:\n%s" % err_inst)

    # 1c) 深度族 PS: **恒组装** —— MaterialDepth(必需) -> deferred_depth 模板(剥掉 MaterialMain)。
    # 基座 = **空**(depth 未声明引擎资源依赖); 声明/接口按 depth 过滤; 保活为空
    #     (深度无颜色输出, 用不了主 pass 的 o0 保活语句)。
    iface_d, _ka_d, _rep_d = INP.build_iface_and_keepalive(
        INP.base_iface_for_pass("depth"),
        engine_names=MIM.engine(inputs, "depth"), params=MIM.params(inputs),
        textures=MIM.textures(inputs, "depth"), presets=_dp,
        stage="depth", struct_name="DepthInput", recv="di",
        all_params=MIM.all_params(inputs), pass_name="depth")
    # 深度 stage 预设: DepthInput 由本 pass 预设生成
    ps_depth = depth_hook_ps(d_src, iface_d, _rep_d.get("minput"), _dp)

    # 2) 逐槽解析程序
    slots = []
    for r in recs:
        pre, tech = r.get("prefix") or "", r["tech"]
        vs = None
        _src = None
        rel30 = None
        if r.get("vs_kind"):
            # 深度/阴影族槽(非 Pick): 深度预设需插值时, VS 也输出材质族插值(Phase 3)。
            _isfull = (_depth_full and r.get("ps_kind") == "cutout_ps"
                       and not tech.startswith("Pick"))
            _src, vs, _vsp, _vof = vs_for("standard_vs|%s|%s" % (pre, tech), full=_isfull)
            if _src == "gen":
                vs_stat["gen"] += 1
            elif _src == "bank":
                vs_stat["bank"] += 1
            elif _src == "none":
                vs_stat["none"] += 1
            # 补输入: 该槽被升级(reduced -> 完整族) ⇒ 记录 d30 须重指到目标族码块。
            if _src == "gen" and _vof in VG.FULLMAP and _vsp.get("family") != _vof:
                _m = d30_map()
                rel30 = (_m.get((pre, _vsp["family"], _vsp["world"]))
                         or _m.get((pre, _vsp["family"])))
                vs_stat["upgraded"] += 1
        cs = bank_blob("%s|%s|%s" % (r["cs_kind"], pre, tech)) if r.get("cs_kind") else None
        if r.get("ps_kind") == "material_ps":
            ps = ps_inst if (ps_inst is not None and r.get("ps_inst")) else ps_blob
        elif r.get("ps_kind") == "cutout_ps":
            if tech.startswith("Pick"):
                # Pick 族 = 引擎固定的“屏幕拾取”PS(与材质无关; 全语料唯一一条 3148B)
                # => 银行任意一条 Pick 槽即可。待办: 之后换自生的固定 pick PS。
                ps = bank_blob(pick_key) if pick_key else ps_depth
            else:
                # 深度/阴影族: 恒用 MaterialDepth 自生(默认实现 = 不丢弃, 效果同极简 PS)
                ps = ps_depth
        elif r.get("ps_kind"):
            ps = bank_blob("%s|%s|%s" % (r["ps_kind"], pre, tech))
        else:
            ps = None
        slots.append({"slot": r["slot"], "rec": r, "vs": vs, "ps": ps, "cs": cs,
                      "rel30": rel30})

    # 3) 绑定组(RDEF 派生) + 去重
    cbs_of = {}       # (vs,ps) -> {name: (size, count, members)}

    def cb_defs_for(vs, ps, names):
        def cbs(bl):
            out = {}
            for (nm, sz, mem) in (R.rdef_cbuffers(bl) or []):
                # UserMaterial 成员: 写进 mmtr 参数表用**裸名**(去 `VAR_`), 对齐原版
                # (RDEF 成员带 `VAR_`, 表/mdf2 裸名); 其它引擎 cbuffer 成员保持原名。
                _mb = MG.param_base_name if nm == "UserMaterial" else (lambda x: x)
                out.setdefault(nm, (sz, len(mem),
                                    tuple((_mb(m[0]), m[2], m[1]) for m in mem)))
            return out
        if (vs, ps) not in cbs_of:
            d = {}
            d.update(cbs(ps) if ps else {})
            for k, v in (cbs(vs) if vs else {}).items():
                d.setdefault(k, v)
            cbs_of[(vs, ps)] = d
        d = cbs_of[(vs, ps)]
        return [(nm,) + d[nm] for nm in names if nm in d]

    groups, order, gkey = {}, [], {}
    for i, s in enumerate(slots):
        vs, ps = s["vs"], s["ps"]
        if not vs and not ps:
            continue
        bo = T.derive_group(vs, ps)
        cbd = cb_defs_for(vs, ps, bo["cb"])
        t4 = _uav_order(ps) or _uav_order(vs) or []
        key = (tuple(cbd), tuple(bo["smp"]), tuple(bo["tex"]), tuple(t4))
        if key not in groups:
            groups[key] = {"cb": cbd, "smp": bo["smp"], "tex": bo["tex"], "t4": t4,
                           "vs": vs, "ps": ps}
            order.append(key)
        gkey[i] = key

    # 3b) 描述符区: 预设原样(供未建模指针 +0x30/+0x68) + 我们**按组派生**的 8B 条目。
    #     ⚠ 不能整体照搬预设: 我们的 PS 资源集与参考不同 ⇒ 名称与条目会错位(绑不上)。
    def _grp_names(g, kind):
        return [d[0] for d in g["cb"]] if kind == "cb" else list(g[kind])

    # 3a续) 基础程序记录(PreTransform*CS / ShadowStatic)绑定固件: 忠实搬运自
    #     donor character_default.mmtr(字段位编码语义未逆向, 只搬运不重建)。
    #     详见 presets/v01100004/base_pt_bindings.json。
    base_pt_fx = P.base_pt_bindings()
    base_desc_off = {}  # (record_idx, "cb"/"srv"/"uav") -> gen 内该组首个entry的偏移
    pre = P.desc()
    pad = b"\x00" * ((8 - (len(pre) % 8)) % 8)
    gen, gplace = bytearray(), {}
    for k in order:
        g = groups[k]
        vm, pm = T._bind_info_map(g.get("vs")), T._bind_info_map(g.get("ps"))
        pos = {}
        for kind in ("cb", "smp", "tex"):
            pos[kind] = len(pre) + len(pad) + len(gen)
            for nm in _grp_names(g, kind):
                vi, pi = vm.get(nm), pm.get(nm)
                if kind == "cb":
                    typ = 0xFF
                elif kind == "smp":
                    typ = 0x00
                else:
                    typ = T._TEX_DIM_TYPE.get((vi or pi or (0, 0, "2d"))[2], 0x02)
                stage = 0x11 if (vi and pi) else (0x01 if vi else 0x10)
                code = (typ << 24) | (stage << 16) | (pi[1] if pi else 0)
                # 第一条 u32 = VS 绑定寄存器(仅 VS 侧/共享才有)
                gen += struct.pack("<II", (vi[1] if vi else 0), code)
        gplace[k] = pos
    if base_pt_fx:
        # desc entry: [vs_reg(u32,恒0), code(u32)]; code=(type<<24)|(stage<<16)|(bind<<8)。
        # cbuffer类型0xff, SRV/UAV统一类型0x80(靠+0x08c/+0x09c两个不同指针字段区分组别,
        # desc层面不区分); 真实绑定点顺序直接取自该record自己blob的RDEF(见生成脚本)。
        for ri, rec_fx in enumerate(base_pt_fx["records"]):
            stage = rec_fx["stage"]
            for grp_key, typ, names in (("cb", 0xFF, [c["name"] for c in rec_fx["cbuffers"]]),
                                        ("srv", 0x80, rec_fx["srvs"]),
                                        ("uav", 0x80, rec_fx["uavs"])):
                if not names:
                    continue
                base_desc_off[(ri, grp_key)] = len(pre) + len(pad) + len(gen)
                for bp, _nm in enumerate(names):
                    code = (typ << 24) | (stage << 16) | (bp << 8)
                    gen += struct.pack("<II", 0, code)
    desc = pre + pad + bytes(gen)

    # 4) 尾段各段(pool/cb/param/desc/string)
    smp_u, tex_u, cb_u, t4_u = {}, {}, {}, {}
    smp_o, tex_o, cb_o, t4_o = [], [], [], []
    for k in order:
        g = groups[k]
        for key, uniq, od in ((tuple(g["smp"]), smp_u, smp_o),
                              (tuple(g["tex"]), tex_u, tex_o),
                              (tuple(g["cb"]), cb_u, cb_o),
                              (tuple(g["t4"]), t4_u, t4_o)):
            if key not in uniq:
                uniq[key] = None
                od.append(key)

    # 3e) 基础程序记录(PreTransform*CS / ShadowStatic)的三组(cbuffer/SRV/UAV)也接入
    #     同一套"按整组tuple去重"机制(和1083条变体记录完全一样, 只是tex_u/t4_u桶里
    #     放的是单纯名字tuple, cb_u桶里放的是(name,size,count,members)tuple)。
    #     不同记录若组内容完全相同(如4个CS共享同一套cbuffer组)会自动共享同一份存储;
    #     内容不同(如Static的2个SRV vs Skinning的3个SRV)会各自独立占用连续空间,
    #     不会出现"按单个名字去重导致数组顺序被打断"的问题。
    base_cb_key, base_srv_key, base_uav_key = {}, {}, {}
    if base_pt_fx:
        for ri, rec_fx in enumerate(base_pt_fx["records"]):
            cb_key = tuple((c["name"], c["size"], c["count"],
                            tuple((m["name"], m["size"], m["start"]) for m in c["members"]))
                           for c in rec_fx["cbuffers"])
            srv_key, uav_key = tuple(rec_fx["srvs"]), tuple(rec_fx["uavs"])
            base_cb_key[ri], base_srv_key[ri], base_uav_key[ri] = cb_key, srv_key, uav_key
            for key, uniq, od in ((cb_key, cb_u, cb_o), (srv_key, tex_u, tex_o),
                                  (uav_key, t4_u, t4_o)):
                if key and key not in uniq:
                    uniq[key] = None
                od.append(key)

    names, nset = [], set()

    def use(nm):
        if nm and nm not in nset:
            nset.add(nm)
            names.append(nm)

    for k in order:
        g = groups[k]
        for d in g["cb"]:
            use(d[0])
            for (mn, _ms, _mo) in d[3]:
                use(mn)
        for nm in g["smp"] + g["tex"] + g["t4"]:
            use(nm)
    for r in recs:
        use(_variant_name(r))
    for nm in (info.get("ptnames") or []):
        use(nm)
    use(info.get("str10") or "")
    if base_pt_fx:
        for rec_fx in base_pt_fx["records"]:
            for cbd in rec_fx["cbuffers"]:
                use(cbd["name"])
                for m in cbd["members"]:
                    use(m["name"])
            for nm in rec_fx["srvs"] + rec_fx["uavs"]:
                use(nm)
    str_pool, str_rel = bytearray(), {}
    for nm in names:
        str_rel[nm] = len(str_pool)
        str_pool += nm.encode("latin1", "replace") + b"\x00"

    param, param_name_at, pdef = bytearray(), [], {}
    for ck in cb_o:
        for d in ck:
            if d in pdef:
                continue
            pdef[d] = len(param)
            for (mn, ms, mo) in d[3]:
                param_name_at.append((len(param), mn))
                param += struct.pack("<IIII", 0, 0, ascii_hash(mn), (ms << 16) | mo)

    cb, cb_name_at, cb_mem_at = bytearray(), [], []
    for ck in cb_o:
        cb_u[ck] = len(cb)
        for d in ck:
            cb_name_at.append((len(cb), d[0]))
            cb_mem_at.append((len(cb), d))
            cb += struct.pack("<QIIIIQ", 0, ascii_hash(d[0]), 0, d[1], d[2], 0)

    # 3c/3d(基础程序记录的cbuffer/SRV/UAV绑定)不再需要独立代码: 上面"3e"已把它们的
    # 组tuple登记进 cb_o/tex_o/t4_o, 这里的现成循环(以及下面pool的现成循环)会一并
    # 处理写入, 偏移量通过 cb_u[base_cb_key[ri]] / tex_u[...] / t4_u[...] 取得(见7a)。

    pool, pool_name_at = bytearray(), []
    for sk in smp_o:
        smp_u[sk] = len(pool)
        for nm in sk:
            pool_name_at.append((len(pool), nm))
            pool += struct.pack("<QII", 0, ascii_hash(nm), 0)
    for tk in tex_o:
        tex_u[tk] = len(pool)
        for nm in tk:
            pool_name_at.append((len(pool), nm))
            pool += struct.pack("<QII", 0, ascii_hash(nm), 0)
    for qk in t4_o:
        t4_u[qk] = len(pool)
        for nm in qk:
            pool_name_at.append((len(pool), nm))
            pool += struct.pack("<QII", 0, ascii_hash(nm), 0)

    pool_base = SKELETON_HI
    cb_base = pool_base + len(pool)
    param_base = cb_base + len(cb)
    desc_base = param_base + len(param)
    str_base = desc_base + len(desc)
    for off, nm in pool_name_at:
        struct.pack_into("<Q", pool, off, str_base + str_rel[nm])
    for off, nm in cb_name_at:
        struct.pack_into("<Q", cb, off, str_base + str_rel[nm])
    for off, d in cb_mem_at:
        struct.pack_into("<Q", cb, off + 24, param_base + pdef[d])
    for off, nm in param_name_at:
        struct.pack_into("<I", param, off, str_base + str_rel[nm])
    tail = bytes(pool) + bytes(cb) + bytes(param) + bytes(desc) + bytes(str_pool)
    blob_start = SKELETON_HI + len(tail)

    # 5) blob 区(去重)
    blob, off_of = bytearray(), {}

    def put(b):
        nonlocal blob
        h = hashlib.md5(b).hexdigest()
        if h not in off_of:
            off_of[h] = blob_start + len(blob)
            blob += b
        return off_of[h]

    cb_rel = {k: cb_u[tuple(groups[k]["cb"])] for k in order}
    smp_rel = {k: smp_u[tuple(groups[k]["smp"])] for k in order}
    tex_rel = {k: tex_u[tuple(groups[k]["tex"])] for k in order}
    t4_rel = {k: t4_u[tuple(groups[k]["t4"])] for k in order}

    # 6) 写记录
    head = bytearray(skeleton)
    for i, s in enumerate(slots):
        if not (s["vs"] or s["ps"] or s["cs"]):
            continue
        r = s["rec"]
        base = REC_LO + i * REC_SIZE
        vs_off = put(s["vs"]) if s["vs"] else 0
        ps_off = put(s["ps"]) if s["ps"] else 0
        cs_off = put(s["cs"]) if s["cs"] else 0
        struct.pack_into("<I", head, base + 0x00, ps_off)
        struct.pack_into("<I", head, base + 0x08, cs_off)
        struct.pack_into("<I", head, base - 0x28, vs_off)
        struct.pack_into("<I", head, base - 0x20, vs_off)
        struct.pack_into("<I", head, base + 0x9C, len(s["ps"]) if s["ps"] else 0)
        struct.pack_into("<I", head, base + 0x88, len(s["vs"]) if s["vs"] else 0)
        struct.pack_into("<I", head, base + 0x8C, len(s["vs"]) if s["vs"] else 0)
        struct.pack_into("<I", head, base + 0x18, int(r.get("x18") or 0))
        struct.pack_into("<I", head, base + 0xC8, int(r.get("c8") or 0))
        struct.pack_into("<I", head, base + 0xA0, len(s["cs"]) if s["cs"] else 0)
        for fo, rk in ((0x30, "d30"), (0x68, "d68")):
            rel = (s["rel30"] if (fo == 0x30 and s.get("rel30") is not None)
                   else r.get(rk))
            struct.pack_into("<I", head, base + fo, desc_base + rel if rel else 0)
        k = gkey.get(i)
        if k is not None:
            g = groups[k]
            gp = gplace[k]
            struct.pack_into("<I", head, base + 0x38,
                             desc_base + gp["cb"] if g["cb"] else 0)
            struct.pack_into("<I", head, base + 0x48,
                             desc_base + gp["smp"] if g["smp"] else 0)
            struct.pack_into("<I", head, base + 0x58,
                             desc_base + gp["tex"] if g["tex"] else 0)
            struct.pack_into("<I", head, base + 0x40, cb_base + cb_rel[k] if g["cb"] else 0)
            struct.pack_into("<I", head, base + 0x50, pool_base + smp_rel[k] if g["smp"] else 0)
            struct.pack_into("<I", head, base + 0x60, pool_base + tex_rel[k] if g["tex"] else 0)
            struct.pack_into("<I", head, base + 0x70, pool_base + t4_rel[k] if g["t4"] else 0)
            distinct = (len(g["cb"]) & 0xFF, len(g["smp"]) & 0xFF,
                        len(g["tex"]) & 0xFF, len(g["t4"]) & 0xFF, 0)
        else:
            distinct = (0, 0, 0, 0, 0)
        struct.pack_into("<I", head, base + 0x80, 0)
        nrel = str_rel.get(_variant_name(r))
        struct.pack_into("<I", head, base + 0xD8, (str_base + nrel) if nrel is not None else 0)
        # 去重计数(紧随 per-stage 计数区之后): +0xC6 cb / +0xC7 smp / +0xCC srv /
        # +0xCD uav / +0xCE optional —— 与下面扫描的条数必须是同一来源。
        head[base + 0xC6], head[base + 0xC7] = distinct[0], distinct[1]
        head[base + 0xCC], head[base + 0xCD] = distinct[2], distinct[3]
        head[base + 0xCE] = distinct[4]
        # per-stage 计数(+0xA8..+0xC5 = 5类×6 stage)直接统计本记录实际指向的描述符
        # stage 掩码 —— 掩码才是唯一真相。早期把 sampler 一律记到 PS、且漏算 UAV,
        # 会出现“描述符说 VS 有、计数说没有”/总数对不上的自相矛盾文件(REasy 拒读)。
        counts = []
        for kind, dfo in enumerate((0x38, 0x48, 0x58, 0x68, 0x78)):
            dptr, n = _u32(head, base + dfo), distinct[kind]
            cnt = [0] * 6
            if dptr and n and SKELETON_HI <= dptr and dptr + n * 8 <= blob_start:
                p = dptr - SKELETON_HI
                for j in range(n):
                    mask = tail[p + j * 8 + 6]
                    for st in range(6):
                        if mask & (1 << st):
                            cnt[st] += 1
            counts.extend(cnt)
        head[base + 0xA8:base + 0xC6] = bytes(counts)
        struct.pack_into("<I", head, base + 0xA4, sum(counts))

    # 7) 程序表(PT): 复制预设 + 重定位指针(blob 按内容映射; desc/池/表 按相对偏移)
    pt = bytearray(P.pt())
    bm = {int(k): v for k, v in P.blobmap().items()}
    rb = info["bases"]
    ptn = info.get("ptnames") or []
    pt_miss, pt_nomap = [], []
    for off in range(0, len(pt) - 3, 4):
        v = _u32(pt, off)
        if not v:
            continue
        if v in bm:
            if bm[v] in off_of:
                nv = off_of[bm[v]]
            else:
                nv = 0
                pt_miss.append((off, v, bm[v]))
        elif rb["blob_start"] <= v < (rb["blob_start"] + 0x200000):
            nv = v
            pt_nomap.append((off, v))
        elif rb["desc"] <= v < rb["string"]:
            nv = desc_base + (v - rb["desc"])
        elif rb["string"] <= v < rb["blob_start"]:
            # PT 名: 按对应条目的名字重定位
            k = (off - 0x104) // 264 if (off - 0x104) % 264 == 0 else -1
            nm = ptn[k] if 0 <= k < len(ptn) else ""
            nv = str_base + str_rel[nm] if nm in str_rel else 0
        elif rb["pool"] <= v < rb["cbuffer"]:
            k = v - rb["pool"]
            nv = pool_base + k if k < len(pool) else 0
        elif rb["cbuffer"] <= v < rb["param"]:
            k = v - rb["cbuffer"]
            nv = cb_base + k if k < len(cb) else 0
        elif rb["param"] <= v < rb["desc"]:
            k = v - rb["param"]
            nv = param_base + k if k < len(param) else 0
        else:
            nv = v
        struct.pack_into("<I", pt, off, nv)
    # 7a) 基础程序记录的 cbuffer/pool 绑定: 用固件(忠实搬运自donor)算出的真实地址
    #     覆盖上面通用字节偏移逻辑刚写入的值(那套逻辑对这几个字段本来就不适用,
    #     直接覆盖比额外加一套跳过逻辑更简单可靠)。
    if base_pt_fx:
        FIELD_OF = {"cb": (0x064, 0x06C), "srv": (0x084, 0x08C), "uav": (0x094, 0x09C)}
        for ri, rec_fx in enumerate(base_pt_fx["records"]):
            for grp_key, (df, bf) in FIELD_OF.items():
                gen_off = base_desc_off.get((ri, grp_key))
                if gen_off is None:
                    continue  # 该组为空(如 ShadowStatic 没有UAV), 保持0
                struct.pack_into("<I", pt, ri * 264 + df, desc_base + gen_off)
                if grp_key == "cb":
                    nv = cb_base + cb_u[base_cb_key[ri]]
                elif grp_key == "srv":
                    nv = pool_base + tex_u[base_srv_key[ri]]
                else:
                    nv = pool_base + t4_u[base_uav_key[ri]]
                struct.pack_into("<I", pt, ri * 264 + bf, nv)
    head[0x14:0x14 + len(pt)] = pt

    # 7b) 保护尾部 post 表: 记录栅格(槽 1082 的 base-0x28)会与引擎的 InputLayout
    #     元素表区 [0x46210,0x46350) 交叠 —— 必须从骨架原样恢复, 否则元素数被覆写为 0。
    head[POST_LO:SKELETON_HI] = P.post()

    # 8) 容器头
    struct.pack_into("<I", head, 0x08, blob_start)
    struct.pack_into("<I", head, 0x10, str_base + str_rel[info.get("str10") or ""])

    # 8a前) 基础记录缺失的 stage 从第 2 个 272 条区块的同名记录补齐。
    #     pt.bin 里 ShadowStatic 的 VS 指向 donor 自己的 VS; 本工具的 VS 是自生的,
    #     内容不同, 按内容映射必然落空(pt_miss) → 第 1 区块的 ShadowStatic 没有 VS。
    #     同名记录在第 2 区块由变体路径(第 6 步)构建, 带的正是本工具自生的 VS。
    #     v0.1.6 时第 2~4 区块恰好完整, 引擎在 DX11 下选到的是它们, 所以没出问题;
    #     v0.1.7 起整块复制第 1 区块, 缺 VS 的记录被复制到全部 4 份, DX11 拿
    #     InputLayout 元素表(+0x40) 加空 VS 调 CreateInputLayout → E_INVALIDARG 崩溃。
    #     这里只补"第 1 区块为空、第 2 区块成对存在"的 stage, 绑定字段不动。
    base_filled = []
    for _ri in range(5):
        _dst = 0x10 + _ri * 264
        _src = 0x10 + (272 + _ri) * 264
        if _u32(head, _dst) != _u32(head, _src):  # +0x00 = 名字指针, 必须同名
            continue
        for _po, _so in BASE_STAGE_FIELDS:
            _sp = struct.unpack_from("<Q", head, _src + _po)[0]
            _ss = _u32(head, _src + _so)
            if struct.unpack_from("<Q", head, _dst + _po)[0] == 0 and _sp and _ss:
                struct.pack_into("<Q", head, _dst + _po, _sp)
                struct.pack_into("<I", head, _dst + _so, _ss)
                base_filled.append((_ri, _po))

    # 8a) 前 5 条基础记录的 stage 指针/大小归一化:
    #     pt.bin 重定位找不到 blob 时只把指针写 0, 大小字段会留下 → "有大小没指针",
    #     游戏能跑, 但第三方工具(REasy 等)会拒读。详见 mmtr_build.normalize_base_records。
    head, base_fixed = normalize_base_records(head)

    # 8a续) REasy/引擎把 [0x10, 0x46210) 这段整体解析为"4个target, 每个272条程序记录
    #     (0x11880字节)", 和我们自己"5条基础记录+1083条变体记录"的扁平视角是同一段字节
    #     的两种不同切法。真实游戏文件这4个272条区块逐字节完全相同(390个DMC5主版本样本
    #     实测验证, 无一例外; 我们自己抽取的records.json也天然以272为周期重复, 印证这不
    #     是偶然); 变体记录按名字查表构建, 周期性已自动满足, 唯独5条基础记录(PreTransform*CS
    #     /ShadowStatic)只写了第1个区块, 另外3个区块对应位置从未被填过, 是REasy报
    #     "InstanceWorldInfo ... but the SDF does not bind it to that stage"的根因。
    #     直接整块复制已构建好的第1个区块到另外3个位置(纯字节操作, 不解析语义, 不会
    #     破坏变体记录内容, 因为复制源已经是构建完成、内部自洽的最终字节)。
    _BLOCK_LO, _BLOCK_N, _BLOCK_SIZE = 0x10, 4, 272 * 264
    head = bytearray(head)
    _block0 = bytes(head[_BLOCK_LO:_BLOCK_LO + _BLOCK_SIZE])
    for _bi in range(1, _BLOCK_N):
        head[_BLOCK_LO + _bi * _BLOCK_SIZE: _BLOCK_LO + (_bi + 1) * _BLOCK_SIZE] = _block0

    out = bytes(head) + tail + bytes(blob)

    # 8b) 输入边界校验: 我们的 PS 的 ISGN 必须 ⊆ 各材质槽对应 VS 的 OSGN
    #     (DX12 建 PSO 会校验; 超标则整个材质 pass 被静默跳过 —— 见 PROJECT_SUMMARY "DX12")
    from . import dxbc_sig as _SG
    boundary, _seen = [], set()
    for s in slots:
        if not (s["ps"] and s["vs"]) or s["rec"].get("ps_kind") != "material_ps":
            continue
        _k = (hashlib.md5(s["ps"]).hexdigest(), hashlib.md5(s["vs"]).hexdigest())
        if _k in _seen:
            continue
        _seen.add(_k)
        for _n, _sem, _pm, _vm in _SG.check_input_supported(
                _SG.input_signature(s["ps"]), _SG.output_signature(s["vs"])):
            boundary.append((s["slot"], _n, _sem, _pm, _vm))

    # 8c) 纹理寄存器布局校验: 材质贴图 SRV 应"从 t0 起、连续、无缺口"
    #     (DX12 有缺口会 GPU 崩 0x887a0006; 100% 原版 Deferred PS 如此)
    _srv_skip = (0, 3) + _UAV_TYPES        # cbuffer/sampler/UAV 不算 SRV
    tex_regs = sorted({bp for (_n, _t, bp, _d, _r)
                       in (R.rdef_bind_info(ps_blob) or []) if _t not in _srv_skip})
    tex_gap = [i for i in range(len(tex_regs)) if tex_regs[i] != i]

    return out, {
        "size": len(out), "blob_start": blob_start, "n_blobs": len(off_of),
        "ps_size": len(ps_blob), "records": len(slots),
        "groups": len(order), "str10": info.get("str10"),
        "pt_miss": pt_miss, "pt_nomap": pt_nomap, "base_fixed": base_fixed, "base_filled": base_filled,
        "boundary": boundary, "boundary_pairs": len(_seen),
        "tex_regs": tex_regs, "tex_gap": tex_gap,
        "vs_gen": vs_stat["gen"], "vs_bank": vs_stat["bank"],
        "vs_missing": vs_stat["none"], "vs_cache": len(_vs_cache),
        "vs_gen_failed": len(vs_stat["failed"]),
        "vs_gen_errors": vs_stat["failed"][:8],
        "vs_upgrade": _upg, "vs_upgraded": vs_stat["upgraded"],
        "vs_attrs": list(vs_in.get("vs_attrs") or []),
        "vs_full_inputs_auto": _auto_upg,
        "iface_tex": [t["name"] for t in (iface or {}).get("textures", [])],
        "depth_ps": "material",
        "presets": _rep.get("presets") or [],
        "vs_presets": list(vs_in.get("presets") or []),
        "depth_presets": _rep_d.get("presets") or [],
        "depth_preset_unsupported": _rep_d.get("preset_unsupported") or [],
        "preset_unknown": _rep.get("preset_unknown") or [],
        "preset_unsupported": _rep.get("preset_unsupported") or [],
        "lock": _rep.get("lock") or {},
    }
