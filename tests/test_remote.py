# -*- coding: utf-8 -*-
"""清单新鲜度：CDN 缓存别把旧版本喂给新机器。

背景：仓库已推 1.0.4，raw.githubusercontent.com 还在发 1.0.2，挂查询串也
没用。这里验地址怎么换、限流怎么退、缓存多短。

跑法：py -3.12 tests\\test_remote.py
"""

from __future__ import annotations

import io
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import remote  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


RAW = "https://raw.githubusercontent.com/space2009/multibot/main/capabilities/crew-catalog.json"

# ---------- 一、地址换算 ----------
check(
    "raw 换成 contents 接口",
    remote.api_url(RAW) == "https://api.github.com/repos/space2009/multibot/contents/"
    "capabilities/crew-catalog.json?ref=main",
    remote.api_url(RAW),
)
check("非 raw 不换", remote.api_url("https://example.com/a.json") == "", remote.api_url("https://example.com/a.json"))
check("本地文件不换", remote.api_url(str(Path("x.json").resolve())) == "", "")
check(
    "路径带子目录、分支名也照搬",
    remote.api_url(RAW.replace("/main/", "/dev/").replace("crew-catalog", "a/b/c"))
    == "https://api.github.com/repos/space2009/multibot/contents/capabilities/a/b/c.json?ref=dev",
    remote.api_url(RAW.replace("/main/", "/dev/").replace("crew-catalog", "a/b/c")),
)


# ---------- 二、限流时退回 raw ----------
class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_open(api_body="", api_code=0, raw_body='{"v":1}', seen=None):
    def opener(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        if seen is not None:
            seen.append(url)
        if "api.github.com" in url:
            if api_code:
                raise urllib.error.HTTPError(url, api_code, "boom", {}, None)  # type: ignore[arg-type]
            return FakeResp(api_body.encode("utf-8"))
        return FakeResp(raw_body.encode("utf-8"))

    return opener


real_open = urllib.request.urlopen
try:
    seen: list[str] = []
    urllib.request.urlopen = fake_open('{"v":2}', seen=seen)  # type: ignore[assignment]
    remote.clear_cache()
    check("走接口拿到最新那份", remote.read_text(RAW) == '{"v":2}', "")
    check("真的打了接口", any("api.github.com" in u for u in seen), str(seen))

    seen = []
    urllib.request.urlopen = fake_open(api_code=403, seen=seen)  # type: ignore[assignment]
    remote.clear_cache()
    check("限流 403 退回 raw", remote.read_text(RAW) == '{"v":1}', "")
    check("退回时确实又打了一次 raw", any("raw.githubusercontent" in u for u in seen), str(seen))

    urllib.request.urlopen = fake_open(api_code=401)  # type: ignore[assignment]
    remote.clear_cache()
    try:
        remote.read_text(RAW)
        check("401 这种真错误要冒出来", False, "居然吞了")
    except urllib.error.HTTPError as exc:
        check("401 这种真错误要冒出来", exc.code == 401, str(exc.code))

    seen = []
    urllib.request.urlopen = fake_open('{"v":3}', seen=seen)  # type: ignore[assignment]
    remote.clear_cache()
    remote.read_text(RAW)
    remote.read_text(RAW)
    check("30 秒内只打一次", len(seen) == 1, str(seen))
    remote.clear_cache()
finally:
    urllib.request.urlopen = real_open  # type: ignore[assignment]

# ---------- 三、离线本机清单照旧 ----------
local = Path(__file__).resolve().parents[1] / "capabilities" / "crew-catalog.json"
text = remote.read_text(str(local))
check("本地路径直接读文件", '"crews"' in text, text[:60])

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
