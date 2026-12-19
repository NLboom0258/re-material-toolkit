#!/usr/bin/env python3
"""回归: 实时预览的参数表被清空(重建材质/对象)后,后台同步不该在已销毁的
QDoubleSpinBox 上崩溃。

_rb_pick_mat 清表+重建控件时会同步清空 self._rb_spins/_rb_vec_spins; 但
_rb_fill_mats 里"这次读到的材质列表是空的"分支此前只清了表格、没清这两个
缓存字典 —— 字典里留着指向已销毁控件的引用。后台同步(_rb_sync_tick,
1.5s 一次, 单次请求最长等 10s)如果恰好在这段时间返回, _rb_apply_live_params
按参数名查到悬空引用, 一碰 .hasFocus() 就是
"RuntimeError: libshiboken: Internal C++ object (QDoubleSpinBox) already deleted"。
只在控制台报(挂在 QTimer 槽函数里, 异常被 Qt 事件循环吞掉), 不影响使用,
但是真实的清理遗漏。

覆盖:
  1. _rb_apply_live_params 遇到已被 shiboken6 真实销毁的 QDoubleSpinBox / 向量分量
     控件时不再抛异常, 并自愈式地把悬空引用从缓存字典里清掉。
  2. _rb_fill_mats 的"空材质"分支现在和 _rb_pick_mat 一样, 同步清空
     self._rb_spins / self._rb_vec_spins。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import shiboken6                                                # noqa: E402
from PySide6.QtWidgets import (QApplication, QComboBox,         # noqa: E402
                                QDoubleSpinBox, QTableWidget)
from material_studio.app import MaterialSystemPanel             # noqa: E402

app = QApplication.instance() or QApplication([])
panel = MaterialSystemPanel.__new__(MaterialSystemPanel)
panel.tbl_rb = QTableWidget()
panel._rb_matname = "mat_a"
panel._rb_pending = {}

# --- 1) _rb_apply_live_params: 真实销毁控件(shiboken6.delete, 精确复现
#        "already deleted", 而非只调 setRowCount(0)——后者在没跑事件循环时
#        只是 deleteLater, 不会立刻复现) ---
sp = QDoubleSpinBox()
sp_vec = QDoubleSpinBox()
panel._rb_spins = {"p1": sp}
panel._rb_vec_spins = {"p2": [sp_vec]}
shiboken6.delete(sp)
shiboken6.delete(sp_vec)

ent = {"addr": "0x1"}
data = {"meshes": [{"addr": "0x1", "mats": [{"name": "mat_a", "vars": [
    {"name": "p1", "value": "1.0"}, {"name": "p2", "value": "1,2,3"},
]}]}]}
MaterialSystemPanel._rb_apply_live_params(panel, ent, data)   # 不抛才算过
assert panel._rb_spins == {}, panel._rb_spins
assert panel._rb_vec_spins == {}, panel._rb_vec_spins

# --- 2) _rb_fill_mats 空材质分支要同步清掉两个缓存字典 ---
sp2 = QDoubleSpinBox()
panel._rb_spins = {"p1": sp2}
panel._rb_vec_spins = {"p2": [sp2]}
panel._rb_mats = []
panel.cmb_rb_mat = QComboBox()
panel._rb_sync_enabled = lambda: None
MaterialSystemPanel._rb_fill_mats(panel)
assert panel._rb_spins == {}, panel._rb_spins
assert panel._rb_vec_spins == {}, panel._rb_vec_spins

print("PASS: 实时预览参数缓存在控件被销毁/参数表清空后不再悬空")
