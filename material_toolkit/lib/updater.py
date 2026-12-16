# -*- coding: utf-8 -*-
"""检查 GitHub 上有没有新版本(只检查/提示, 不下载不替换)。

- 只认工具本体的 Release: tag 必须是 `vX.Y.Z`。同仓库还有插件的 `bridge-vX.Y.Z`,
  所以**不用** `releases/latest`(插件比工具晚发时它会指向插件), 而是拉列表自己挑。
  草稿 / 预发布跳过。按版本号比大小, 不是"不相等就算新版"。
- 网络走 urllib: Windows 上默认读系统代理(注册表 Internet 设置)和 HTTPS_PROXY 等环境变量;
  不支持 PAC 自动配置脚本, 这种情况可设 HTTPS_PROXY。
- 状态存 `~/.re-material-toolkit/update.json`(上次检查时间 / 跳过的版本 / 是否自动检查),
  不写安装目录。自动检查一天最多一次; 手动检查不受限制。
- 失败一律安静返回(没网、被限流都不打扰用户), 只有手动检查时才把原因给出来。

本模块不依赖 Qt, 便于离线测试(见 tests/test_updater.py)。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request

from .version import __version__

REPO = "NLboom0258/re-material-toolkit"
API = "https://api.github.com/repos/%s/releases?per_page=30" % REPO
RELEASES_PAGE = "https://github.com/%s/releases" % REPO
CHECK_INTERVAL = 24 * 3600
TIMEOUT = 8

_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_STATE = os.path.join(os.path.expanduser("~"), ".re-material-toolkit", "update.json")


class UpdateError(RuntimeError):
    pass


def parse_version(s):
    """'v0.1.8' / '0.1.8' -> (0, 1, 8); 不是 X.Y.Z 返回 None。"""
    m = _TAG_RE.match("v" + str(s).strip().lstrip("vV"))
    return tuple(int(x) for x in m.groups()) if m else None


def current_version():
    return __version__


def is_source_checkout():
    """从 git 源码运行(开发目录)? 这种情况只提示, 将来的一键更新也不会碰它。"""
    root = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    return os.path.isdir(os.path.join(root, ".git"))


def pick_latest(releases):
    """从 Release 列表里挑工具本体的最新正式版: {version, tag, name, url, body, asset} 或 None。"""
    best = None
    for r in releases or []:
        if r.get("draft") or r.get("prerelease"):
            continue
        tag = r.get("tag_name") or ""
        m = _TAG_RE.match(tag)          # 只认 vX.Y.Z; bridge-vX.Y.Z 等一律跳过
        if not m:
            continue
        v = tuple(int(x) for x in m.groups())
        if best is None or v > best["version"]:
            zips = [a for a in (r.get("assets") or [])
                    if str(a.get("name", "")).lower().endswith(".zip")]
            a = zips[0] if zips else None
            best = {
                "version": v,
                "tag": r["tag_name"],
                "name": r.get("name") or r["tag_name"],
                "url": r.get("html_url") or RELEASES_PAGE,
                "body": r.get("body") or "",
                "published": r.get("published_at") or "",
                "asset": None if a is None else {
                    "name": a.get("name"), "url": a.get("browser_download_url"),
                    "size": a.get("size"), "digest": a.get("digest")},
            }
    return best


def fetch_releases(timeout=TIMEOUT):
    req = urllib.request.Request(API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "re-material-toolkit/%s" % __version__,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise UpdateError("连不上 GitHub（%s）" % e) from e


def check(current=None, releases=None):
    """返回 {current, latest, newer: bool}; latest 为 pick_latest 的结果(可能为 None)。"""
    cur = parse_version(current or __version__)
    rel = fetch_releases() if releases is None else releases
    latest = pick_latest(rel)
    newer = bool(latest and cur and latest["version"] > cur)
    return {"current": cur, "latest": latest, "newer": newer}


# ---------------------------------------------------------------- 状态
def load_state(path=None):
    try:
        with open(path or _STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(d, path=None):
    p = path or _STATE
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except OSError:
        pass


def auto_enabled(state):
    return state.get("auto", True)


def due(state, now=None):
    """自动检查是否到时间(一天一次)。"""
    if not auto_enabled(state):
        return False
    return (now or time.time()) - float(state.get("last_check", 0) or 0) >= CHECK_INTERVAL


def is_skipped(state, latest):
    return bool(latest) and state.get("skip") == latest["tag"]


# ---------------------------------------------------------------- 一键更新
# 规则与应用逻辑见 update_apply.py(只用标准库, 应用阶段在工具退出后单独运行)。
from . import update_apply as UA  # noqa: E402

RESULT = os.path.join(os.path.dirname(_STATE), "update_result.json")


def install_root():
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def can_self_update(root=None):
    """(能否一键更新, 不能的原因)。只有带清单的发布包安装才行; 源码运行一律只提示。"""
    root = root or install_root()
    if os.path.isdir(os.path.join(root, ".git")):
        return False, "当前是从 git 源码运行, 请用 git pull 更新"
    if not os.path.isfile(os.path.join(root, UA.MANIFEST)):
        return False, "当前安装目录没有发布包清单(不是从发布包安装的), 请手动下载更新"
    return True, ""


def download(url, dest, progress=None, timeout=30):
    """流式下载到 dest; progress(已下载, 总字节) 可选。"""
    req = urllib.request.Request(url, headers={"User-Agent": "re-material-toolkit/%s" % __version__})
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except Exception as e:  # noqa: BLE001
        raise UpdateError("下载失败（%s）" % e) from e


def prepare(latest, overwrite_functions=False, progress=None, root=None):
    """下载 + 校验 + 解包 + 预演计划(不改安装目录)。返回 {payload, plan, ...}。"""
    root = root or install_root()
    ok, why = can_self_update(root)
    if not ok:
        raise UpdateError(why)
    a = latest.get("asset") or {}
    if not a.get("url"):
        raise UpdateError("这个 Release 没有发布包(zip)")
    work = os.path.join(root, UA.WORK_DIR)
    if os.path.isdir(work):
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    zp = os.path.join(work, a.get("name") or "release.zip")
    try:
        download(a["url"], zp, progress)
        UA.check_digest(zp, a.get("digest"))
        payload = os.path.join(work, "payload")
        new = UA.extract_package(zp, payload, ".".join(map(str, latest["version"])))
        cur = UA.load_manifest(root)
        plan = UA.make_plan(root, cur[1] if cur else {}, new, overwrite_functions)
    except (UA.UpdateFailed, UpdateError, OSError) as e:
        import shutil
        shutil.rmtree(work, ignore_errors=True)       # 失败不留任何东西
        raise UpdateError(str(e)) from e
    finally:
        try:
            os.remove(zp)
        except OSError:
            pass
    return {"root": root, "work": work, "payload": payload, "plan": plan,
            "from": cur[0] if cur else None, "to": latest["tag"]}


def launch_applier(prep, overwrite_functions=False, relaunch=True):
    """把应用脚本复制到暂存目录并启动(它会等当前进程退出再动手)。调用方随后应退出工具。"""
    import shutil
    import subprocess
    import sys
    script = os.path.join(prep["work"], "applier.py")
    shutil.copyfile(os.path.abspath(UA.__file__), script)
    try:
        os.remove(RESULT)
    except OSError:
        pass
    cmd = [sys.executable, script, "--root", prep["root"], "--payload", prep["payload"],
           "--pid", str(os.getpid()), "--result", RESULT]
    if overwrite_functions:
        cmd.append("--overwrite-functions")
    if relaunch:
        cmd.append("--relaunch")
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    # cwd 不能放在暂存目录里: Windows 不允许删除某进程的当前目录, 应用完会清理暂存目录
    subprocess.Popen(cmd, cwd=prep["root"], creationflags=flags, close_fds=True)


def cancel(prep):
    import shutil
    shutil.rmtree(prep["work"], ignore_errors=True)


def pop_result():
    """上次一键更新的结果(读后删除); 没有返回 None。"""
    try:
        with open(RESULT, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        os.remove(RESULT)
    except OSError:
        pass
    return d
