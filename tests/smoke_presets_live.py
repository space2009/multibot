"""预设连接器（飞书/抖音/千川/抖店）真后端冒烟。

起真后端 + 指本地 catalog.json，验四件事：
1. 清单里 8 条全在，新增四条状态是 not_installed；
2. 装完是 installed；
3. 抖音这种 manual 的，没填回调地址点连接要被拒（不许假装起流程）；
4. 飞书填假 App ID 会真的去打 open.feishu.cn，失败要停 configured 并带回报错。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok - " if cond else "FAIL - ") + name + (f"  <<{extra}>>" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def req(port: int, path: str, payload: dict | None = None) -> dict:
    url = f"http://127.0.0.1:{port}{path}"
    data = None if payload is None else json.dumps(payload).encode()
    r = urllib.request.Request(url, data=data, method="POST" if payload is not None else "GET")
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:  # noqa: BLE001
            return {"detail": body, "_status": exc.code}


data_dir = Path(tempfile.mkdtemp(prefix="multibot-presets-"))
port = free_port()
env = dict(os.environ)
env["MULTIBOT_DATA"] = str(data_dir)
env["MULTIBOT_CONNECTOR_CATALOG"] = str(ROOT / "connectors" / "catalog.json")
proc = subprocess.Popen(
    [PY, "app.py", "--port", str(port)],
    cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
)
try:
    for _ in range(120):
        try:
            if req(port, "/ai/connectors").get("connectors") is not None:
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    else:
        raise SystemExit("后端没起来")

    rows = {r["id"]: r for r in req(port, "/ai/connectors")["connectors"]}
    check("清单八条都在", {"jimeng", "ark", "bailian", "dingtalk", "feishu", "douyin", "qianchuan", "doudian"}
          .issubset(set(rows)), str(list(rows)))
    check("新增四条初始是 not_installed",
          all(rows[i]["status"] == "not_installed" for i in ("feishu", "douyin", "qianchuan", "doudian")),
          str({i: rows[i]["status"] for i in ("feishu", "douyin", "qianchuan", "doudian")}))

    for cid in ("feishu", "douyin", "qianchuan", "doudian"):
        req(port, "/ai/connectors/install", {"id": cid})
    rows = {r["id"]: r for r in req(port, "/ai/connectors")["connectors"]}
    check("四条都装得上", all(rows[i]["status"] == "installed"
                              for i in ("feishu", "douyin", "qianchuan", "doudian")),
          str({i: rows[i]["status"] for i in ("feishu", "douyin", "qianchuan", "doudian")}))
    check("抖音标了 manual（界面才知道要粘码）", rows["douyin"].get("authManual") is True, str(rows["douyin"].get("authManual")))
    check("飞书是 app_cred", rows["feishu"].get("authType") == "app_cred", str(rows["feishu"].get("authType")))
    check("抖店字段里有 shop_id", any(f.get("key") == "shop_id" for f in rows["doudian"].get("authFields") or []), "")

    # manual 没填回调地址：点连接必须被拒，不许起流程
    r = req(port, "/ai/connectors/auth/start", {"id": "douyin"})
    check("抖音没凭证点连接被拒", r.get("ok") is False or "detail" in r, str(r))
    req(port, "/ai/connectors/auth", {"id": "douyin", "fields": {"client_id": "k", "client_secret": "s"}})
    r = req(port, "/ai/connectors/auth/start", {"id": "douyin"})
    check("抖音只有凭证、没回调地址也要拒", r.get("ok") is False, str(r))
    check("拒的理由点名回调地址", "回调" in json.dumps(r, ensure_ascii=False), str(r))

    # 飞书假凭证：真去请求 open.feishu.cn，失败要停在 configured 并报错
    r = req(port, "/ai/connectors/auth", {"id": "feishu", "fields": {"app_id": "cli_fake", "app_secret": "fake"}})
    got = req(port, "/ai/connectors").get("connectors") or []
    feishu = [x for x in got if x["id"] == "feishu"][0]
    check("飞书假凭证不会变 ready", feishu["status"] != "ready", feishu["status"])
    check("飞书失败有报错带回来", bool(r.get("error") or feishu.get("lastError")), str(r)[:200])
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("SMOKE PASS")
