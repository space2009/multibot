"""Windows 上后台起的子进程别弹黑框。

后端要频繁起 ``cmd`` / ``node`` / ``python``（装连接器、喂 CLI、消费飞书事件），
每次都会在桌面上闪一个控制台窗口，看着像程序在乱弹东西。

处理办法是一次性给 ``subprocess.Popen`` 加上 ``CREATE_NO_WINDOW``：
``subprocess.run`` / ``check_output`` 内部都走 Popen，所以这一处盖住全部调用点，
不用挨个去改（改漏一个就还会闪）。
"""

from __future__ import annotations

import os
import subprocess

_CREATE_NO_WINDOW = 0x08000000


def install() -> bool:
    """装一次就够；非 Windows 直接返回 False。"""
    if os.name != "nt":
        return False
    original = subprocess.Popen.__init__
    if getattr(original, "_multibot_quiet", False):
        return True

    def quiet_init(self, *args, **kwargs):  # noqa: ANN001 - 就是照着原签名转发
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | _CREATE_NO_WINDOW
        info = kwargs.get("startupinfo") or subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = info
        return original(self, *args, **kwargs)

    quiet_init._multibot_quiet = True  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = quiet_init  # type: ignore[assignment]
    return True
