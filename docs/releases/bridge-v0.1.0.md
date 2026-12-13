**MMTR Bridge v0.1.0** —— Material Studio 的 REFramework 侧运行桥：在游戏内开一个本地 HTTP 服务（默认 `8899`），工具的「实时预览」页通过它勾选对象、按「mesh + 原 mdf2」建具名工作副本，实时调参 / 换母材质 / 换贴图，再把结果导出成可直接使用的 mod。

**本包只含插件源码，不含 REFramework 的 .NET 运行时（C# API）。插件版本独立于工具本体（自 v0.1.0 起）。**

## 前置条件（必须）

需要 **REFramework 夜间构建（nightly）+ C# API**。检查游戏根目录里这些文件存在：

​```
reframework/plugins/REFramework.NET.dll
reframework/plugins/REFramework.NET.runtimeconfig.json
reframework/plugins/Ijwhost.dll
reframework/plugins/managed/dependencies/Hexa.NET.ImGui.dll
​```

缺任何一个，插件都不会被加载：游戏内 REF 菜单里不会出现「MMTR Bridge」，工具的「连接」也永远失败（此时工具仍可离线编辑 mdf2 / mmtr）。

## 安装

**Fluffy Mod Manager**：把 `mmtr_bridge-0.1.0.zip` 放进 `DMC5/Mods/`（或用 Add mod 导入），在列表里启用。

**手动**：把 zip 解压到游戏根目录，得到：

​```
<游戏根>/modinfo.ini
<游戏根>/reframework/plugins/source/mmtr_bridge.cs
​```

为什么只有 `.cs`：nightly 会热编译 `reframework/plugins/source/*.cs`，改完只需重启游戏（watcher 只监视、不重载）。

## 使用

1. 启动游戏 → REF 菜单 →「**MMTR Bridge**」页 → **Start**（默认端口 `8899`；改端口后点 **Apply** 生效，页面上还有运行日志）。
2. 打开工具的「实时预览」页 → **连接**（状态变「已连接」）。
3. 勾选对象 → 建具名工作副本 → 改参数 / 换母材质 / 编辑贴图槽，改动即时生效。
4. 端口会写到 `<游戏根>/reframework/data/mmtr_bridge_port.txt`，工具连接时自动读取；游戏内改过端口也不用改工具侧配置。

## 排错

- **插件列表里没有「MMTR Bridge」**：C# API 缺失或版本不匹配（见「前置条件」）；看 `reframework` 日志里 `[mmtr_bridge]` 开头的行。
- **工具连不上**：先确认游戏内已点 Start、两边端口一致；再排查端口占用 / 安全软件拦截本地回环。
- **材质显示成默认方格**：多发生在**暂停时**（ESC 菜单）切换母材质或副本 —— 新编译的母材质是全新资源路径，暂停期间引擎不会加载；恢复游戏后生效。
- **改了端口工具还连旧端口**：确认 `reframework/data/mmtr_bridge_port.txt` 已更新，然后在工具里重新连接。

## 版本

- 插件自 **v0.1.0** 起使用**独立版本号**，不再跟随工具本体（工具 v0.1.5 ≠ 插件 v0.1.5）。只有插件源码变化才会升版，工具发版不会重复发布一份没变的插件。
- 本版与工具 **v0.1.5** 配套（首个带「实时预览」的工具版本）。

## 说明

- **仅适用于 Devil May Cry 5**（其他 RE Engine 游戏未适配 / 未验证）。
- **不含 C# API**：`REFramework.NET.dll`、`managed/dependencies/*`、`Ijwhost.dll` 属于 REF 本体、与 REF 版本绑定；mod 管理器在禁用 / 卸载时会删掉该 mod 装过的所有文件 —— 把 API 打进 mod，卸载就会连带废掉其他所有 C# 插件。
- 与工具本体同以 **GPL-3.0** 分发；非官方，与 Capcom 无关联；**不含**任何游戏原始资产。
- 插件以 C# 源码形式发布：包内 `reframework/plugins/source/mmtr_bridge.cs` 即完整源码，由 REFramework.NET 在游戏启动时编译，没有另外的二进制。
