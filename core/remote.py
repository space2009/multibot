"""远程清单的地基：别让 CDN 把旧版本喂给新机器。

踩过两次同一个坑：仓库已经推了 1.0.4，`raw.githubusercontent.com` 还在发
1.0.2，于是新机器装到老预设，本地怎么测都「正常」。给 raw 地址挂
`?t=时间戳` 也没用——那层缓存不认查询串。

所以走 GitHub 的 contents 接口：它是按当前提交取的，没有这层缓存。
接口限流（未登录 60 次/小时）或临时 5xx 时退回 raw，宁可旧一点也别没有；
再退就是各模块自己的「本地那份清单」，那时包里带的就是新版本。
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from pathlib import Path

_RAW = "https://raw.githubusercontent.com/"
_API = "https://api.github.com/repos/{repo}/contents/{path}?ref={ref}"
_ACCEPT = "application/vnd.github.raw"
_TTL = 30.0
_CACHE: dict[str, tuple[float, str]] = {}


def api_url(url: str) -> str:
    """raw 地址换成等价的 contents 接口地址；其他地址返回空串。"""
    text = str(url or "")
    if not text.startswith(_RAW):
        return ""
    parts = text[len(_RAW):].split("/", 3)
    if len(parts) != 4 or not all(parts):
        return ""
    owner, repo, ref, path = parts
    return _API.format(repo=f"{owner}/{repo}", path=path, ref=ref)


def read_text(url: str, timeout: float = 20.0, cache: bool = True) -> str:
    """读一份清单。失败照常抛，由调用方决定退哪份。"""
    url = str(url or "")
    if not url.startswith(("http://", "https://", "file://")):
        return Path(url).read_text(encoding="utf-8")
    if cache and url in _CACHE:
        stamp, text = _CACHE[url]
        if time.time() - stamp < _TTL:
            return text

    text = ""
    fast = api_url(url)
    if fast:
        request = urllib.request.Request(fast, headers={"Accept": _ACCEPT, "User-Agent": "multibot"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 官方源
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 404, 429, 500, 502, 503):
                raise
        # 限流或临时故障：往下走，退回 CDN 或本地

    if not text:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - 官方源
            text = response.read().decode("utf-8")

    if cache:
        _CACHE[url] = (time.time(), text)
    return text


def clear_cache() -> None:
    _CACHE.clear()
