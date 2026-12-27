"""连接器 HTTP 面真后端冒烟：清单 → 装 → Key → 注入 → 断开。

不碰任何第三方：只装两条，key 型填假 Key（本机只存不验），cli 型只看状态如实。
用法：py -3.12 tests/smoke_connectors_live.py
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

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
FAILS: list[str] = []
EXPECT = {"jimeng", "douyin", "doudian", "feishu", "dingtalk", "ark", "bailian", "qianchuan"}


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
            got = json.loads(body)
        except Exception:  # noqa: BLE001
            got = {"detail": body}
        got["_status"] = exc.code
        return got


data_dir = Path(tempfile.mkdtemp(prefix="multibot-conn-"))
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

    listing = req(port, "/ai/connectors")
    rows = {r["id"]: r for r in listing["connectors"]}
    check("清单八条都在", EXPECT.issubset(set(rows)), str(sorted(rows)))
    check("八条版本都在 2.x", all(str(rows[i]["version"]).startswith("2.") for i in EXPECT),
          str({i: rows[i]["version"] for i in EXPECT}))
    check("初始都没装", all(rows[i]["status"] == "not_installed" for i in EXPECT),
          str({i: rows[i]["status"] for i in EXPECT}))
    check("只有千川是 mcp、其余是 cli",
          rows["qianchuan"]["kind"] == "mcp" and all(rows[i]["kind"] == "cli" for i in EXPECT - {"qianchuan"}),
          str({i: rows[i]["kind"] for i in EXPECT}))
    check("cli 型都声明了登录命令或明确没有",
          all(rows[i]["authType"] == "cli" for i in EXPECT - {"qianchuan"}), str({i: rows[i]["authType"] for i in EXPECT}))

    # ---- 千川：mcp + Key
    got = req(port, "/ai/connectors/install", {"id": "qianchuan"})
    check("千川装得上", got.get("ok") is True and got.get("status") == "installed", str(got))
    env_zero = req(port, "/ai/connectors/env?id=qianchuan")
    check("没 Key 时 mcp 配置里没有它", "qianchuan" not in json.dumps(
        (req(port, "/ai/connectors/env").get("mcp") or {}), ensure_ascii=False), str(env_zero)[:120])
    bad = req(port, "/ai/connectors/auth", {"id": "qianchuan", "fields": {}})
    check("缺字段存不进去", bad.get("ok") is False and "QIANCHUAN_API_KEY" in json.dumps(bad, ensure_ascii=False), str(bad))
    saved = req(port, "/ai/connectors/auth", {"id": "qianchuan", "fields": {"QIANCHUAN_API_KEY": "ak-demo-123456"}})
    check("Key 存完 → ready", saved.get("ok") is True and saved.get("status") == "ready", str(saved))
    env_mcp = req(port, "/ai/connectors/env?id=qianchuan")
    check("注入里有 Key 与 MCP 配置", (env_mcp.get("env") or {}).get("QIANCHUAN_API_KEY") == "ak-demo-123456"
          and (env_mcp.get("env") or {}).get("MULTIBOT_MCP_SERVER") == "qianchuan", str(env_mcp)[:200])
    blob = req(port, "/ai/connectors/env").get("mcp") or {}
    server = (blob.get("mcpServers") or {}).get("qianchuan") or {}
    check("mcp.json 里 Header 换成了真 Key",
          (server.get("headers") or {}).get("Access-Token") == "ak-demo-123456", str(server)[:200])
    check("列表里不出现明文 Key",
          "ak-demo-123456" not in json.dumps(req(port, "/ai/connectors"), ensure_ascii=False), "")
    fake_ready = req(port, "/ai/connectors/auth", {"id": "qianchuan", "ready": True})
    check("「点一下就算授权」这条路被堵死", fake_ready.get("ok") is False, str(fake_ready))

    # ---- cli：装 + 状态如实 + 能力说明
    got = req(port, "/ai/connectors/install", {"id": "jimeng"})
    check("即梦装得上，状态由本机事实推", got.get("ok") is True and got.get("status") in ("installed", "cli_missing", "ready"), str(got))
    env_cli = req(port, "/ai/connectors/env?id=jimeng")
    check("cli 型带出能力说明正文", "dreamina-canvas" in str(env_cli.get("skill", "")), str(env_cli.get("skill", ""))[:80])
    check("cli 型注入能力说明路径", (env_cli.get("env") or {}).get("MULTIBOT_CONN_SKILL", "").endswith("SKILL.md"), str(env_cli.get("env"))[:160])
    key_on_cli = req(port, "/ai/connectors/auth", {"id": "jimeng", "fields": {"X": "1"}})
    check("cli 型不收 Key", key_on_cli.get("ok") is False and "不用填 Key" in json.dumps(key_on_cli, ensure_ascii=False), str(key_on_cli))

    check("check 端点只问状态", req(port, "/ai/connectors/check?id=qianchuan").get("status") == "ready", "")
    check("check 没装的回 404", req(port, "/ai/connectors/check?id=ghost").get("_status") == 404, "")

    gone = req(port, "/ai/connectors/call", {"id": "qianchuan", "action": "x"})
    check("代跑接口已经删了", gone.get("_status") in (404, 405), str(gone)[:120])
    code = req(port, "/ai/connectors/auth/code", {"id": "qianchuan", "code": "x"})
    check("粘 code 的路子已经删了", code.get("_status") in (404, 405), str(code)[:120])
    check("一键连接端点活着", req(port, "/ai/connectors/connect/poll?id=ghost").get("ok") is True, "")
    check("一键连接认不出 id 回 404", req(port, "/ai/connectors/connect", {"id": "ghost"}).get("_status") == 404, "")

    # ---- 断开：包、Key、状态一起收
    removed = req(port, "/ai/connectors/remove", {"id": "qianchuan"})
    check("断开成功", removed.get("ok") is True, str(removed))
    after = {r["id"]: r for r in req(port, "/ai/connectors")["connectors"]}["qianchuan"]
    check("断开后回 not_installed", after["status"] == "not_installed", str(after)[:120])
    check("断开后 Key 也没了", "ak-demo-123456" not in json.dumps(req(port, "/ai/connectors/env?id=qianchuan"), ensure_ascii=False), "")
    check("断开后 mcp 配置里不再有它", "qianchuan" not in json.dumps(req(port, "/ai/connectors/env").get("mcp") or {}, ensure_ascii=False), "")
    audit = req(port, "/ai/connectors/audit?id=qianchuan").get("rows") or []
    check("审计有装/授权/断开三笔", {"install", "auth", "remove"}.issubset({r.get("action") for r in audit}), str(audit)[:200])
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
