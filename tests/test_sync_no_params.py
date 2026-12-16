#!/usr/bin/env python3
"""回归: 没有材质参数(mmtr 里没有 UserMaterial)的材质也能生成/同步 mdf2。

生成器只在 HLSL 真的声明了材质参数时才产出 UserMaterial cbuffer; 没参数时这是合法状态。
此前 sync_mdf2 把"找不到 UserMaterial"当错误抛出 ⇒ 无参数材质「导出材质实例」报
"cbuffer 'UserMaterial' not found in mmtr", 实时预览换母材质也会失败。

覆盖：
  1. 真实生成的无参数 mmtr(默认材质) → from_mmtr 产出 0 参数材质, 保存后能读回
  2. 换母材质到无参数 mmtr(prune=True) → 旧参数全部清掉
  3. prune=False → 保留 mdf2 里原有参数(与有参数时的语义一致)
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from material_toolkit.lib import mmtr_nogen as NG              # noqa: E402
from material_toolkit.lib import material_pass as MP           # noqa: E402
from material_toolkit.lib import material_instance as MI       # noqa: E402
from material_toolkit.lib.mdf2 import Mdf2                     # noqa: E402
from material_toolkit.lib.mmtr import Mmtr                     # noqa: E402
from material_toolkit.lib.sync import sync_mdf2                # noqa: E402

data, _rep = NG.build(MP.default_material("deferred_std"), "Deferred", "deferred_std")
assert not Mmtr.from_bytes(data).cbuffer_members("UserMaterial"), \
    "前提变了: 默认材质现在带 UserMaterial, 请换一个无参数的样本"

# 1) 新建实例: 0 参数, 贴图槽照写, 保存后能读回
m = MI.from_mmtr(data, "MasterMaterial/Master/NoParam.mmtr", "NoParam",
                 texture_slots=["BaseColorMap"])
mat = m.get_material("NoParam")
assert mat.properties == [], mat.properties
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "NoParam.mdf2.10")
    m.save(p)
    back = Mdf2.load(p).get_material("NoParam")
    assert back is not None and back.properties == [], back
    assert back.mmtr_path == "MasterMaterial/Master/NoParam.mmtr", back.mmtr_path
    assert [t.texture_type for t in back.textures] == ["BaseColorMap"], back.textures

# 2) 换母材质到无参数 mmtr, prune=True: 旧参数全部清掉
doc = Mdf2()
mat = doc.add_material("Body", "old.mmtr")
mat.add_parameter("AlphaValue", "float", [1.0])
mat.add_parameter("BaseColor", "float4", [1.0, 0.5, 0.2, 1.0])
added, pruned, _ = sync_mdf2(doc, Mmtr.from_bytes(data), prune=True, materials="Body")
assert (added, pruned) == (0, 2), (added, pruned)
assert doc.get_material("Body").properties == []

# 3) prune=False: 原有参数保留
doc = Mdf2()
mat = doc.add_material("Body", "old.mmtr")
mat.add_parameter("AlphaValue", "float", [1.0])
added, pruned, _ = sync_mdf2(doc, Mmtr.from_bytes(data), prune=False)
assert (added, pruned) == (0, 0), (added, pruned)
assert [p.name for p in doc.get_material("Body").properties] == ["AlphaValue"]

print("PASS test_sync_no_params: 无参数 mmtr 生成实例 / 换母材质均正常")
