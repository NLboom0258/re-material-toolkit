#!/usr/bin/env python3
"""回归: 版本检查(updater)只认工具本体的 vX.Y.Z 正式版, 按版本号比大小。离线, 不联网。

覆盖：
  1. bridge-vX.Y.Z / 草稿 / 预发布 / 乱写的 tag 一律跳过
  2. 列表顺序无关, 取版本号最大的; 0.1.10 > 0.1.9(不能按字符串比)
  3. 当前版本 >= 最新时 newer=False; 落后时 newer=True
  4. 状态: 一天一次 / 关闭自动检查 / 跳过某版本
  5. version.py 与 package.ps1 的核对规则一致(读得出 __version__)
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from material_toolkit.lib import updater as U          # noqa: E402
from material_toolkit.lib.version import __version__   # noqa: E402


def rel(tag, draft=False, pre=False):
    return {"tag_name": tag, "name": "x " + tag, "draft": draft, "prerelease": pre,
            "html_url": "https://example/" + tag, "body": "b", "published_at": "2026-12-01T00:00:00Z",
            "assets": [{"name": "re-material-toolkit-%s.zip" % tag.lstrip("v"),
                        "browser_download_url": "https://example/z", "size": 1, "digest": "sha256:00"}]}


R = [rel("bridge-v0.2.0"), rel("v0.1.9"), rel("v0.1.10"), rel("v0.2.0", draft=True),
     rel("v0.3.0", pre=True), rel("v0.1.8"), rel("vNext"), rel("v1.0")]

# 1/2
best = U.pick_latest(R)
assert best["tag"] == "v0.1.10", best
assert best["version"] == (0, 1, 10)
assert best["asset"]["name"] == "re-material-toolkit-0.1.10.zip"
assert U.pick_latest([rel("bridge-v9.9.9")]) is None
assert U.pick_latest([]) is None

# 3
assert U.check("0.1.8", releases=R)["newer"] is True
assert U.check("0.1.10", releases=R)["newer"] is False
assert U.check("v0.2.0", releases=R)["newer"] is False
assert U.check("0.1.8", releases=[rel("bridge-v0.9.0")])["newer"] is False

# 4
assert U.due({}, now=1e9)
assert not U.due({"last_check": 1e9 - 3600}, now=1e9)
assert U.due({"last_check": 1e9 - 25 * 3600}, now=1e9)
assert not U.due({"auto": False}, now=1e9)
assert U.is_skipped({"skip": "v0.1.10"}, best)
assert not U.is_skipped({"skip": "v0.1.9"}, best)
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "sub", "update.json")
    assert U.load_state(p) == {}
    U.save_state({"skip": "v0.1.10", "auto": False}, p)
    assert U.load_state(p) == {"skip": "v0.1.10", "auto": False}

# 5
assert U.parse_version(__version__) is not None, __version__
assert U.parse_version("v0.1.8") == (0, 1, 8) and U.parse_version("bridge-v0.1.0") is None

print("PASS test_updater: 版本挑选 / 比较 / 状态 (当前 v%s)" % __version__)
