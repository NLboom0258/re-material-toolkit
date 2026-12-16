#!/usr/bin/env python3
"""回归: 一键更新(update_apply)。离线, 全在临时目录里做, 不碰真实安装目录。

覆盖：
  1. 发布包校验: 正常包通过; 清单外文件 / 路径穿越 / 内容被改 / 版本不符 / 无清单 一律拒收
  2. 更新计划: 没改过的替换、改过的程序文件备份后替换、改过的自带函数默认保留、
     没改过的自带函数照常更新、用户自己的文件不碰、新版删掉的文件(没改过删/改过留)
  3. 勾选"覆盖自带函数": 改过的自带函数也替换(先备份)
  4. 应用中途失败 → 回滚后安装目录与更新前逐字节一致
  5. 以子进程运行应用脚本(和 GUI 的启动方式一样), 写出结果 json、清理暂存目录
  6. SHA-256 摘要校验
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from material_toolkit.lib import update_apply as UA   # noqa: E402

F = UA.FUNCTIONS_PREFIX


def write(root, rel, text):
    p = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def read(root, rel):
    p = os.path.join(root, *rel.split("/"))
    return open(p, encoding="utf-8").read() if os.path.isfile(p) else None


def snapshot(root):
    out = {}
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            out[os.path.relpath(p, root)] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    return out


def make_zip(src, zp, extra=None, tamper=None):
    with zipfile.ZipFile(zp, "w") as z:
        for dp, _dn, fns in os.walk(src):
            for fn in fns:
                p = os.path.join(dp, fn)
                rel = os.path.relpath(p, src).replace("\\", "/")
                data = open(p, "rb").read()
                if tamper == rel:
                    data = data[:-1] + b"X"
                z.writestr(rel, data)
        for name, data in (extra or {}).items():
            z.writestr(name, data)


def expect_fail(fn, *a):
    try:
        fn(*a)
    except UA.UpdateFailed:
        return
    raise AssertionError("应当失败: %s%r" % (fn.__name__, a))


tmp = tempfile.mkdtemp(prefix="rmt_upd_")
try:
    # ---- 旧版 v0.2.0 / 新版 v0.3.0 两个"发布包" ----
    v1, v2 = os.path.join(tmp, "v1"), os.path.join(tmp, "v2")
    for rel, t in {"run.py": "run1", "core/a.py": "a1", "core/c.py": "c1", "core/d.py": "d1",
                   F + "F1.hlsl": "f1-old", F + "F2.hlsl": "f2-old", "requirements.txt": "PySide6\n"}.items():
        write(v1, rel, t)
    UA.write_manifest(v1, "0.2.0")
    for rel, t in {"run.py": "run2", "core/a.py": "a2", "core/b.py": "b2",
                   F + "F1.hlsl": "f1-new", F + "F2.hlsl": "f2-new", "requirements.txt": "PySide6\n"}.items():
        write(v2, rel, t)
    UA.write_manifest(v2, "0.3.0")        # c.py、d.py 在新版里删了
    zp = os.path.join(tmp, "v2.zip")
    make_zip(v2, zp)

    # ---- 1) 发布包校验 ----
    pay = os.path.join(tmp, "payload")
    new = UA.extract_package(zp, pay, "0.3.0")
    assert sorted(new) == sorted(["run.py", "core/a.py", "core/b.py", F + "F1.hlsl",
                                  F + "F2.hlsl", "requirements.txt"]), sorted(new)
    expect_fail(UA.extract_package, zp, os.path.join(tmp, "x1"), "0.3.1")          # 版本不符
    for i, kw in enumerate(({"extra": {"evil.py": b"x"}}, {"extra": {"../escape.py": b"x"}},
                            {"tamper": "core/a.py"})):
        bad = os.path.join(tmp, "bad%d.zip" % i)
        make_zip(v2, bad, **kw)
        expect_fail(UA.extract_package, bad, os.path.join(tmp, "x2"), "0.3.0")
        assert not os.path.exists(os.path.join(tmp, "x2")), "失败时不能留下半成品"
    nom = os.path.join(tmp, "nomanifest.zip")
    with zipfile.ZipFile(nom, "w") as z:
        z.writestr("run.py", "x")
    expect_fail(UA.extract_package, nom, os.path.join(tmp, "x3"), "0.3.0")

    # ---- 安装目录 = v1 + 用户改动 ----
    inst = os.path.join(tmp, "inst")
    shutil.copytree(v1, inst)
    write(inst, "core/a.py", "a1-USER")          # 改过的程序文件
    write(inst, F + "F1.hlsl", "f1-USER")        # 改过的自带函数
    write(inst, F + "Mine.hlsl", "mine")         # 用户自己的函数
    write(inst, "notes.txt", "user notes")       # 用户杂项
    write(inst, "core/d.py", "d1-USER")          # 新版删掉、但用户改过

    # ---- 2) 计划(默认不覆盖自带函数) ----
    old = UA.load_manifest(inst)[1]
    p = UA.make_plan(inst, old, new, overwrite_functions=False)
    assert p["add"] == ["core/b.py"], p
    assert p["replace"] == sorted(["run.py", F + "F2.hlsl"]), p
    assert p["replace_modified"] == ["core/a.py"], p
    assert p["keep_functions"] == [F + "F1.hlsl"], p
    assert p["remove"] == ["core/c.py"], p
    assert p["keep_removed"] == ["core/d.py"], p
    assert p["unchanged"] == 1, p      # requirements.txt

    # ---- 4) 中途失败 → 回滚 ----
    before = snapshot(inst)
    pay_copy = os.path.join(tmp, "payload_copy")
    shutil.copytree(pay, pay_copy)
    try:
        UA.run_update(inst, pay_copy, log=lambda *a: None, _fail_after=3)
        raise AssertionError("应当失败")
    except UA.UpdateFailed:
        pass
    assert snapshot(inst) == before, "回滚后安装目录必须与更新前一致"

    # ---- 2') 真正应用 ----
    res = UA.run_update(inst, pay, log=lambda *a: None)
    assert res["ok"] and res["from"] == "0.2.0" and res["to"] == "0.3.0", res
    assert read(inst, "run.py") == "run2" and read(inst, "core/a.py") == "a2"
    assert read(inst, "core/b.py") == "b2" and read(inst, "core/c.py") is None
    assert read(inst, "core/d.py") == "d1-USER"
    assert read(inst, F + "F1.hlsl") == "f1-USER" and read(inst, F + "F2.hlsl") == "f2-new"
    assert read(inst, F + "Mine.hlsl") == "mine" and read(inst, "notes.txt") == "user notes"
    assert read(res["backup"], "core/a.py") == "a1-USER"       # 改过的程序文件已备份
    assert read(res["backup"], "core/c.py") == "c1"
    assert UA.load_manifest(inst)[0] == "0.3.0"
    assert res["pip"] is None, res["pip"]                       # requirements 没变不跑 pip

    # ---- 3) 勾选覆盖自带函数 ----
    inst2 = os.path.join(tmp, "inst2")
    shutil.copytree(v1, inst2)
    write(inst2, F + "F1.hlsl", "f1-USER")
    pay2 = os.path.join(tmp, "payload2")
    UA.extract_package(zp, pay2, "0.3.0")
    res2 = UA.run_update(inst2, pay2, overwrite_functions=True, log=lambda *a: None)
    assert read(inst2, F + "F1.hlsl") == "f1-new"
    assert read(res2["backup"], F + "F1.hlsl") == "f1-USER"

    # ---- 5) 子进程运行应用脚本(与 GUI 相同的启动方式) ----
    inst3 = os.path.join(tmp, "inst3")
    shutil.copytree(v1, inst3)
    work = os.path.join(inst3, UA.WORK_DIR)
    pay3 = os.path.join(work, "payload")
    UA.extract_package(zp, pay3, "0.3.0")
    script = os.path.join(work, "applier.py")
    shutil.copyfile(UA.__file__, script)
    result = os.path.join(tmp, "result.json")
    r = subprocess.run([sys.executable, script, "--root", inst3, "--payload", pay3,
                        "--pid", "0", "--result", result], cwd=inst3,
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.load(open(result, encoding="utf-8"))
    assert d["ok"] and d["to"] == "0.3.0", d
    assert read(inst3, "run.py") == "run2"
    assert not os.path.exists(work), "应用完应清理暂存目录"

    # ---- 6) 摘要校验 ----
    good = "sha256:" + UA.sha256_file(zp)
    UA.check_digest(zp, good)
    expect_fail(UA.check_digest, zp, "sha256:" + "0" * 64)
    expect_fail(UA.check_digest, zp, None)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("PASS test_update_apply: 校验 / 计划 / 应用 / 回滚 / 子进程应用")
