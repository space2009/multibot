# -*- coding: utf-8 -*-
"""Bot 派 worker 的能力。

- ``store``   台账（谁派了谁、结果去哪了）
- ``runtime`` 派活/租约/收割/回报/工作树合并
- ``routes``  给 GUI 和 ``multibot`` 命令用的 HTTP 面

bot 真正伸手的地方在 ``core/tools.py``（``multibot`` 命令），不在这里：
工具面要能被任何 CLI 调用，不能绑在某家 CLI 的协议上。
"""

from .runtime import WorkerError, WorkerRuntime
from .store import WorkerStore

__all__ = ["WorkerError", "WorkerRuntime", "WorkerStore"]
