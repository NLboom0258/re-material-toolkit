# -*- coding: utf-8 -*-
"""一键更新的核心: 发布包清单 / 解包校验 / 更新计划 / 应用(带备份与回滚)。

**只用标准库**: 应用阶段会把本文件复制到暂存目录, 等工具退出后用同一个 Python 单独运行
(工具运行时 bin/ 里的 dll 被占用, 不能在进程内替换)。

文件分三类:
  - 官方文件: 发布包清单(release_manifest.json)里列出的文件。
  - 函数库自带函数: 官方文件中 `material_toolkit/functions/` 下的(用户可在 GUI 里改)。
  - 用户文件: 清单里没有的(自己加的函数、杂项) —— **任何情况下都不碰**。

更新规则(旧清单 = 当前安装目录里的 release_manifest.json, 新清单 = 新发布包里的):
  - 新版有、本地没有              -> 新增
  - 本地 == 新版                  -> 跳过
  - 本地 == 旧版(没被改过)         -> 替换
  - 本地被改过(或旧清单里没有它):
      函数库自带函数: 默认保留本地版本; 选了"覆盖自带函数"才替换(先备份)
      其它官方文件:   备份后替换(程序文件必须和版本一致, 不支持本地改程序文件)
  - 旧版有、新版删了: 没被改过 -> 删除(先备份); 改过 -> 保留
被替换/删除的文件全部先移到 `update_backup/<旧>-to-<新>_<时间>/`, 任一步失败就按日志回滚。

用法(应用阶段, 由 GUI 启动):
  python applier.py --root <安装目录> --payload <解包目录> [--pid N] [--overwrite-functions]
                    [--result <结果json>] [--relaunch]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile

SCHEMA = "re-material-toolkit-release/v1"
PRODUCT = "re-material-toolkit"
MANIFEST = "release_manifest.json"
FUNCTIONS_PREFIX = "material_toolkit/functions/"
WORK_DIR = ".update"            # 安装目录下: 下载 / 解包暂存
BACKUP_DIR = "update_backup"    # 安装目录下: 每次更新的备份(保留最近 2 次)
_SKIP_DIRS = {"__pycache__", WORK_DIR, BACKUP_DIR, ".git"}


class UpdateFailed(RuntimeError):
    pass


# ---------------------------------------------------------------- 清单
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(root, version):
    files = []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in _SKIP_DIRS)
        for fn in sorted(fns):
            if fn.endswith((".pyc", ".pyo")):
                continue
            p = os.path.join(dp, fn)
            rel = os.path.relpath(p, root).replace("\\", "/")
            if rel == MANIFEST:
                continue
            files.append({"path": rel, "size": os.path.getsize(p), "sha256": sha256_file(p)})
    return {"schema": SCHEMA, "product": PRODUCT, "version": str(version), "files": files}


def write_manifest(root, version):
    m = build_manifest(root, version)
    with open(os.path.join(root, MANIFEST), "w", encoding="utf-8", newline="\n") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    return m


def _check_manifest(m, where):
    if not isinstance(m, dict) or m.get("schema") != SCHEMA or m.get("product") != PRODUCT:
        raise UpdateFailed("清单格式不对: %s" % where)
    out = {}
    for r in m.get("files") or []:
        rel = safe_rel(r.get("path") or "")
        if rel == MANIFEST or not isinstance(r.get("size"), int) or len(r.get("sha256") or "") != 64:
            raise UpdateFailed("清单条目无效: %s" % r.get("path"))
        if rel.lower() in {k.lower() for k in out}:
            raise UpdateFailed("清单里有重复路径: %s" % rel)
        out[rel] = r
    return out


def load_manifest(root):
    """安装目录的清单 -> (version, {rel: record}); 没有清单返回 None。"""
    p = os.path.join(root, MANIFEST)
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        m = json.load(f)
    return m.get("version"), _check_manifest(m, p)


def safe_rel(rel):
    """包内相对路径必须老实: 不许绝对路径 / .. / 盘符 / 设备名 / 非法字符。"""
    rel = str(rel).replace("\\", "/")
    parts = rel.split("/")
    bad = '<>:"|?*'
    for part in parts:
        if (not part or part in (".", "..") or any(c in bad or ord(c) < 32 for c in part)
                or part[-1] in ". " or part.split(".")[0].upper() in
                {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)}
                | {"LPT%d" % i for i in range(1, 10)}):
            raise UpdateFailed("包内路径不合法: %r" % rel)
    return "/".join(parts)


# ---------------------------------------------------------------- 下载后: 校验 + 解包
def check_digest(path, digest):
    """digest 形如 'sha256:<hex>'(GitHub Release 资产自带)。"""
    algo, _, want = str(digest or "").partition(":")
    if algo.lower() != "sha256" or len(want) != 64:
        raise UpdateFailed("发布包没有可用的 SHA-256 校验值(%r)" % digest)
    got = sha256_file(path)
    if got.lower() != want.lower():
        raise UpdateFailed("下载的文件校验失败(SHA-256 不一致), 可能下载不完整, 请重试")


def extract_package(zip_path, dest, expect_version):
    """解包到 dest 并逐文件校验; 返回新版 {rel: record}。任何不符都失败, 不留半成品。"""
    if os.path.exists(dest):
        shutil.rmtree(dest)
    os.makedirs(dest)
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = [i for i in z.infolist() if not i.is_dir()]
            # 兼容"zip 里多套一层目录"的打法
            tops = {i.filename.replace("\\", "/").split("/")[0] for i in names}
            prefix = ""
            if len(tops) == 1 and all("/" in i.filename.replace("\\", "/") for i in names):
                prefix = tops.pop() + "/"
            mi = [i for i in names if i.filename.replace("\\", "/") == prefix + MANIFEST]
            if not mi:
                raise UpdateFailed("发布包里没有文件清单(%s), 不是支持一键更新的版本" % MANIFEST)
            m = json.loads(z.read(mi[0]).decode("utf-8"))
            files = _check_manifest(m, "发布包")
            if str(m.get("version")) != str(expect_version):
                raise UpdateFailed("发布包版本(%s)与 Release(%s)不一致"
                                   % (m.get("version"), expect_version))
            seen = set()
            for i in names:
                rel = i.filename.replace("\\", "/")
                if not rel.startswith(prefix):
                    raise UpdateFailed("包内路径不合法: %r" % rel)
                rel = safe_rel(rel[len(prefix):])
                if rel == MANIFEST:
                    continue
                rec = files.get(rel)
                if rec is None or i.file_size != rec["size"]:
                    raise UpdateFailed("发布包里有清单外/大小不符的文件: %s" % rel)
                if rel in seen:
                    raise UpdateFailed("发布包里有重复文件: %s" % rel)
                seen.add(rel)
                out = os.path.join(dest, *rel.split("/"))
                os.makedirs(os.path.dirname(out), exist_ok=True)
                with z.open(i) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                if sha256_file(out) != rec["sha256"]:
                    raise UpdateFailed("解包后文件校验失败: %s" % rel)
            if seen != set(files):
                raise UpdateFailed("发布包不完整, 缺少: %s" % ", ".join(sorted(set(files) - seen)[:5]))
            with open(os.path.join(dest, MANIFEST), "w", encoding="utf-8", newline="\n") as f:
                json.dump(m, f, ensure_ascii=False, indent=1)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return files


# ---------------------------------------------------------------- 计划
def _local_hash(root, rel):
    p = os.path.join(root, *rel.split("/"))
    return sha256_file(p) if os.path.isfile(p) else None


def make_plan(root, old, new, overwrite_functions=False):
    """old/new: {rel: record}(old 可为 {}, 表示安装目录没有清单)。返回动作清单(dict of lists)。"""
    p = {"add": [], "replace": [], "replace_modified": [], "keep_functions": [],
         "remove": [], "keep_removed": [], "unchanged": 0}
    for rel, rec in new.items():
        cur = _local_hash(root, rel)
        if cur is None:
            p["add"].append(rel)
        elif cur == rec["sha256"]:
            p["unchanged"] += 1
        elif rel in old and cur == old[rel]["sha256"]:
            p["replace"].append(rel)
        elif rel.startswith(FUNCTIONS_PREFIX) and not overwrite_functions:
            p["keep_functions"].append(rel)
        else:
            p["replace_modified"].append(rel)
    for rel, rec in old.items():
        if rel in new:
            continue
        cur = _local_hash(root, rel)
        if cur is None:
            continue
        (p["remove"] if cur == rec["sha256"] else p["keep_removed"]).append(rel)
    for k in p:
        if isinstance(p[k], list):
            p[k].sort()
    return p


def plan_changes(plan):
    return len(plan["add"]) + len(plan["replace"]) + len(plan["replace_modified"]) + len(plan["remove"])


# ---------------------------------------------------------------- 应用(带回滚)
def _move(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    for attempt in range(20):            # 刚退出的进程可能还短暂占着文件
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.5)


def apply_plan(root, payload, plan, backup, log=print, _fail_after=None):
    """按计划改安装目录; 失败则回滚到原样并抛出。最后写入新清单。"""
    journal = []      # (动作, 目标, 备份位置)

    def fs(rel, base):
        return os.path.join(base, *rel.split("/"))
    try:
        steps = ([("remove", r) for r in plan["remove"]]
                 + [("put", r) for r in plan["replace"] + plan["replace_modified"] + plan["add"]]
                 + [("put", MANIFEST)])
        for n, (kind, rel) in enumerate(steps):
            if _fail_after is not None and n >= _fail_after:
                raise UpdateFailed("(测试) 模拟中途失败")
            tgt = fs(rel, root)
            bak = fs(rel, backup)
            if os.path.exists(tgt):
                _move(tgt, bak)
                journal.append(("restore", tgt, bak))
            else:
                journal.append(("delete", tgt, None))
            if kind == "put":
                _move(fs(rel, payload), tgt)
        log("已更新 %d 个文件" % (len(steps) - 1))
    except BaseException:
        log("更新失败, 正在回滚 ...")
        for act, tgt, bak in reversed(journal):
            try:
                if act == "restore":
                    if os.path.exists(tgt):
                        os.remove(tgt)
                    _move(bak, tgt)
                elif os.path.exists(tgt):
                    os.remove(tgt)
            except OSError as e:      # 回滚尽力而为, 失败的记下来
                log("  回滚失败: %s (%s)" % (tgt, e))
        raise


def prune_backups(root, keep=2):
    d = os.path.join(root, BACKUP_DIR)
    if not os.path.isdir(d):
        return
    subs = sorted((os.path.join(d, x) for x in os.listdir(d)), key=os.path.getmtime)
    for p in subs[:-keep]:
        shutil.rmtree(p, ignore_errors=True)


def wait_pid(pid, timeout=120):
    if not pid:
        return True
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x00100000, False, int(pid))   # SYNCHRONIZE
        if not h:
            return True
        try:
            return k.WaitForSingleObject(h, int(timeout * 1000)) == 0
        finally:
            k.CloseHandle(h)
    end = time.time() + timeout
    while time.time() < end:
        try:
            os.kill(int(pid), 0)
        except OSError:
            return True
        time.sleep(0.3)
    return False


def run_update(root, payload, overwrite_functions=False, log=print, _fail_after=None):
    """完整应用阶段: 重新计算计划(以退出后的磁盘状态为准) -> 应用 -> 依赖 -> 结果 dict。"""
    cur = load_manifest(root)
    old_ver, old = cur if cur else (None, {})
    new_m = load_manifest(payload)
    if not new_m:
        raise UpdateFailed("暂存目录里没有新版清单")
    new_ver, new = new_m
    plan = make_plan(root, old, new, overwrite_functions)
    backup = os.path.join(root, BACKUP_DIR, "%s-to-%s_%s" % (
        old_ver or "unknown", new_ver, time.strftime("%Y%m%d_%H%M%S")))
    apply_plan(root, payload, plan, backup, log=log, _fail_after=_fail_after)
    res = {"ok": True, "from": old_ver, "to": new_ver, "plan": plan, "backup": backup, "pip": None}
    req_old, req_new = old.get("requirements.txt"), new.get("requirements.txt")
    if req_new and (not req_old or req_old["sha256"] != req_new["sha256"]):
        log("依赖有变化, 正在安装: pip install -r requirements.txt")
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-r",
                            os.path.join(root, "requirements.txt")],
                           capture_output=True, text=True, errors="replace")
        res["pip"] = {"ok": r.returncode == 0, "tail": (r.stdout + r.stderr)[-1500:]}
    prune_backups(root)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--payload", required=True)
    ap.add_argument("--pid", type=int, default=0)
    ap.add_argument("--overwrite-functions", action="store_true")
    ap.add_argument("--result", default="")
    ap.add_argument("--relaunch", action="store_true")
    a = ap.parse_args(argv)
    print("re-material-toolkit 更新中, 请勿关闭此窗口 ...")
    res = {"ok": False}
    try:
        if not wait_pid(a.pid):
            raise UpdateFailed("工具没有退出(等了 2 分钟), 更新取消")
        res = run_update(a.root, a.payload, a.overwrite_functions)
        print("更新完成: %s -> %s" % (res["from"], res["to"]))
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        print("更新失败, 安装目录已恢复原样:", res["error"])
    if a.result:
        try:
            os.makedirs(os.path.dirname(a.result), exist_ok=True)
            with open(a.result, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
    shutil.rmtree(os.path.join(a.root, WORK_DIR), ignore_errors=True)
    if a.relaunch:
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        subprocess.Popen([sys.executable, os.path.join(a.root, "run.py")],
                         cwd=a.root, creationflags=flags)
    if not res.get("ok"):
        try:
            input("按回车关闭 ...")
        except EOFError:
            pass
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
