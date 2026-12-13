#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DMC5 游戏内冒烟测试：生成的 mmtr 被游戏实际加载使用后会不会让游戏崩溃。

用途: 改了 mmtr 生成逻辑(mmtr_nogen / mmtr_build / 预设 / pass 模板等)之后, 交付前确认
"产物进游戏不崩"。只管崩不崩, 不判断渲染效果对不对(效果仍需人工看)。
与 tests/ 的分工: tests/ 是离线回归(几秒, 不需要游戏, pytest 会自动收集);
本脚本要真的启动游戏、占屏幕几分钟, 所以放在 tools/, 不叫 test_*.py, 不进 pytest。
推荐顺序: 先跑完 tests/ 全部通过 → 再跑 `python tools/game_smoke.py --default`
(改动和某个具体材质有关时再加 `--mmat` 测那个材质)。不打进发布包。

前提: 已装 REFramework + REFramework.NET, 且 reframework/plugins/source/mmtr_bridge.cs
(本工具「实时预览」用的桥)能加载; 运行前游戏必须是关着的(脚本不接管运行中的游戏);
跑的时候不要用电脑(游戏会抢焦点/屏幕), 应在用户明确同意时才跑。

已知未处理(进标题页前**不一定**出现, 2026-12-13 的 8 次启动都没遇到):
  - 存档/保存机制相关的确认弹窗
  - 每日首次登录的金魂石登录奖励弹窗
  出现时脚本会在"等标题场景"阶段超时, 结果为"未判定"(退出码 2), 截图里能看到卡在哪。
  以后遇到再加自动确认(先看截图确认是哪种弹窗再定做法)。

流程（每个图形 API 各跑一遍）：
  1. 改 dmc5config.ini 的 TargetPlatform（DirectX11 / DirectX12）
  2. 启动游戏，等 REF 桥（mmtr_bridge.cs, 默认 :8899）上线、标题场景里出现玩家角色 mesh
  3. 把待测 mmtr + 一份"所有材质都改指到它"的 mdf2 写进 natives/x64/materialTemp/_smoke/
  4. 通过桥 /material apply 让该角色 mesh 换用这份 mdf2（每帧保持）
  5. 观察 N 秒：进程是否还在、有没有"致命的应用程序退出"窗口；最后用 /holds 确认对象仍挂着它
  6. 恢复：桥 restore → 关游戏 → 还原 ini → 删 _smoke 目录

不改游戏原有文件、不改存档、不动 Fluffy Mod Manager；异常中断后再次运行会先自动恢复。
只读不写用户的材质库（materials.json / sessions.json）。

用法:
  python tools/game_smoke.py --default                    # 测当前代码生成的默认材质
  python tools/game_smoke.py --mmat X.mmat.json           # 测某个材质资产
  python tools/game_smoke.py --mmtr X.mmtr.1808168797     # 测现成的 mmtr 文件
  选项: --api dx11 dx12（默认两个都跑） --observe 30 --game <游戏根>
  游戏根: --game > 环境变量 DMC5_GAME_ROOT > 在本机 Steam 库里自动找(读注册表 + libraryfolders.vdf)
退出码: 0=全部通过 1=有崩溃 2=流程没跑通(未判定)

实测要点(2026-12-13):
  - 判定崩溃看"致命的应用程序退出"弹窗, 不看进程: 该弹窗由 csrss.exe 弹出(不属于游戏
    进程), 弹出后游戏还会继续跑(标题页/CG 照常)。阳性对照(v0.1.7 的 ShadowStatic 缺 VS
    产物, 可用 `git archive 36aff9b` 重新生成)在 DX11 下替换后 1s 内即弹出
    createInputLayout failed —— 运行时替换和游戏自己加载一样能触发这类崩溃。
  - 不要不带过滤地查询场景全部 mesh(/identity go=""): 刚进标题页时会让游戏访问违规退出;
    按名字过滤(pl0)则没问题。桥上线后先静置 ~45s 再查询。
  - 标题页挂机一段时间会自动播 M1 开场 CG(实时演算, 播完回标题页, 循环)。当前节奏
    (≈52s 替换 + 30s 观察)在 CG 开始前完成; 观察更久需要先在标题页按键确认。
  - 结束时自动关闭本轮新出现的错误弹窗; 启动前已存在的弹窗不计入、不动。
"""
from __future__ import annotations

import argparse
import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
from ctypes import wintypes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from material_toolkit.lib import rbridge as rb  # noqa: E402
from material_toolkit.lib import psession as ps  # noqa: E402
from material_toolkit.lib import mdf2 as mdf2lib  # noqa: E402

STEAM_DIR_NAME = "Devil May Cry 5"   # 游戏根不写死, 见 find_game_root()
EXE = "DevilMayCry5.exe"
INI = "dmc5config.ini"
INI_BAK = INI + ".mmtr_smoke.bak"         # 中断恢复用（正常结束后删除）
SMOKE_REL = ps.TEMP_DIR + "/_smoke"       # 相对 natives/x64
MMTR_VER = ".1808168797"
API_VALUE = {"dx11": "DirectX11", "dx12": "DirectX12"}

user32 = ctypes.WinDLL("user32", use_last_error=True)
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
WM_CLOSE = 0x0010


# ---------------------------------------------------------------- 游戏根目录
def _steam_libraries():
    """本机所有 Steam 库目录(读注册表里的 Steam 安装位置 + steamapps/libraryfolders.vdf)。"""
    roots = []
    try:
        import winreg
        for hive, key, val in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                               (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    roots.append(os.path.normpath(winreg.QueryValueEx(k, val)[0]))
            except OSError:
                pass
    except ImportError:
        pass
    libs = []
    for r in dict.fromkeys(roots):
        libs.append(r)
        vdf = os.path.join(r, "steamapps", "libraryfolders.vdf")
        try:
            txt = open(vdf, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
            libs.append(os.path.normpath(m.group(1).replace("\\\\", "\\")))
    return list(dict.fromkeys(libs))


def find_game_root(arg=None):
    """--game > 环境变量 DMC5_GAME_ROOT > 在 Steam 库里找。返回 (路径, 来源) 或 (None, 原因)。"""
    def ok(p):
        return p and os.path.isfile(os.path.join(p, EXE))
    if arg:
        return (arg, "--game") if ok(arg) else (None, "--game 指定的目录里没有 %s: %s" % (EXE, arg))
    env = os.environ.get("DMC5_GAME_ROOT")
    if env:
        return (env, "DMC5_GAME_ROOT") if ok(env) else (None, "DMC5_GAME_ROOT 目录里没有 %s: %s" % (EXE, env))
    for lib in _steam_libraries():
        p = os.path.join(lib, "steamapps", "common", STEAM_DIR_NAME)
        if ok(p):
            return p, "Steam 库自动查找"
    return None, "找不到游戏目录: 请用 --game <游戏根> 或设置环境变量 DMC5_GAME_ROOT"


# ---------------------------------------------------------------- 日志
class Log:
    def __init__(self, d):
        self.dir = d
        os.makedirs(d, exist_ok=True)
        self.f = open(os.path.join(d, "log.txt"), "a", encoding="utf-8")

    def __call__(self, *a):
        s = time.strftime("[%H:%M:%S] ") + " ".join(str(x) for x in a)
        print(s, flush=True)
        self.f.write(s + "\n")
        self.f.flush()

    def shot(self, tag):
        try:
            from PIL import ImageGrab
            im = ImageGrab.grab(all_screens=True)
            im.thumbnail((1600, 1600))
            p = os.path.join(self.dir, "%s_%s.jpg" % (time.strftime("%H%M%S"), tag))
            im.convert("RGB").save(p, quality=70)
            return p
        except Exception as e:  # noqa: BLE001
            self("截图失败:", e)
            return None


# ---------------------------------------------------------------- 进程 / 窗口
def game_pids():
    r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq " + EXE, "/FO", "CSV", "/NH"],
                       capture_output=True, text=True, errors="replace")
    out = []
    for line in r.stdout.splitlines():
        m = re.match(r'"([^"]+)","(\d+)"', line.strip())
        if m and m.group(1).lower() == EXE.lower():
            out.append(int(m.group(2)))
    return out


def _text(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    b = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, b, n + 1)
    return b.value


def _cls(hwnd):
    b = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, b, 256)
    return b.value


def windows_of(pids):
    """[(hwnd, class, title, visible)] 属于这些进程的顶层窗口。"""
    out, want = [], set(pids)

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in want:
            out.append((hwnd, _cls(hwnd), _text(hwnd), bool(user32.IsWindowVisible(hwnd))))
        return True
    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def dialog_text(hwnd):
    parts = []

    def cb(h, _):
        t = _text(h)
        if t:
            parts.append(t)
        return True
    user32.EnumChildWindows(hwnd, WNDENUMPROC(cb), 0)
    return " | ".join(parts)


_BASELINE_DLGS = set()   # 启动前就已存在的同类弹窗(不算本轮的)


def _exe_dialogs():
    """所有可见的、标题以 DevilMayCry5.exe 开头的 #32770 弹窗。

    "致命的应用程序退出"(FatalAppExit 硬错误)由 **csrss.exe** 弹出, 不属于游戏进程,
    游戏退出后也会一直留着 —— 所以不能按游戏 PID 找窗口(实测按 PID 找会漏掉)。
    另外弹出后游戏可能还会继续跑一段(标题页/CG 照常), 不能靠进程是否退出判断。
    """
    out = []

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and _cls(hwnd) == "#32770":
            t = _text(hwnd)
            if t.lower().startswith(EXE.lower()):
                out.append((hwnd, t))
        return True
    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def snapshot_dialogs():
    _BASELINE_DLGS.clear()
    _BASELINE_DLGS.update(h for h, _ in _exe_dialogs())


def fatal_dialog(pids=None):
    """本轮新出现的游戏错误弹窗：返回 (标题, 正文) 或 None。pids 仅为兼容旧调用。"""
    for hwnd, title in _exe_dialogs():
        if hwnd not in _BASELINE_DLGS:
            return title, dialog_text(hwnd)
    for hwnd, cls, title, vis in windows_of(pids or []):   # 游戏自己弹的其它对话框
        if cls == "#32770" and vis and hwnd not in _BASELINE_DLGS:
            return title, dialog_text(hwnd)
    return None


def close_new_dialogs(log):
    """关掉本轮新出现的错误弹窗(点"确定"), 让屏幕恢复原样。"""
    BM_CLICK = 0x00F5
    for hwnd, title in _exe_dialogs():
        if hwnd in _BASELINE_DLGS:
            continue
        btns = []

        def cb(h, _):
            if _cls(h) == "Button":
                btns.append(h)
            return True
        user32.EnumChildWindows(hwnd, WNDENUMPROC(cb), 0)
        for b in btns[:1]:
            user32.SendMessageTimeoutW(b, BM_CLICK, 0, 0, 0x0002, 2000, None)
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        time.sleep(1)
        still = user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd)
        log("关闭错误弹窗 %r: %s" % (title, "失败(请手动关)" if still else "已关闭"))


def main_window(pids):
    for hwnd, cls, title, vis in windows_of(pids):
        if vis and cls != "#32770" and title:
            return hwnd
    return None


# ---------------------------------------------------------------- ini / 清理（可恢复）
def set_platform(game, value, log):
    p = os.path.join(game, INI)
    data = open(p, "rb").read()
    bak = os.path.join(game, INI_BAK)
    if not os.path.exists(bak):
        with open(bak, "wb") as f:
            f.write(data)
    new, n = re.subn(rb"(?m)^(TargetPlatform=)[^\r\n]*", rb"\g<1>" + value.encode(), data)
    if n != 1:
        raise RuntimeError("%s 里找不到唯一的 TargetPlatform= 行" % INI)
    with open(p, "wb") as f:
        f.write(new)
    log("ini: TargetPlatform=%s" % value)


def restore_all(game, log):
    """还原 ini、删 _smoke 目录。可重复调用（也用于上次中断后的恢复）。"""
    bak = os.path.join(game, INI_BAK)
    if os.path.exists(bak):
        shutil.copyfile(bak, os.path.join(game, INI))
        os.remove(bak)
        log("ini 已还原")
    d = smoke_dir(game)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        log("已删除", d)


def smoke_dir(game):
    return os.path.join(ps.temp_root(game), "_smoke")


# ---------------------------------------------------------------- 待测 mmtr
def build_mmtr(args, log):
    if args.mmtr:
        return open(args.mmtr, "rb").read(), os.path.basename(args.mmtr)
    from material_toolkit.lib import mmtr_nogen as NG
    if args.mmat:
        from material_toolkit.lib import material_asset as MA
        a = MA.MaterialAsset.load(args.mmat)
        tmpl = a.template.get("pass_template") or "deferred_std"
        pas = "Forward" if tmpl.startswith("forward") else "Deferred"
        vo = "full" if getattr(a, "lighting_mode", "") == "custom" else "offset"
        data, rep = NG.build(a.shading_source or "", pas, tmpl, inputs=a.inputs,
                             extra=a.shading_extra, vo_kind=vo)
        name = os.path.basename(args.mmat)
    else:
        from material_toolkit.lib import material_pass as MP
        data, rep = NG.build(MP.default_material("deferred_std"), "Deferred", "deferred_std")
        name = "default(deferred_std)"
    log("已生成 mmtr: %s, %d B, vs_gen_failed=%s" % (name, len(data), rep.get("vs_gen_failed")))
    return data, name


def read_mdf2(game, rel):
    p = ps.mdf2_abs(game, rel)
    if os.path.exists(p):
        return open(p, "rb").read()
    from material_toolkit.lib import pakio
    data = pakio.read_resource(game, rel)
    if data is None:
        raise RuntimeError("磁盘和 pak 都找不到 mdf2: %s" % rel)
    return data


def stage_files(game, mdf2_rel, mmtr_bytes, tag, log):
    """写 mmtr + 改指后的 mdf2 到 _smoke 目录。返回 mdf2 的桥用相对路径。"""
    d = smoke_dir(game)
    os.makedirs(d, exist_ok=True)
    stamp = "%s_%s" % (tag, time.strftime("%H%M%S"))     # 每次新路径（引擎按路径缓存）
    mmtr_logical = "%s/smoke_%s.mmtr" % (SMOKE_REL, stamp)
    with open(os.path.join(d, "smoke_%s.mmtr%s" % (stamp, MMTR_VER)), "wb") as f:
        f.write(mmtr_bytes)
    src = os.path.join(d, "_src_%s.mdf2%s" % (stamp, ps.MDF2_EXT))
    with open(src, "wb") as f:
        f.write(read_mdf2(game, mdf2_rel))
    m = mdf2lib.Mdf2.load(src)
    os.remove(src)
    from material_toolkit.lib.mmtr import Mmtr
    from material_toolkit.lib.sync import sync_mdf2
    has_um = bool(Mmtr.from_bytes(mmtr_bytes).cbuffer_members("UserMaterial"))
    for mat in m.materials:
        mat.mmtr_path = mmtr_logical
        if has_um:   # 同"换母材质": 按新 mmtr 的 UserMaterial 对齐参数, 多余的丢弃
            sync_mdf2(m, Mmtr.from_bytes(mmtr_bytes), prune=True, materials=mat.name)
        else:        # 新 mmtr 没有参数表 -> 参数全部丢弃
            mat.properties = []
    m.save(os.path.join(d, "smoke_%s.mdf2%s" % (stamp, ps.MDF2_EXT)))
    log("已写入 %d 个材质都改指到 %s" % (len(m.materials), mmtr_logical))
    return "%s/smoke_%s.mdf2" % (SMOKE_REL, stamp)


# ---------------------------------------------------------------- 单轮
class Result:
    def __init__(self, api):
        self.api, self.status, self.detail = api, "未判定", ""


def wait(seconds, pids_ref, log, every=2.0):
    """等 seconds 秒，期间检查崩溃；返回 None 或 崩溃描述。"""
    end = time.time() + seconds
    while time.time() < end:
        crash = check_crash(pids_ref, log)
        if crash:
            return crash
        time.sleep(every)
    return None


def check_crash(pids_ref, log):
    pids = game_pids()
    if pids:
        pids_ref[:] = pids
    dlg = fatal_dialog(pids_ref)
    if dlg:
        log.shot("dialog")
        return "错误对话框: %s — %s" % dlg
    if not pids:
        return "游戏进程已退出"
    return None


def addr_int(v):
    """桥返回的对象地址统一成 int。/identity 给 "0x1FA..."，/holds 给不带 0x 的
    十六进制 "1FA..."（实测）——两者都按十六进制解析。"""
    if v is None:
        return None
    if isinstance(v, int):
        return v
    s = str(v).strip()
    if s.lower().startswith("0x"):
        s = s[2:]
    try:
        return int(s, 16)
    except ValueError:
        return None


def path_key(p):
    s = ps.norm_rel(p or "").lower()
    return s[:-len(ps.MDF2_EXT)] if s.endswith(ps.MDF2_EXT) else s


def hold_of(target):
    """/holds 里该对象的保持项(None = 找不到)。权威: 和 GUI 判断"对象是否被重载"用的同一个口子。
    (/material info 按 addr 查实测会"无命中"，不可靠，不用它。)"""
    want = addr_int(target["addr"])
    for x in rb.holds().get("holdDetail") or []:
        if "ticks" not in x and addr_int(x.get("addr")) == want:
            return x
    return None


def pick_target(log, go_filter="pl0"):
    """按 GameObject 名子串查(默认 pl0 = pl0000/0100/0300/0800 玩家角色)。

    不做全量枚举: go="" 会遍历整个场景的 Mesh 组件, 场景刚切换时去碰
    正在构建的对象, 实测会让游戏访问违规退出; 按名过滤调用量小得多。
    """
    d = rb.identity(go=go_filter, limit=64)
    ms = [m for m in (d.get("meshes") or []) if m.get("mdf2Path") and m.get("addr")]
    players = [m for m in ms if (m.get("go") or "").lower().startswith("pl0")
               and m.get("matCount")]
    if not players and ms:
        log("查到 %d 个 mesh 但无玩家角色, 例: %s" % (len(ms), "; ".join(
            "%s|%s" % (m.get("go"), m.get("meshPath")) for m in ms[:6])))
    return players, ms


def run_once(args, api, mmtr_bytes, log):
    res = Result(api)
    game = args.game
    pids = []
    target = None
    try:
        set_platform(game, API_VALUE[api], log)
        snapshot_dialogs()
        if _BASELINE_DLGS:
            log("注意: 启动前已有 %d 个游戏错误弹窗(不计入本轮)" % len(_BASELINE_DLGS))
        log("启动游戏 (%s)" % api)
        subprocess.Popen([os.path.join(game, EXE)], cwd=game)
        # 1) 等桥上线（期间可能卡在开场弹窗）
        t0, last_shot = time.time(), 0
        while True:
            crash = check_crash(pids, log) if pids or time.time() - t0 > 30 else None
            if not pids:
                pids = game_pids()
            if crash:
                res.status, res.detail = "崩溃", "启动阶段 " + crash
                return res
            if rb.alive(timeout=2.0):
                break
            if time.time() - last_shot > 20:
                log.shot("boot")
                last_shot = time.time()
            if time.time() - t0 > args.boot_timeout:
                log.shot("boot_timeout")
                res.detail = "桥 %ds 内没上线（插件没加载？）" % args.boot_timeout
                return res
            time.sleep(2)
        log("桥已上线 (%.0fs)" % (time.time() - t0))
        # 1b) 等游戏主窗口出现, 再静置 warmup 秒 —— 期间**不调桥**。
        #     /identity 会枚举场景组件并调用引擎方法; 场景没就绪时去碰半初始化对象
        #     会让游戏访问违规直接退出(实测: 启动后 ~40s 内轮询 identity 把游戏弄崩)。
        while main_window(pids or game_pids()) is None:
            crash = check_crash(pids, log)
            if crash:
                res.status, res.detail = "崩溃", "等待主窗口时 " + crash
                return res
            if time.time() - t0 > args.boot_timeout:
                log.shot("window_timeout")
                res.detail = "%ds 内游戏主窗口没出现" % args.boot_timeout
                return res
            time.sleep(2)
        log("游戏窗口已出现 (%.0fs)，静置 %ds 不调桥" % (time.time() - t0, args.warmup))
        t_w, last_shot = time.time(), 0
        while time.time() - t_w < args.warmup:
            crash = check_crash(pids, log)
            if crash:
                res.status, res.detail = "崩溃", "静置期间(未替换) " + crash
                return res
            if time.time() - last_shot > 20:
                log.shot("warmup")
                last_shot = time.time()
            time.sleep(2)
        # 2) 等标题场景里出现玩家角色 mesh
        t1, last_shot = time.time(), 0
        while True:
            crash = check_crash(pids, log)
            if crash:
                res.status, res.detail = "崩溃", "等待标题场景时 " + crash
                return res
            try:
                players, allm = pick_target(log)
            except rb.BridgeError as e:
                players, allm = [], []
                log("identity:", e)
            if players:
                break
            if allm is not None and not allm:
                log("identity: 没有名字含 pl0 的 mesh")
            if time.time() - last_shot > 20:
                log.shot("wait_title")
                last_shot = time.time()
            if time.time() - t1 > args.title_timeout:
                log.shot("title_timeout")
                res.detail = ("%ds 内场景里没有玩家角色 mesh（卡在弹窗？）；场景 mesh 数 %d"
                              % (args.title_timeout, len(allm)))
                return res
            time.sleep(10)          # 低频查询, 尽量少碰引擎
        log("场景就绪 (%.0fs)，玩家 mesh: %s" % (time.time() - t1, ", ".join(
            "%s[%s]" % (m.get("go"), m.get("mdf2Path")) for m in players[:8])))
        target = max(players, key=lambda m: int(m.get("matCount") or 0))   # 材质最多 ≈ 身体
        log("目标: go=%s addr=%s mdf2=%s" % (target["go"], target["addr"], target["mdf2Path"]))
        if wait(args.settle, pids, log):
            res.status, res.detail = "崩溃", "替换前（游戏自身加载阶段）"
            return res
        # 3) 写文件 + 替换
        rel = stage_files(game, target["mdf2Path"], mmtr_bytes, api, log)
        log.shot("before_apply")
        try:
            d = rb.material(target["go"], "apply", mdf=rel, addr=target["addr"], keep=True)
            ok = bool((d.get("meshes") or [{}])[0].get("ok")) and not d.get("err")
            log("apply:", "ok" if ok else (d.get("err") or d.get("meshes")),
                "| 返回:", str(d)[:400])
            if not ok:
                res.detail = "apply 没成功: %s" % (d.get("err") or d.get("meshes"))
                return res
        except rb.BridgeError as e:
            log("apply 请求异常:", e)
        crash = wait(5, pids, log)
        if not crash:
            log.shot("after_apply")
            try:
                h0 = hold_of(target)
                log("替换 5s 后: cur=%s" % (h0 or {}).get("curPath"))
            except rb.BridgeError as e:
                log("替换 5s 后查询失败:", e)
        # 4) 观察
        crash = crash or wait(args.observe, pids, log)
        log.shot("after_observe")
        if crash:
            res.status, res.detail = "崩溃", "替换后 " + crash
            return res
        try:
            h = hold_of(target)
            if not h:
                res.detail = "观察结束但 /holds 里找不到目标对象（被游戏重载？）"
                return res
            same = path_key(h.get("curPath")) == path_key(rel)
            log("holds: ok=%s dead=%s cur=%s" % (h.get("ok"), h.get("dead"), h.get("curPath")))
            if same and h.get("ok") and not h.get("dead"):
                res.status, res.detail = "通过", "对象持续使用待测材质 %ds 未崩溃" % args.observe
            else:
                res.detail = "对象状态异常: ok=%s dead=%s cur=%s" % (
                    h.get("ok"), h.get("dead"), h.get("curPath"))
        except rb.BridgeError as e:
            res.detail = "观察结束后桥不可用: %s" % e
        return res
    finally:
        shutdown(game, pids, target, log)
        close_new_dialogs(log)
        restore_all(game, log)


def shutdown(game, pids, target, log):
    pids = game_pids() or pids
    if not pids:
        return
    if target is not None and rb.alive(timeout=2.0):
        try:
            rb.material(target["go"], "restore", addr=target["addr"])
            log("已 restore 原 mdf2")
        except rb.BridgeError:
            pass
    dlg = fatal_dialog(pids)
    hwnd = None if dlg else main_window(pids)
    if hwnd:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        log("已请求关闭游戏窗口")
        for _ in range(30):
            if not game_pids():
                break
            time.sleep(1)
    left = game_pids()
    if left:
        for pid in left:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        log("强制结束游戏进程", left)
        for _ in range(15):
            if not game_pids():
                break
            time.sleep(1)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--default", action="store_true", help="当前代码生成的默认材质")
    g.add_argument("--mmat", help="材质资产 .mmat.json")
    g.add_argument("--mmtr", help="现成的 mmtr 文件")
    ap.add_argument("--api", nargs="+", choices=list(API_VALUE), default=["dx11", "dx12"])
    ap.add_argument("--game", default=None,
                    help="游戏根目录(缺省: 环境变量 DMC5_GAME_ROOT, 再缺省: 在 Steam 库里自动找)")
    ap.add_argument("--observe", type=int, default=30, help="替换后观察秒数")
    ap.add_argument("--settle", type=int, default=5, help="场景就绪后先等几秒再替换")
    ap.add_argument("--warmup", type=int, default=45, help="主窗口出现后静置几秒(不调桥)")
    ap.add_argument("--boot-timeout", type=int, default=240)
    ap.add_argument("--title-timeout", type=int, default=180)
    ap.add_argument("--logdir", default=os.path.join(os.environ.get("TEMP", "."), "mmtr_smoke"))
    args = ap.parse_args()

    log = Log(os.path.join(args.logdir, time.strftime("%Y%m%d_%H%M%S")))
    game, how = find_game_root(args.game)
    if not game:
        log(how)
        return 2
    args.game = game
    log("游戏目录: %s (%s)" % (game, how))
    if game_pids():
        log("游戏已在运行——为避免打断你，本脚本不会接管运行中的游戏。请先关闭游戏。")
        return 2
    restore_all(args.game, log)        # 上次中断的残留
    mmtr_bytes, name = build_mmtr(args, log)
    results = []
    for api in args.api:
        log("===== %s / %s =====" % (api, name))
        r = run_once(args, api, mmtr_bytes, log)
        log("结果 %s: %s %s" % (api, r.status, r.detail))
        results.append(r)
    log("===== 汇总 (%s) =====" % name)
    for r in results:
        log("  %-5s %s  %s" % (r.api, r.status, r.detail))
    log("日志/截图:", log.dir)
    if any(r.status == "崩溃" for r in results):
        return 1
    return 0 if all(r.status == "通过" for r in results) else 2


if __name__ == "__main__":
    sys.exit(main())
