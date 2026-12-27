"""预设小组冒烟：话术直连第三方 + 缺通道只提醒不拦建组。

起真后端 + 指本地连接器清单，验四件事：
1. 预设话术里不再出现「引擎代跑」那套（conn call / conn upload / --action）；
2. 一条连接器都没连时，建组照样成功，missingConnectors 点名 jimeng/ark/bailian；
3. 「装了」不等于「连上了」：装完没登录仍算缺件，状态从 not_installed 往前走一步；
4. 预设详情里画面工位声明了 requiresConnectors。

用法：py -3.12 tests/smoke_presets_live.py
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
        with urllib.request.urlopen(r, timeout=120) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            got = json.loads(body)
        except Exception:  # noqa: BLE001
            got = {"detail": body}
        got["_status"] = exc.code
        return got


# ---- 一、先静态查话术：引擎不再代跑
for name in ("video6", "drama7"):
    raw = (ROOT / "capabilities" / "crew-presets" / name / "preset.json").read_text(encoding="utf-8")
    bad = [w for w in ("conn call", "conn upload", "--action") if w in raw]
    check(f"{name} 话术里没有引擎代跑那套", not bad, str(bad))
    check(f"{name} 话术里点了第三方命令", "dreamina-canvas" in raw or "arkcli" in raw or "bl" in raw, "")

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

    preset = req(port, "/ai/crews/preset?id=video6")
    slots = (preset.get("preset") or {}).get("slots") or []
    visual = next((s for s in slots if s.get("key") == "visual"), {})
    check("预设详情拿得到工位表", len(slots) >= 6, str(len(slots)))
    check("画面工位声明要哪几条通道", set(visual.get("requiresConnectors") or []) == {"jimeng", "ark", "bailian"},
          str(visual.get("requiresConnectors")))

    made = req(port, "/ai/crews", {"presetId": "video6", "name": "冒烟组"})
    crew = made.get("crew") or {}
    missing = (crew.get("missingConnectors") or {}).get("visual") or []
    check("一条连接器都没连也能建组", made.get("ok") is True, str(made)[:200])
    check("建组后点名画面工位缺哪几条通道", set(missing) == {"jimeng", "ark", "bailian"}, str(missing))
    check("成员全铺出来了", len(crew.get("members") or []) >= 6, str(len(crew.get("members") or [])))

    req(port, "/ai/connectors/install", {"id": "jimeng"})
    jimeng = next((r for r in req(port, "/ai/connectors")["connectors"] if r["id"] == "jimeng"), {})
    made2 = req(port, "/ai/crews", {"presetId": "video6", "name": "冒烟组2"})
    crew2 = made2.get("crew") or {}
    missing2 = (crew2.get("missingConnectors") or {}).get("visual") or []
    check("「装了」不等于「连上了」：装完还没登录就仍算缺", "jimeng" in missing2, str(missing2))
    check("装完状态从 not_installed 往前走一步", jimeng.get("status") in ("installed", "cli_missing", "ready"), str(jimeng.get("status")))
    check("缺件清单一律从连接器状态推、不看装没装", {"ark", "bailian"}.issubset(set(missing2)), str(missing2))

    gone = req(port, "/ai/connectors/call", {"id": "jimeng", "action": "image"})
    check("连接器代跑接口确实没了", gone.get("_status") in (404, 405), str(gone)[:120])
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
