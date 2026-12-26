"""起真后端跑一遍连接器 HTTP 面：装钉钉 → 没凭证点连接被拒 → 填假凭证点连接拿到授权页
→ 伪造真 state 打回调（换 token 会被真钉钉拒） → 状态回到人话。

用法：py -3.12 tests/smoke_connectors_live.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORT = 8899
BASE = f"http://127.0.0.1:{PORT}"


def call(path: str, body: dict | None = None) -> dict:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8") or "{}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="mb-conn-")
    env = dict(os.environ)
    env["MULTIBOT_DATA"] = tmp
    env["MULTIBOT_CONNECTOR_CATALOG"] = str(ROOT / "connectors" / "catalog.json")
    proc = subprocess.Popen(
        [sys.executable, "app.py", "--port", str(PORT)],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    fails: list[str] = []
    try:
        for _ in range(60):
            try:
                call("/ai/connectors")
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        else:
            print("后端没起来")
            return 1

        rows = {r["id"]: r for r in call("/ai/connectors")["connectors"]}
        if "dingtalk" not in rows:
            fails.append("清单里没有钉钉")
        if rows.get("dingtalk", {}).get("authType") != "oauth2":
            fails.append("钉钉不是 oauth2")

        got = call("/ai/connectors/install", {"id": "dingtalk"})
        if got.get("ok") is not True or got.get("status") != "installed":
            fails.append(f"装钉钉后状态不对：{got}")

        bad = call("/ai/connectors/auth/start", {"id": "dingtalk"})
        why = str(bad.get("reason") or bad.get("error", {}).get("message") or "")
        if bad.get("ok") is not False or "Client" not in why:
            fails.append(f"没填应用凭证就能点连接：{bad}")

        call("/ai/connectors/auth", {"id": "dingtalk", "fields": {"client_id": "ding-fake", "client_secret": "x"}})
        fake_ready = call("/ai/connectors/auth", {"id": "dingtalk", "ready": True})
        if fake_ready.get("ok") is not False:
            fails.append(f"「点一下就授权」还能用：{fake_ready}")

        started = call("/ai/connectors/auth/start", {"id": "dingtalk"})
        url = str(started.get("authorizeUrl") or "")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("state", [""])[0]
        if "login.dingtalk.com/oauth2/auth" not in url or not state:
            fails.append(f"授权页地址不对：{url}")
        status_now = call("/ai/connectors/auth/poll?id=dingtalk")
        if status_now.get("status") != "connecting":
            fails.append(f"开跑时不是连接中：{status_now}")

        cb = f"{started.get('redirect')}?authCode=BAD-CODE&state={urllib.parse.quote(state)}"
        try:
            urllib.request.urlopen(cb, timeout=10).read()
        except Exception:  # noqa: BLE001
            pass
        verdict = {}
        for _ in range(30):
            verdict = call("/ai/connectors/auth/poll?id=dingtalk")
            if verdict.get("status") != "connecting":
                break
            time.sleep(0.5)
        if verdict.get("ok") is not False or "token" not in str(verdict.get("error", "")) + "换 token":
            fails.append(f"假 code 竟然连上了：{verdict}")

        after = {r["id"]: r for r in call("/ai/connectors")["connectors"]}["dingtalk"]
        if after.get("status") == "ready":
            fails.append("换 token 失败却显示已连接")
        print("钉钉收尾状态：", after.get("status"), "·", (after.get("accountLabel") or "无账号"))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            proc.kill()

    if fails:
        print("FAIL：")
        for f in fails:
            print(" -", f)
        return 1
    print("SMOKE PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
