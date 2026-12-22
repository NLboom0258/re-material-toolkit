# -*- coding: utf-8 -*-
"""工具版本号(唯一来源)。

发布流程: 先把这里改成要发布的版本并提交, 再 `package.ps1 -Version X.Y.Z`
(打包脚本会核对两者一致, 不一致直接失败), GitHub Release 的 tag 用 `vX.Y.Z`。
"""
__version__ = "0.1.10"
