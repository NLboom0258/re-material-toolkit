#!/usr/bin/env python3
"""回归: 编译校验的报错行号映射(材质系统面板 compile_check -> _split_diags)。

背景(2026-12-22): 基准行号 material_line_offset() 只读模板原始文件算
"MaterialMain 标记之前有多少行", 但模板里 //__IFACE_BEGIN__..END__(引擎资源声明)
和 //__MINPUT_DEF__(预设字段声明)在原始文件里只是一两行占位符, 真正组装
(build_source())时会按该材质声明的预设/引擎资源数量展开成几十上百行真实代码。
只要材质用了超过一两个预设/引擎资源, 基准行号就会偏小, 导致报错行号映射到错误
的页面、或虽然页面没错但行号本身不对——用户实测的具体案例: main pass 声明 7 个
预设 + 7 个引擎资源, 附加内容(main)第 47 行调用了未定义的 PointAtten, 编译器真实
报错在组装后完整文本的第 246 行, 旧算法用静态 56 行基准映射成"材质源页第 155
行"(材质源其实只有 84 行, 155 根本不存在, 两边都对不上); 新增
material_line_offset_real() 改成从真正组装出的文本里动态量出基准(这次实测
真实基准是 199 行), 同一个 246 正确映射回"附加内容页第 47 行"。

本测试复现该案例的结构(多预设+多引擎资源+附加内容里调用未定义函数), 验证
compile_check() 之后: ① 红线落在附加内容页而不是材质源页; ② 行号就是附加内容
里那一行的真实行号(而不是某个超出两个编辑器范围的离谱数字)。
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, r"E:\Project\Python\re-material-toolkit")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from material_toolkit.lib import material_asset as MA  # noqa: E402
from material_toolkit.lib import material_pass as MP  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402
app = QApplication.instance() or QApplication([])
from material_studio import app as A  # noqa: E402

MAIN_PRESETS = ["uv1", "Normal", "Tangent", "Bitangent", "isFrontFace",
                "velocity", "exposureScale"]
MAIN_ENGINE = ["SceneInfo", "GBufferType", "Tonemap", "WhitePtSrv",
              "DirectionalLightParameter", "LightInfo", "LightParameters"]

EXTRA_MAIN = (
    "struct Filler { float3 a; float3 b; float3 c; };\n"
    "float FillerFn1(Filler f) { return f.a.x; }\n"
    "float FillerFn2(Filler f) { return f.b.y; }\n"
    "float FillerFn3(Filler f) { return f.c.z; }\n"
    "float FillerFn4(float x) { return x * 2.0; }\n"
    "float FillerFn5(float x) { return x * 3.0; }\n"
    "float FillerFn6(float x) { return x * 4.0; }\n"
    "float FillerFn7(float x) { return x * 5.0; }\n"
    "float3 UseIt(Filler f)\n"
    "{\n"
    "    return BadFunc(f.a, f.b, f.c);\n"
    "}\n"
)
BAD_LINE = 11

SRC = (
    "void MaterialMain(in MaterialInput mi, out MaterialOutput m)\n{\n"
    "    m.RT0 = float4(UseIt((Filler)0), 1.0);\n"
    "    m.RT1 = 0.0; m.RT2 = 0.0; m.RT3 = 0.0;\n}\n"
    "void MaterialDepth(in DepthInput di, inout bool discardPixel) { discardPixel = false; }\n"
    "void MaterialVertex(in VertexInput vi, out VertexOutput vo) {\n"
    "    vo.PositionWS = vi.positionWS; vo.NormalWS = vi.NormalWS;\n"
    "    vo.TangentWS = vi.TangentWS; vo.BitangentSign = vi.bitangentSign;\n"
    "    vo.UV0 = vi.uv0; vo.UV1 = vi.uv1;\n}\n"
)

asset = MA.MaterialAsset(
    name="LineOffsetRegression",
    lighting_mode="custom",
    shading_type="deferred",
    template={"pass_template": "deferred_std_custom"},
    shading_source=SRC,
    shading_extra={"main": EXTRA_MAIN, "depth": "", "vertex": ""},
)
asset.inputs["preset"]["main"] = list(MAIN_PRESETS)
asset.inputs["preset"]["vertex"] = ["uv0", "uv1", "NormalWS", "TangentWS",
                                    "positionWS", "bitangentSign"]
asset.inputs["engine"]["main"] = list(MAIN_ENGINE)

p = A.MaterialSystemPanel()
p.asset = asset
p._apply_asset()
p.ed_src.setPlainText(asset.shading_source)
for pn, txt in asset.shading_extra.items():
    p.ed_extra[pn].setPlainText(txt)
p._sync_inputs()

tmpl = "deferred_std_custom"
off_static = MP.material_line_offset(tmpl)
iface, ka, minput = p._effective_inputs("main")
off_real = MP.material_line_offset_real(tmpl, iface=iface, minput=minput)
print("off_static(旧,静态读模板文件) =", off_static)
print("off_real(新,按真实组装动态量) =", off_real)
assert off_real > off_static + 20, (
    "这个复现材质的预设/引擎资源不够多, 没能把静态与真实基准的差距拉开到足以验证问题"
    "(off_static=%d off_real=%d)" % (off_static, off_real))

p.compile_check()

status = p.lbl_status.text()
print("状态栏:", status)
cur = p.tabs.currentWidget()
is_extra_page = (cur is p._extra_page)
print("当前切到附加内容页:", is_extra_page)

assert "BadFunc" in status or "undeclared identifier" in status, (
    "没有命中预期的未声明标识符报错: %s" % status)
assert is_extra_page, "应该自动切到附加内容页, 而不是材质源页(说明基准仍然算错导致误判页面)"

ex_rows = sorted(p._ex_hl["main"]._diags.keys())
print("附加内容(main)页标红的行号:", ex_rows)
assert BAD_LINE in ex_rows, (
    "附加内容页标红的行号里没有真实出错行 %d, 实际=%s" % (BAD_LINE, ex_rows))

print("PASS test_material_line_offset_mapping: compile_check() 正确切到附加内容页,"
      " 且行号(%d)与真实出错行完全一致" % BAD_LINE)
