# -*- coding: utf-8 -*-
"""worker 的 HTTP 面：MCP 子进程和 GUI 都打这里。

为什么不让 MCP 子进程直接读台账文件：台账只有一份真相，写要靠后端那把锁。
MCP 是 CLI 拉起来的独立进程，可能同时有好几个 —— 各自写同一个 JSON 必炸。

鉴权：本机 127.0.0.1 也不代表安全（任何本机进程都能 curl）。
``X-Worker-Token`` 是后端启动时生成的随机串，只写进状态目录，MCP 子进程从
环境变量拿。没有它就改不了任何东西。
"""

from __future__ import annotations

from typing import Any

from fastapi import Header, HTTPException

from .runtime import WorkerError, WorkerRuntime

WORKERS_PATH = "/ai/workers"

__all__ = ["WORKERS_PATH", "attach_worker_routes"]


def attach_worker_routes(app: Any, *, runtime: WorkerRuntime) -> None:
    def _guard(token: str) -> None:
        if not token or token != runtime.token:
            raise HTTPException(status_code=403, detail="worker token 不对")

    def _fail(exc: WorkerError) -> HTTPException:
        status = {
            "not_found": 404,
            "busy": 429,
            "depth": 403,
            "no_cli": 400,
            "no_worktree": 400,
            "worktree": 400,
            "git": 409,
            "empty": 400,
            "spawn": 500,
        }.get(exc.code, 400)
        return HTTPException(status_code=status, detail={"code": exc.code, "reason": str(exc)})

    @app.post(f"{WORKERS_PATH}/spawn", name="workers.spawn")
    async def workers_spawn(
        payload: dict[str, Any],
        x_worker_token: str = Header(default=""),
        x_worker_bot: str = Header(default=""),
        x_worker_depth: str = Header(default=""),
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        depth_raw = payload.get("depth")
        try:
            depth = int(depth_raw if depth_raw is not None else (x_worker_depth or 0))
        except (TypeError, ValueError):
            depth = 0
        parent = str(payload.get("parentBotId") or x_worker_bot or "").strip()
        if not parent:
            raise HTTPException(status_code=400, detail={"code": "no_parent", "reason": "不知道是谁派的"})
        try:
            row = await runtime.spawn(
                parent_bot_id=parent,
                prompt=str(payload.get("prompt") or ""),
                depth=depth,
                label=str(payload.get("label") or ""),
                cli_id=str(payload.get("cli") or "") or None,
                model=str(payload.get("model") or "") or None,
                isolation=str(payload.get("isolation") or "worktree"),
                repo=str(payload.get("repo") or "") or None,
            )
        except WorkerError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "worker": row}

    @app.post(f"{WORKERS_PATH}/wait", name="workers.wait")
    def workers_wait(payload: dict[str, Any], x_worker_token: str = Header(default="")) -> dict[str, Any]:
        _guard(x_worker_token)
        ids = payload.get("ids") or []
        if not isinstance(ids, list):
            ids = [ids]
        try:
            return runtime.wait([str(i) for i in ids], timeout=float(payload.get("timeout") or 120))
        except WorkerError as exc:
            raise _fail(exc) from exc

    @app.post(f"{WORKERS_PATH}/prune", name="workers.prune")
    def workers_prune(payload: dict[str, Any], x_worker_token: str = Header(default="")) -> dict[str, Any]:
        _guard(x_worker_token)
        raw = payload.get("hours")
        try:
            # 0 是有效值（清所有已收工的），不能用 ``or 24`` 把它吃掉。
            hours = 24.0 if raw is None or raw == "" else float(raw)
        except (TypeError, ValueError):
            hours = 24.0
        return runtime.prune(hours=hours)

    @app.get(WORKERS_PATH, name="workers.list")
    def workers_list(
        states: str = "",
        botId: str = "",
        x_worker_token: str = Header(default=""),
        x_worker_bot: str = Header(default=""),
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        # 默认只看调用方自己的：MCP 里加上 X-Worker-Bot，GUI 显式传 botId。
        parent = botId or x_worker_bot
        picked = tuple(s.strip() for s in states.split(",") if s.strip()) or None
        rows = runtime.list(parent_bot_id=parent, states=picked)
        return {"ok": True, "workers": rows, "max": runtime.max_running}

    @app.get(f"{WORKERS_PATH}/{{worker_id}}", name="workers.get")
    def workers_get(worker_id: str, x_worker_token: str = Header(default="")) -> dict[str, Any]:
        _guard(x_worker_token)
        try:
            return {"ok": True, "worker": runtime.get(worker_id)}
        except WorkerError as exc:
            raise _fail(exc) from exc

    @app.get(f"{WORKERS_PATH}/{{worker_id}}/output", name="workers.output")
    def workers_output(
        worker_id: str, tail: int = 6000, x_worker_token: str = Header(default="")
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        try:
            return {"ok": True, **runtime.output(worker_id, tail=tail)}
        except WorkerError as exc:
            raise _fail(exc) from exc

    @app.post(f"{WORKERS_PATH}/{{worker_id}}/stop", name="workers.stop")
    async def workers_stop(
        worker_id: str, payload: dict[str, Any] | None = None, x_worker_token: str = Header(default="")
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        try:
            row = await runtime.stop(worker_id, reason=str((payload or {}).get("reason") or "被 bot 停掉"))
        except WorkerError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "worker": row}

    @app.post(f"{WORKERS_PATH}/{{worker_id}}/respawn", name="workers.respawn")
    async def workers_respawn(
        worker_id: str,
        payload: dict[str, Any] | None = None,
        x_worker_token: str = Header(default=""),
        x_worker_depth: str = Header(default=""),
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        try:
            depth = int((payload or {}).get("depth") or x_worker_depth or 0)
        except (TypeError, ValueError):
            depth = 0
        if depth >= runtime.max_depth:
            raise HTTPException(
                status_code=403, detail={"code": "depth", "reason": "深度到顶：worker 不能再派 worker"}
            )
        try:
            row = await runtime.respawn(worker_id)
        except WorkerError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "worker": row}

    @app.get(f"{WORKERS_PATH}/{{worker_id}}/diff", name="workers.diff")
    def workers_diff(worker_id: str, x_worker_token: str = Header(default="")) -> dict[str, Any]:
        _guard(x_worker_token)
        try:
            return {"ok": True, **runtime.diff(worker_id)}
        except WorkerError as exc:
            raise _fail(exc) from exc

    @app.post(f"{WORKERS_PATH}/{{worker_id}}/merge", name="workers.merge")
    def workers_merge(
        worker_id: str, payload: dict[str, Any] | None = None, x_worker_token: str = Header(default="")
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        body = payload or {}
        try:
            result = runtime.merge(
                worker_id,
                verify=str(body.get("verify") or ""),
                commit=bool(body.get("commit", True)),
            )
        except WorkerError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "merge": result}

    @app.post(f"{WORKERS_PATH}/{{worker_id}}/merge-abort", name="workers.merge_abort")
    def workers_merge_abort(
        worker_id: str, x_worker_token: str = Header(default="")
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        try:
            return {"ok": True, "merge": runtime.merge_abort(worker_id)}
        except WorkerError as exc:
            raise _fail(exc) from exc
