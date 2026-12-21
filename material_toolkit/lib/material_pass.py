"""材质 pass 模板组装 + 编译(M2-③)。

把 pass 模板(.hlsl, 含 ``//__MATERIAL_MAIN__`` 标记)与用户的 MaterialMain 拼成完整
HLSL, 再用 d3dcompiler 编译成 ps_5_0。模板负责输入解包 / 法线基 / GBuffer 打包。
"""
import os

from . import mmtr_blobs as B

MARKER = "//__MATERIAL_MAIN__"
IFACE_BEGIN = "//__IFACE_BEGIN__"
IFACE_END = "//__IFACE_END__"
KEEPALIVE = "//__KEEPALIVE__"
# 预设(语义)输入动态生成的两块: 结构定义(文件域) + main 内构造代码
MINPUT_DEF = "//__MINPUT_DEF__"
MINPUT_BUILD = "//__MINPUT_BUILD__"
# 插值声明(真驱动): 由 passes.json / 预设生成(主 pass 全量; 深度按是否需插值决定)。
INTERP_DECL = "//__INTERP_DECL__"
_TDIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "pass_templates")

# ---- 寄存器: 交给编译器"自动紧凑"(不写 `register`, 也不注入保活) ----
# d3dcompiler 会剔除"整段未被引用"的资源; 而引擎是按 **RDEF 顺序连续** 绑定材质资源的
# (不看声明的寄存器号) ⇒ 只要**不写 `register(...)`**, 编译器就自动紧凑分配
# (寄存器号 ≡ RDEF 位置), 结构上不可能出现空洞。
# 2026-09-30 实机验证(默认空材质 + 参数/未读成员/引擎资源/贴图/深度钩子共 5 例)均正常
# ⇒ 已**退役"显式 register + 保活"**: 保活注入已删; `keepalive` 形参仅为兼容保留, 恒被忽略。
# 注: 若将来换 DXC(SM6) 需重测该"按声明顺序自动分配"行为。


def _read(fname):
    with open(os.path.join(_TDIR, fname), "r", encoding="utf-8") as f:
        return f.read()


def default_material(template="deferred_env"):
    """该 pass 模板配套的默认材质函数(如 env 的等价实现)。

    `<name>_instance` 变体与 `<name>` 共用默认材质(参数均已裸名暴露)。
    """
    suffix = template.split("_", 1)[1] if "_" in template else template
    fname = "mat_default_%s.hlsl" % suffix
    if not os.path.exists(os.path.join(_TDIR, fname)):
        base = suffix[:-len("_instance")] if suffix.endswith("_instance") else suffix
        fname = "mat_default_%s.hlsl" % base
    return _read(fname)


def default_asset_file(template="deferred_std"):
    """该 pass 模板配套的默认材质资产(`mat_default_*.mmat.json`)路径; 无则 None。

    默认资产的 `inputs` 与 `shading.source` 一起存放，避免“源码里的 `//! preset`
    与结构化真源脱钩”(结构化后注释不再解析)。
    """
    suffix = template.split("_", 1)[1] if "_" in template else template
    cands = [suffix]
    if suffix.endswith("_instance"):
        cands.append(suffix[:-len("_instance")])
    for s in cands:
        p = os.path.join(_TDIR, "mat_default_%s.mmat.json" % s)
        if os.path.exists(p):
            return p
    return None


def material_line_offset(template="deferred_env"):
    """[遗留/粗略] 只读模板原始文件算“材质源第一行”之前的行数。

    `//__IFACE_BEGIN__..END__` 和 `//__MINPUT_DEF__` 在原始文件里只是一两行占位符,
    实际组装时会按材质声明的引擎资源/预设数量展开成更多真实行 —— 本函数不知道这些,
    算出来的行数在真实材质上几乎总是偏小。只在没有 iface/minput 信息、只能估算时用;
    需要把编译报错行号准确映射回材质源/附加内容页时改用 `material_line_offset_real()`。
    """
    tpl = _read(template + ".hlsl")
    return tpl[:tpl.index(MARKER)].count("\n")


def _assemble_pre_marker(template="deferred_env", iface=None, style="cbuffer",
                         minput=None, subs=None, presets=None):
    """组装到 MARKER 为止(含 MARKER 本身)、但还没替换材质源的模板文本。

    `build_source()` 与 `material_line_offset_real()` 共用这一步组装逻辑 —— 保证
    “材质源第一行之前有多少行”永远和真正拿去编译的文本同步, 不会因为 IFACE/MINPUT_DEF
    展开的真实行数而跑偏(这两处在原始模板文件里都只是一两行占位符, 展开后的真实行数
    随该材质声明的引擎资源/预设数量变化)。参数含义与 `build_source()` 一致。
    """
    tpl = _read(template + ".hlsl")
    if subs:
        for k, v in subs.items():
            tpl = tpl.replace(k, v)
    # 插值声明(真驱动):
    #   主 pass -> passes.json 全量(material 族, v1..v5);
    #   深度 pass -> 仅当该 pass 预设需要插值时, 用**材质族**声明(Phase 3: 深度族 VS 也输出材质族
    #     插值 ⇒ 深度 PS 可解包几何值); 否则不声明(保持最小深度 PS)。
    if INTERP_DECL in tpl:
        from . import material_inputs as _INP
        _pn = "depth" if "depth" in template else "main"
        tpl = tpl.replace(INTERP_DECL, _INP.interp_decls(_pn, presets))
    if MARKER not in tpl:
        raise ValueError("模板缺少标记 %s: %s.hlsl" % (MARKER, template))
    if iface is not None:
        from . import material_iface as MI
        i0 = tpl.index(IFACE_BEGIN) + len(IFACE_BEGIN)
        i1 = tpl.index(IFACE_END)
        decl = MI.hlsl_of(iface, style=style)
        # 结构化缓冲(SRV): hlsl_of 只管 cbuffer/纹理/sampler, `fmt=struct` 交给这里。
        # 与 VS 共用 vs_gen.SRV_STRUCTS 的类型/stride 表(避免两处各写一份)。
        # 未收录的 struct 缓冲无从得知元素布局 → 保留一行注释告警(不可静默丢)。
        from . import vs_gen as VG
        for t in iface.get("textures") or ():
            f = t.get("fmt")
            if f in ("byte", "float", "float2", "float3", "float4", "int", "uint"):
                continue
            if t.get("name") in VG.SRV_STRUCTS:
                decl += VG._srv_decl(t["name"]) + "\n"
            else:
                decl += ("// [未声明] %s (fmt=%s dim=%s) — 不在 SRV_STRUCTS, "
                         "缺少元素布局\n" % (t["name"], f, t.get("dim")))
        tpl = tpl[:i0] + "\n" + decl + tpl[i1:]
    if minput is None:
        from . import semantic_inputs as SI
        minput = SI.empty_texts()
    if MINPUT_DEF in tpl:
        tpl = tpl.replace(MINPUT_DEF, minput["def"])
    if MINPUT_BUILD in tpl:
        tpl = tpl.replace(MINPUT_BUILD, minput["build"])
    if KEEPALIVE in tpl:
        tpl = tpl.replace(KEEPALIVE, "")     # 保活已退役(见文件头说明)
    return tpl


def material_line_offset_real(template="deferred_env", iface=None, style="cbuffer",
                              minput=None, subs=None, presets=None):
    """组装文里“材质源第一行”之前的真实行数(与 `build_source()` 同一套组装逻辑,
    按实际 iface/minput 动态展开后计算) —— 用于把编译报错行号准确映射回材质源/
    附加内容页。参数含义与 `build_source()` 一致。"""
    tpl = _assemble_pre_marker(template, iface, style, minput, subs, presets)
    return tpl[:tpl.index(MARKER)].count("\n")


def build_source(material_src=None, template="deferred_env", iface=None,
                 style="cbuffer", keepalive=None, minput=None, subs=None, presets=None):
    """组装完整 HLSL。material_src 为 None 时用该模板的默认材质函数。

    iface/style/minput/presets/subs 含义见 `_assemble_pre_marker()`。
    keepalive: **已退役**(仅为兼容保留, 恒被忽略): 寄存器交由编译器自动紧凑, 无需保活。
    """
    tpl = _assemble_pre_marker(template, iface, style, minput, subs, presets)
    src = material_src if material_src is not None else default_material(template)
    return tpl.replace(MARKER, src)


def compile_shading(material_src=None, template="deferred_env",
                    entry="main", target="ps_5_0", iface=None, style="cbuffer",
                    keepalive=None, minput=None, graft=False, subs=None, presets=None):
    """编译为 ps_5_0。返回 (dxbc_bytes, err_text)。

    注: **默认不再做"元数据嫁接"**(graft=False)。2026-09-27 已查明: DX12 下材质 pass 被
    静默跳过的根因是 **PS 的 ISGN 声明分量超出了 VS 的 OSGN 输出**(如把 `INTERPOLATOR4`
    声明成 `float4` 而 VS 只输出 `.x`); 模板改成标量后, 我们自编译的元数据本身就合法,
    **无需移植参考块**。graft=True 仅作为旧的兑底手段保留(lib/ps_meta)。
    """
    dxbc, err = B.compile_hlsl(build_source(material_src, template, iface, style,
                                            keepalive, minput, subs, presets),
                               entry, target, name="%s.hlsl" % template)
    if err or not graft:
        return dxbc, err
    from . import ps_meta
    dxbc, _info = ps_meta.graft(dxbc)
    return dxbc, err
