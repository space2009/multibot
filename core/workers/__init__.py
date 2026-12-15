# -*- coding: utf-8 -*-
"""Bot 派 worker 的能力。

- ``store``   台账（谁派了谁、结果去哪了）
- ``runtime`` 派活/租约/收割/回报/工作树合并
- ``routers`` 给 GUI 和 MCP 子进程用的 HTTP 面
- ``mcp_server`` CLI 侧的 stdio MCP server（bot 真正伸手的地方）
"""

from .runtime import WorkerError, WorkerRuntime
from .store import WorkerStore

__all__ = ["WorkerError", "WorkerRuntime", "WorkerStore"]
