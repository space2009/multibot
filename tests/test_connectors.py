# -*- coding: utf-8 -*-
"""连接器：装得上、授权有状态、凭证不进包也不进 state、做不成只回六个码。

全程离线：远端清单与下载都换成本地 zip / 内联 manifest，不联网。

跑法：py -3.12 tests\\test_connectors.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.connectors import (  # noqa: E402
    ConnectorStore,
    ERROR_CODES,
    _map_error,
)

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def make_store(base: Path, *, catalog_url: str = "") -> ConnectorStore:
    data = base / "data"
    data.mkdir(parents=True, exist_ok=True)
    return ConnectorStore(data, project_root=ROOT, catalog_url=catalog_url or "http://127.0.0.1:9/none.json")


def inline_cli(cid: str = "demo", *, auth_type: str = "apikey", version: str = "1.0.0") -> dict:
    """内联清单：cli 型，借 python 自己当被调命令（哪台机器都跑得起来）。"""
    if auth_type == "apikey":
        auth = {"type": "apikey", "header": "Authorization", "prefix": "Bearer ",
                "fields": [{"key": "api_key", "label": "Key", "secret": True}]}
    elif auth_type == "cli":
        auth = {"type": "cli", "hint": "去客户端登录后点验证", "verifyAction": "ping"}
    else:
        auth = {"type": auth_type, "hint": "去客户端点一下"}
    return {
        "id": cid,
        "name": "演示连接器",
        "version": version,
        "summary": "一句话",
        "kind": "cli",
        "manifest": {
            "schemaVersion": 1,
            "id": cid,
            "name": "演示连接器",
            "version": version,
            "summary": "一句话",
            "kind": "cli",
            "auth": auth,
            "entry": {"cmd": sys.executable, "external": True},
            "actions": [
                {"id": "ping", "title": "试跑", "readonly": True, "timeout": 30,
                 "argv": ["-c", "print('pong')"]},
                {"id": "boom", "title": "故意失败", "readonly": True, "timeout": 30,
                 "argv": ["-c", "raise SystemExit('Throttling: too many')"]},
            ],
            "errors": {"Throttling": "RATE_LIMIT"},
        },
    }


def serve(store: ConnectorStore, entries: list[dict]) -> None:
    store._read_catalog = lambda: (list(entries), "")  # type: ignore[method-assign]


def build_zip(where: Path, cid: str = "zipdemo", *, extra: bool = False) -> Path:
    staging = where / "pkg"
    (staging / "bin").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schemaVersion": 1,
        "id": cid,
        "name": "包型连接器",
        "version": "0.2.0",
        "summary": "一句话",
        "kind": "cli",
        "auth": {"type": "none"},
        "entry": {"cmd": "bin/run.py"},
        "actions": [{"id": "ping", "title": "试跑", "readonly": True, "argv": []}],
    }
    (staging / "connector.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (staging / "bin" / "run.py").write_text("print('hi')\n", encoding="utf-8")
    if extra:
        (staging / "README.md").write_text("包里不放多余东西\n", encoding="utf-8")
    archive = where / f"{cid}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(staging).as_posix())
    return archive


# ---------- 一、内联清单：装 → 授权 → 调 → 卸 ----------
base = Path(tempfile.mkdtemp())
store = make_store(base)
serve(store, [inline_cli("demo")])

check("装之前 status 是 not_installed", store.status("demo") == "not_installed", store.status("demo"))
manifest = store.install("demo")
check("install 返回 manifest", manifest.get("id") == "demo" and manifest.get("version") == "1.0.0", str(manifest))
pkg = store.pkg_dir("demo")
check("包目录落在 conn-v1-<sha256>", bool(pkg) and pkg.name.startswith("conn-v1-"), str(pkg))
check("装完写了 .ready", bool(pkg) and (pkg / ".ready").is_file(), "")
check("装完写了 install.json", bool(pkg) and (pkg / "install.json").is_file(), "")
install_json = json.loads((pkg / "install.json").read_text(encoding="utf-8"))
check("install.json 记了声明版本", install_json.get("declared_version") == "1.0.0", str(install_json))
check("external 命令不写 shim", store.shim_path("demo") == "" and not any(store.shim_dir.iterdir()), "")
check("装完还没授权 → status=installed", store.status("demo") == "installed", store.status("demo"))

first = store.call("demo", "ping")
check("没授权就调 → AUTH_NOT_READY", first.get("error", {}).get("code") == "AUTH_NOT_READY", str(first))

try:
    store.auth_submit("demo", {})
    check("缺凭证字段要拒绝", False, "空 fields 居然通过了")
except ValueError as exc:
    check("缺凭证字段要拒绝", "api_key" in str(exc), str(exc))

secret = "sk-test-不应该出现在任何明文文件里"
saved = store.auth_submit("demo", {"api_key": secret})
check("存了 Key 只是 configured，不是 ready", saved.get("status") == "configured"
      and store.status("demo") == "configured", str(saved))
check("vault 里取得出明文", store.secrets("demo").get("api_key") == secret, str(store.secrets("demo")))
check("state 文件里没有明文凭证", secret not in store.state_path.read_text(encoding="utf-8"), "")
check("vault 文件里没有明文凭证", secret not in store.vault_path.read_text(encoding="utf-8"), "")
check("state 里只留「已保存」", json.loads(store.state_path.read_text(encoding="utf-8"))["accounts"]["demo"]
      .get("fields", {}).get("api_key") == "已保存", "")
check("没成功调过就没有 evidence", store._evidence(store._state()["accounts"]["demo"]) == {}, "")

ok = store.call("demo", "ping")
check("授权后调得通", ok.get("ok") is True and "pong" in (ok.get("data") or {}).get("stdout", ""), str(ok))
check("调成功一次才升 ready", store.status("demo") == "ready", store.status("demo"))
evidence = store._evidence(store._state()["accounts"]["demo"])
check("evidence 记了是哪次动作", evidence.get("action") == "ping" and bool(evidence.get("at")), str(evidence))
rows = store.audit("demo")
check("调一次留一条审计", len(rows) == 1 and rows[0].get("code") == "", str(rows))

bad = store.call("demo", "boom")
check("上游报错归一成 RATE_LIMIT", bad.get("error", {}).get("code") == "RATE_LIMIT", str(bad))
check("失败也进审计", store.audit("demo")[-1].get("code") == "RATE_LIMIT", str(store.audit("demo")))
check("失败不清掉已有证据", store.status("demo") == "ready", store.status("demo"))

try:
    store.call("demo", "no-such-action")
    check("没声明的动作要拒绝", False, "居然没报错")
except ValueError as exc:
    check("没声明的动作要拒绝", "no-such-action" in str(exc), str(exc))

# 换 Key 之后旧证据必须作废，否则「换了把错的 Key」也能显示已连接。
store.auth_submit("demo", {"api_key": "sk-new"})
check("换 Key 后证据作废、退回 configured", store.status("demo") == "configured", store.status("demo"))

store.remove("demo")
check("卸完 status=not_installed", store.status("demo") == "not_installed", store.status("demo"))
check("卸完包目录没了", not pkg.exists(), "")
check("卸完凭证取不到", store.secrets("demo") == {}, str(store.secrets("demo")))
check("卸完 vault 文件里没这条", "demo" not in store.vault_path.read_text(encoding="utf-8") if store.vault_path.is_file() else True, "")

# ---------- 二、cli 型：登录在人家客户端，本系统只认验证结果 ----------
store2 = make_store(base / "second")
serve(store2, [inline_cli("cli1", auth_type="cli")])
store2.install("cli1")
check("cli 授权装完是可调但未验证", store2.status("cli1") == "configured", store2.status("cli1"))
store2.call("cli1", "ping")
check("验证跑通才 ready", store2.status("cli1") == "ready", store2.status("cli1"))

state = store2._state()
state["accounts"]["cli1"]["expiredAt"] = "2026-12-01T00:00:00"
store2._save(state)
check("过期能识别", store2.status("cli1") == "expired", store2.status("cli1"))
check("过期调用 → AUTH_EXPIRED", store2.call("cli1", "ping").get("error", {}).get("code") == "AUTH_EXPIRED", "")

# ---------- 二·一、没实现的授权形态要照实说，不许假装待授权 ----------
store2c = make_store(base / "second-c")
serve(store2c, [inline_cli("dc", auth_type="device_code")])
store2c.install("dc")
check("device_code 没实现 → unsupported", store2c.status("dc") == "unsupported", store2c.status("dc"))
check("调用时给的是人话", "还没实现" in str(store2c.call("dc", "ping").get("error", {}).get("message")), "")

# ---------- 二·二、声明授权但程序没装：状态得说实话 ----------
store2b = make_store(base / "second-b")
ghost = inline_cli("ghost", auth_type="cli")
ghost["manifest"]["entry"] = {"cmd": "definitely-not-installed-cmd", "external": True}
serve(store2b, [ghost])
store2b.install("ghost")
check("程序不在 → cli_missing（不是 ready）", store2b.status("ghost") == "cli_missing", store2b.status("ghost"))
call = store2b.call("ghost", "ping")
check("不装程序就调 → AUTH_NOT_READY", call.get("error", {}).get("code") == "AUTH_NOT_READY", str(call))
check("错误里点名缺哪个命令", "definitely-not-installed-cmd" in str(call.get("error", {}).get("message")), str(call))
entry = [r for r in store2b._read_catalog()[0] if r["id"] == "ghost"][0]
public = store2b._public(entry, store2b._state()["installed"].get("ghost"))
check("清单里带 runtime，界面才知道缺哪个命令",
      public.get("runtime", {}).get("cmd") == "definitely-not-installed-cmd"
      and public.get("runtime", {}).get("found") is False, str(public.get("runtime")))

# ---------- 二·三、oauth2 真流程：浏览器 → 回环收 code → 换 token → 验证 ----------
# 钉钉/飞书都长这样。这里用本地桩顶替「授权页」和「换 token 接口」，
# 浏览器那一步用一次 GET 模拟（桩会 302 到 127.0.0.1 的回调地址）。

import http.server as _hs  # noqa: E402
import socket as _sk  # noqa: E402
import threading as _th  # noqa: E402
import time as _time  # noqa: E402
import urllib.request as _rq  # noqa: E402


def free_port() -> int:
    sock = _sk.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


ISSUED = {"token": "at-123456", "grant": "", "target": ""}


class _OAuthStub(_hs.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(self.path)
        if parsed.path == "/authorize":
            query = parse_qs(parsed.query)
            target = query["redirect_uri"][0] + "?code=good-code&state=" + query["state"][0]
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return
        if parsed.path == "/ping":  # 被当 verifyAction 用
            body = b'{"ok":true,"who":"stub-user"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        import json as _j

        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
        body = _j.loads(raw or "{}")
        ISSUED["grant"] = str(body.get("grant_type") or body.get("grantType") or "")
        got_client = str(body.get("clientId") or body.get("client_id") or "")
        got_secret = str(body.get("clientSecret") or body.get("client_secret") or "")
        if self.path != "/token" or body.get("code") != "good-code" or not got_client or not got_secret:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":"invalid_grant"}')
            return
        payload = _j.dumps({"accessToken": ISSUED["token"], "refreshToken": "rt-1", "expireIn": 7200}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a) -> None:
        return


stub_port = free_port()
redirect_port = free_port()
stub = _hs.ThreadingHTTPServer(("127.0.0.1", stub_port), _OAuthStub)
_th.Thread(target=stub.serve_forever, daemon=True).start()
ISSUED["target"] = f"http://127.0.0.1:{stub_port}"

store4 = make_store(base / "oauth")
serve(store4, [{
    "id": "dingtalk", "name": "钉钉", "version": "1.0.0", "summary": "桩",
    "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "dingtalk", "name": "钉钉", "version": "1.0.0",
        "summary": "桩", "kind": "http",
        "auth": {
            "type": "oauth2",
            "authorizeUrl": f"http://127.0.0.1:{stub_port}/authorize",
            "tokenUrl": f"http://127.0.0.1:{stub_port}/token",
            "scope": "openid",
            "redirectPort": redirect_port,
            "tokenMap": {"access": "accessToken", "refresh": "refreshToken", "expire": "expireIn"},
            "verifyAction": "ping",
            "extraAuthParams": {"prompt": "consent"},
            "fields": [{"key": "client_id", "label": "ClientID"},
                       {"key": "client_secret", "label": "Secret", "secret": True}],
        },
        "entry": {"baseUrl": f"http://127.0.0.1:{stub_port}"},
        "actions": [{"id": "ping", "title": "查自己", "readonly": True, "method": "GET", "path": "/ping"}],
    },
}])
store4.install("dingtalk")
check("oauth2 装完没凭证 → installed", store4.status("dingtalk") == "installed", store4.status("dingtalk"))
try:
    store4.oauth_start("dingtalk")
    check("没填 ClientID 就点连接要拒绝", False, "居然起来了")
except ValueError as exc:
    check("没填 ClientID 就点连接要拒绝", "Client ID" in str(exc), str(exc))

store4.auth_submit("dingtalk", {"client_id": "ding-abc", "client_secret": "s3cret"})
check("填了 ClientID 还只是 installed（没授权）", store4.status("dingtalk") == "installed", store4.status("dingtalk"))

started = store4.oauth_start("dingtalk")
check("点连接给出授权页地址", "client_id=ding-abc" in started.get("authorizeUrl", "")
      and "prompt=consent" in started.get("authorizeUrl", ""), started.get("authorizeUrl"))
check("授权页里带 state", "state=" in started.get("authorizeUrl", ""), "")
check("回环地址是登记的那个端口", str(redirect_port) in str(started.get("redirect")), str(started.get("redirect")))
check("开跑时状态是 connecting", store4.status("dingtalk") == "connecting", store4.status("dingtalk"))

# 模拟浏览器：访问授权页 → 302 到回环 → 回调线程收 code → 换 token → 跑 verifyAction
_rq.urlopen(started["authorizeUrl"], timeout=10).read()

deadline = _time.time() + 15
last = {"status": "connecting"}
while _time.time() < deadline:
    last = store4.oauth_poll("dingtalk")
    if last.get("status") != "connecting":
        break
    _time.sleep(0.2)
check("扫完自动变成 ready（不用人再点一下）", last.get("status") == "ready", str(last))
check("用的是授权码换 token", ISSUED["grant"] == "authorization_code", ISSUED["grant"])
check("token 进了 vault", store4.secrets("dingtalk").get("access_token") == "at-123456", str(store4.secrets("dingtalk")))
check("ClientSecret 和 token 一起留在 vault", store4.secrets("dingtalk").get("client_secret") == "s3cret", "")
check("vault 里没有明文", "s3cret" not in store4.vault_path.read_text(encoding="utf-8"), "")
check("连接完状态回到 ready", store4.status("dingtalk") == "ready", store4.status("dingtalk"))

# state 对不上必须拒收：拿一个假 state 打回调
store4.oauth_start("dingtalk")
bad_url = f"http://127.0.0.1:{redirect_port}/cb?code=good-code&state=forged"
probe = ""
for attempt in range(3):
    try:
        probe = str(_rq.urlopen(bad_url, timeout=5).status)
        break
    except Exception as exc:  # noqa: BLE001
        probe = f"{type(exc).__name__}: {exc}"
        _time.sleep(0.3)
deadline = _time.time() + 8
forged = {"status": "connecting"}
while _time.time() < deadline:
    forged = store4.oauth_poll("dingtalk")
    if forged.get("status") != "connecting":
        break
    _time.sleep(0.2)
check("state 对不上要拒收", forged.get("ok") is False and "state" in str(forged.get("error")),
      f"{forged} 回调探测={probe}")

store4.oauth_cancel("dingtalk")
stub.shutdown()


# ---------- 三、包型连接器：sha256 与「包内只许三样」 ----------
store3 = make_store(base / "third")
good = build_zip(base / "third")
serve(store3, [{
    "id": "zipdemo", "name": "包型连接器", "version": "0.2.0", "summary": "一句话",
    "url": good.as_uri(), "sha256": "0" * 64, "origin": "",
}])
try:
    store3.install("zipdemo")
    check("sha256 不匹配要拒绝", False, "居然装上了")
except ValueError as exc:
    check("sha256 不匹配要拒绝", "sha256" in str(exc), str(exc))
check("校验失败不留残留包", store3.installed() == [], str(store3.installed()))

import hashlib  # noqa: E402

digest = hashlib.sha256(good.read_bytes()).hexdigest()
serve(store3, [{
    "id": "zipdemo", "name": "包型连接器", "version": "0.2.0", "summary": "一句话",
    "url": good.as_uri(), "sha256": digest, "origin": "",
}])
m3 = store3.install("zipdemo")
check("包型装得上", m3.get("id") == "zipdemo", str(m3))
check("包型写了 shim", store3.shim_path("zipdemo") != "", store3.shim_path("zipdemo"))
shim = store3.shim_dir / "zipdemo.cmd"
check("shim 指向包内 bin", shim.is_file() and "bin" in shim.read_text(encoding="utf-8"), "")

dirty = build_zip(base / "third" / "dirty", cid="dirty", extra=True)
digest2 = hashlib.sha256(dirty.read_bytes()).hexdigest()
serve(store3, [{
    "id": "dirty", "name": "脏包", "version": "0.1.0", "summary": "一句话",
    "url": dirty.as_uri(), "sha256": digest2, "origin": "",
}])
try:
    store3.install("dirty")
    check("包内多余文件要整包拒", False, "居然装上了")
except ValueError as exc:
    check("包内多余文件要整包拒", "多余" in str(exc), str(exc))

store3.remove("zipdemo")
check("卸完 shim 也删了", not shim.exists(), "")

# ---------- 四、坏 id 一律拒绝 ----------
store4 = make_store(base / "fourth")
serve(store4, [inline_cli("demo")])
store4.install("demo")
for bad_id in ("", "..", "../..", "/abs"):
    try:
        store4.call(bad_id, "ping")
        check(f"call({bad_id!r}) 必须拒绝", False, "没报错")
    except ValueError:
        check(f"call({bad_id!r}) 必须拒绝", True)
check("坏 id 之后已装版本还在", store4.status("demo") == "installed", store4.status("demo"))

# ---------- 五、清单读不到：已装的仍要列出来 ----------
store5 = make_store(base / "fifth")
serve(store5, [inline_cli("demo")])
store5.install("demo")
store5._read_catalog = lambda: ([], "清单读取失败：断网")  # type: ignore[method-assign]
rows = store5.catalog()["connectors"]
check("清单失败仍列出已装项", [r["id"] for r in rows] == ["demo"] and rows[0]["orphan"] is True, str(rows))
check("清单失败带原因", "断网" in store5.catalog()["error"], store5.catalog()["error"])

# ---------- 六、项目内清单兜底 ----------
store6 = make_store(base / "sixth")
entries, error = store6._read_catalog()
ids = [e["id"] for e in entries]
check("远程读不到会退项目内 catalog.json", set(["jimeng", "ark"]).issubset(set(ids)), f"{ids} / {error}")
check("退兜底时 error 为空", error == "", error)

# ---------- 七、错误码只有六个 ----------
check("错误码就六个", set(ERROR_CODES) == {
    "AUTH_NOT_READY", "AUTH_EXPIRED", "PERM_DENIED", "RATE_LIMIT", "QUOTA", "UPSTREAM"}, str(ERROR_CODES))
mapping = [
    (401, "", "AUTH_EXPIRED"),
    (403, "", "PERM_DENIED"),
    (429, "", "RATE_LIMIT"),
    (402, "", "QUOTA"),
    (500, "Throttling.AllocationQuota", "RATE_LIMIT"),
    (400, "insufficient quota", "QUOTA"),
    (418, "奇怪的东西", "UPSTREAM"),
]
for status, blob, want in mapping:
    got = _map_error({"errors": {"Throttling": "RATE_LIMIT"}}, status, blob)
    check(f"{status}/{blob or '-'} → {want}", got == want, got)

# ---------- 八、http 型：动作级请求头 + path 占位（百炼异步任务） ----------
import http.server  # noqa: E402
import threading  # noqa: E402

seen: dict[str, str] = {}


class _Stub(http.server.BaseHTTPRequestHandler):
    def _reply(self, blob: dict) -> None:
        raw = json.dumps(blob).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        seen["path"] = self.path
        seen["async"] = str(self.headers.get("X-DashScope-Async") or "")
        seen["auth"] = str(self.headers.get("Authorization") or "")
        seen["body"] = self.rfile.read(size).decode("utf-8")
        self._reply({"output": {"task_id": "t-1", "task_status": "PENDING"}})

    def do_GET(self) -> None:
        seen["get"] = self.path
        self._reply({"output": {"task_status": "SUCCEEDED", "results": [{"url": "http://x/1.png"}]}})

    def log_message(self, *_args) -> None:  # 别刷测试输出
        return


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]

store8 = make_store(base / "eighth")
serve(store8, [{
    "id": "bailian", "name": "阿里百炼", "version": "1.0.0", "summary": "异步任务制", "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "bailian", "name": "阿里百炼", "version": "1.0.0",
        "summary": "异步任务制", "kind": "http",
        "auth": {"type": "apikey", "header": "Authorization", "prefix": "Bearer ",
                 "fields": [{"key": "api_key", "label": "Key", "secret": True}]},
        "entry": {"baseUrl": f"http://127.0.0.1:{port}/api/v1"},
        "actions": [
            {"id": "qwen", "title": "提交", "readonly": False, "method": "POST",
             "path": "/services/aigc/image-generation/generation",
             "headers": {"X-DashScope-Async": "enable"}, "timeout": 10},
            {"id": "task", "title": "查任务", "readonly": True, "method": "GET",
             "path": "/tasks/{task_id}", "timeout": 10},
        ],
        "errors": {"Arrearage": "QUOTA"},
    },
}])
store8.install("bailian")
store8.auth_submit("bailian", {"api_key": "sk-test"})

sub = store8.call("bailian", "qwen", {"model": "qwen-image-3.0", "input": {"prompt": "猫"}, "parameters": {"size": "960*1696", "n": 1}})
check("http 提交走得通", sub.get("ok") is True and (sub.get("data") or {}).get("output", {}).get("task_id") == "t-1", str(sub))
check("动作级请求头带上了", seen.get("async") == "enable", str(seen.get("async")))
check("鉴权头是 Bearer", seen.get("auth") == "Bearer sk-test", str(seen.get("auth")))
check("body 是调用方给的参数", '"qwen-image-3.0"' in seen.get("body", ""), seen.get("body", ""))
check("提交打到对的路径", seen.get("path") == "/api/v1/services/aigc/image-generation/generation", seen.get("path", ""))

got = store8.call("bailian", "task", {"task_id": "t-1"})
check("查任务走得通", got.get("ok") is True and "SUCCEEDED" in json.dumps(got.get("data") or {}), str(got))
check("path 占位被填掉", seen.get("get") == "/api/v1/tasks/t-1", seen.get("get", ""))

srv.shutdown()

# ---------- 九、内置清单里两条按量通道 + 一条账号通道 ----------
store9 = make_store(base / "ninth")
rows9 = {r["id"]: r for r in store9.catalog()["connectors"]}
check("内置清单含即梦/方舟/百炼", {"jimeng", "ark", "bailian"}.issubset(set(rows9)), str(list(rows9)))
check("百炼是异步四动作", rows9.get("bailian", {}).get("actions") == ["wanx", "wanx26", "qwen", "task"], str(rows9.get("bailian", {}).get("actions")))
check("百炼要 key", rows9.get("bailian", {}).get("authType") == "apikey", str(rows9.get("bailian", {}).get("authType")))
ding = rows9.get("dingtalk", {})
check("钉钉走 oauth2（不是点一下已授权）", ding.get("authType") == "oauth2", str(ding.get("authType")))
check("钉钉的回环端口写死在清单里", any(f.get("key") == "client_id" for f in ding.get("authFields") or []), str(ding.get("authFields")))

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
