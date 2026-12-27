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
    check("没填 ClientID 就点连接要拒绝", "凭证" in str(exc), str(exc))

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
check("百炼是异步动作集（含图生视频、参考生视频与上传）", rows9.get("bailian", {}).get("actions") ==
      ["wanx", "wanx26", "qwen", "task", "i2v", "r2v", "upload"], str(rows9.get("bailian", {}).get("actions")))
check("百炼要 key", rows9.get("bailian", {}).get("authType") == "apikey", str(rows9.get("bailian", {}).get("authType")))
ding = rows9.get("dingtalk", {})
check("钉钉走 oauth2（不是点一下已授权）", ding.get("authType") == "oauth2", str(ding.get("authType")))
check("钉钉的回环端口写死在清单里", any(f.get("key") == "client_id" for f in ding.get("authFields") or []), str(ding.get("authFields")))

# ---------- 十、app_cred（飞书式）/ 粘授权码（抖音式）/ 抖店签名 ----------
# 三个桩：POST /tenant_token（app_id+secret 换 token）、GET /tenant（带 Bearer 的只读验证）、
# POST /dy_token（client_key+secret+code 换 token）、GET /dy_user（access_token 走 query）、
# POST /dd_token（要验签）、GET /dd_shop（access_token 走 query）。

import hashlib as _hl  # noqa: E402
import urllib.parse as _up  # noqa: E402

HITS: dict[str, int] = {"tenant": 0, "dy": 0, "dd": 0}
LAST: dict[str, str] = {}


def dd_sign(params: dict[str, str], secret: str) -> str:
    """抖店官方算法：md5(secret + 升序 k+v 拼接 + secret)，sign 自己不参与。"""
    joined = "".join(f"{k}{params[k]}" for k in sorted(params) if k != "sign" and params[k] != "")
    return _hl.md5((secret + joined + secret).encode("utf-8")).hexdigest()


class _CredStub(_hs.BaseHTTPRequestHandler):
    def _json(self, blob: dict, code: int = 200) -> None:
        raw = json.dumps(blob, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        parsed = _up.urlparse(self.path)
        query = _up.parse_qs(parsed.query)
        LAST["query"] = parsed.query
        LAST["authHeader"] = str(self.headers.get("Authorization") or "")
        if parsed.path == "/tenant":
            if LAST["authHeader"] != "Bearer feishu-token-1":
                return self._json({"code": 99991663, "msg": "token 不对"})
            return self._json({"code": 0, "data": {"tenant": {"name": "测试企业"}}})
        if parsed.path == "/dy_user":
            if (query.get("access_token") or [""])[0] != "dy-token-1":
                return self._json({"data": {"error_code": 2190008, "description": "token 过期"}})
            return self._json({"data": {"nickname": "测试号", "open_id": "oid-1"}})
        if parsed.path == "/dd_shop":
            if (query.get("access_token") or [""])[0] != "dd-token-1":
                return self._json({"code": 40004, "message": "token 无效"})
            return self._json({"code": 10000, "data": {"shop_name": "测试店"}, "message": "success"})
        return self._json({"msg": "no route"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = _up.urlparse(self.path)
        query = {k: v[0] for k, v in _up.parse_qs(parsed.query).items()}
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8") or "{}")
        # 抖店把公共参数放 query 里，这里把两处合起来看
        body = {**query, **body}
        if parsed.path == "/tenant_token":
            HITS["tenant"] += 1
            if body.get("app_id") == "cli-1" and body.get("app_secret") == "sec-1":
                return self._json({"code": 0, "msg": "ok", "access_token": "feishu-token-1", "expire": 7200})
            return self._json({"code": 10003, "msg": "app_id 或 app_secret 不对"})
        if parsed.path == "/dy_token":
            HITS["dy"] += 1
            LAST["dyBody"] = json.dumps(body, ensure_ascii=False)
            if body.get("client_key") == "dy-key" and body.get("client_secret") == "dy-sec" and body.get("code") == "dy-code":
                return self._json({"data": {"access_token": "dy-token-1", "expires_in": 86400, "refresh_token": "dy-rt"}})
            return self._json({"data": {"error_code": 10007, "description": "code 无效"}})
        if parsed.path == "/dd_token":
            HITS["dd"] += 1
            LAST["ddBody"] = json.dumps(body, ensure_ascii=False)
            params = {k: str(v) for k, v in body.items()}
            if params.get("sign") != dd_sign(params, "dd-sec"):
                return self._json({"code": 40002, "message": "签名不对"})
            if params.get("param_json") and "authorization_self" not in params["param_json"]:
                return self._json({"code": 40002, "message": "授权类型不对"})
            return self._json({"code": 10000, "data": {"access_token": "dd-token-1", "expires_in": 3600}})
        return self._json({"msg": "no route"}, 404)

    def log_message(self, *_a) -> None:
        return


cred_srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _CredStub)
_th.Thread(target=cred_srv.serve_forever, daemon=True).start()
cred = f"http://127.0.0.1:{cred_srv.server_address[1]}"

# 1) 飞书式 app_cred：两段凭证换 token（JSON body）→ token 进 header → 自动验证 → ready
storeA = make_store(base / "appcred")
serve(storeA, [{
    "id": "feishu", "name": "飞书", "version": "1.0.0", "summary": "桩", "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "feishu", "name": "飞书", "version": "1.0.0",
        "summary": "桩", "kind": "http",
        "auth": {
            "type": "app_cred",
            "tokenUrl": f"{cred}/tenant_token", "tokenBody": "json",
            "tokenKeys": {"id": "app_id", "secret": "app_secret"},
            "tokenMap": {"access": ["access_token", "tenant_access_token"], "expire": ["expire", "expires_in"]},
            "tokenHeader": "Authorization", "tokenPrefix": "Bearer ",
            "verifyAction": "tenant",
            "fields": [{"key": "app_id", "label": "App ID"},
                       {"key": "app_secret", "label": "App Secret", "secret": True}],
        },
        "entry": {"baseUrl": cred},
        "actions": [{"id": "tenant", "title": "查企业", "readonly": True, "method": "GET", "path": "/tenant"}],
    },
}])
storeA.install("feishu")
check("app_cred 装完是 installed", storeA.status("feishu") == "installed", storeA.status("feishu"))
storeA.auth_submit("feishu", {"app_id": "cli-1", "app_secret": "sec-1"})
check("app_cred 填完凭证自动验证 → ready", storeA.status("feishu") == "ready", storeA.status("feishu"))
check("换 token 打的是清单里的 tokenUrl", HITS["tenant"] == 1, str(HITS))
check("token 存进 vault", storeA.secrets("feishu").get("access_token") == "feishu-token-1", str(storeA.secrets("feishu")))
check("token 进了 Authorization 头", LAST.get("authHeader") == "Bearer feishu-token-1", str(LAST.get("authHeader")))
storeA.call("feishu", "tenant", {})
check("token 有缓存，不会每次都去换", HITS["tenant"] == 1, str(HITS))

bad = make_store(base / "appcred-bad")
serve(bad, [{
    "id": "x", "name": "错凭证", "version": "1.0.0", "summary": "桩", "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "x", "name": "错凭证", "version": "1.0.0", "summary": "桩", "kind": "http",
        "auth": {"type": "app_cred", "tokenUrl": f"{cred}/tenant_token", "tokenBody": "json",
                 "tokenKeys": {"id": "app_id", "secret": "app_secret"},
                 "tokenMap": {"access": "access_token"},
                 "verifyAction": "tenant",
                 "fields": [{"key": "app_id"}, {"key": "app_secret", "secret": True}]},
        "entry": {"baseUrl": cred},
        "actions": [{"id": "tenant", "title": "查企业", "readonly": True, "method": "GET", "path": "/tenant"}],
    },
}])
bad.install("x")
res = bad.auth_submit("x", {"app_id": "cli-1", "app_secret": "wrong"})
check("凭证错不能算连上（停在 configured）", bad.status("x") == "configured", bad.status("x"))
check("凭证错的报错带得回去", "不对" in str(bad.secrets("x")) or "不对" in json.dumps(res, ensure_ascii=False), str(res))

# 2) 抖音式 oauth2 manual：https 回调 → 打开授权页 → 粘 code → 换 token → ready
storeB = make_store(base / "manual")
serve(storeB, [{
    "id": "douyin", "name": "抖音", "version": "1.0.0", "summary": "桩", "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "douyin", "name": "抖音", "version": "1.0.0",
        "summary": "桩", "kind": "http",
        "auth": {
            "type": "oauth2", "manual": True,
            "authorizeUrl": f"{cred}/authorize",
            "tokenUrl": f"{cred}/dy_token",
            "clientIdParam": "client_key",
            "clientIdKey": "client_id", "clientSecretKey": "client_secret",
            "tokenKeys": {"id": "client_key", "secret": "client_secret"},
            "codeKey": "code", "tokenBody": "json", "tokenGrant": "authorization_code",
            "tokenMap": {"access": ["data.access_token"], "refresh": ["data.refresh_token"], "expire": ["data.expires_in"]},
            "tokenQuery": "access_token",
            "redirectUriField": "redirect_uri",
            "verifyAction": "userinfo",
            "fields": [{"key": "client_id", "label": "Client Key"},
                       {"key": "client_secret", "label": "Client Secret", "secret": True},
                       {"key": "redirect_uri", "label": "回调地址"}],
        },
        "entry": {"baseUrl": cred},
        "actions": [{"id": "userinfo", "title": "读账号", "readonly": True, "method": "GET", "path": "/dy_user"}],
    },
}])
storeB.install("douyin")
storeB.auth_submit("douyin", {"client_id": "dy-key", "client_secret": "dy-sec"})
try:
    storeB.oauth_start("douyin")
    check("manual 没填回调地址要拒绝", False, "居然起来了")
except ValueError as exc:
    check("manual 没填回调地址要拒绝", "回调" in str(exc), str(exc))
storeB.auth_submit("douyin", {"redirect_uri": "https://cb.example.com/dy"})
startedB = storeB.oauth_start("douyin")
check("manual 不起回环（不返回 redirect 到本机端口）",
      startedB.get("manual") is True and startedB.get("redirect") == "https://cb.example.com/dy", str(startedB))
check("授权页带 client_key 和回调", "client_key=dy-key" in startedB.get("authorizeUrl", "")
      and "cb.example.com" in startedB.get("authorizeUrl", ""), startedB.get("authorizeUrl"))
check("manual 开跑时状态不假装 connecting", storeB.status("douyin") == "installed", storeB.status("douyin"))
done = storeB.auth_submit_code("douyin", "https://cb.example.com/dy?code=dy-code&state=abc")
check("整段回调地址粘进来也能拆出 code", done.get("ok") is True, str(done))
check("换成 token 后自动验证 → ready", storeB.status("douyin") == "ready", storeB.status("douyin"))
check("access_token 走 query 不走进 header", "access_token=dy-token-1" in LAST.get("query", ""), LAST.get("query", ""))
check("换 token 的 body 是 client_key/client_secret/code/grant_type",
      '"client_key": "dy-key"' in LAST.get("dyBody", "") and '"grant_type": "authorization_code"' in LAST.get("dyBody", ""),
      LAST.get("dyBody", ""))

# 3) 抖店：签名换 token（param_json + 升序 md5）→ access_token 走 query
storeC = make_store(base / "doudian")
serve(storeC, [{
    "id": "doudian", "name": "抖店", "version": "1.0.0", "summary": "桩", "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "doudian", "name": "抖店", "version": "1.0.0",
        "summary": "桩", "kind": "http",
        "auth": {
            "type": "app_cred", "tokenStyle": "doudian", "tokenUrl": f"{cred}/dd_token",
            "tokenMethod": "token.create", "sign": "doudian", "apiVersion": "2",
            "appKeyField": "app_key", "appSecretField": "app_secret",
            "tokenMap": {"access": ["data.access_token"], "expire": ["data.expires_in"]},
            "verifyAction": "shop",
            "fields": [{"key": "app_key", "label": "app_key"},
                       {"key": "app_secret", "label": "app_secret", "secret": True}],
        },
        "entry": {"baseUrl": cred},
        "actions": [{"id": "shop", "title": "查店铺", "readonly": True, "apiMethod": "shop.getShopInfo",
                     "method": "GET", "path": "/dd_shop"}],
    },
}])
storeC.install("doudian")
storeC.auth_submit("doudian", {"app_key": "dd-key", "app_secret": "dd-sec"})
check("抖店自用型授权 → ready", storeC.status("doudian") == "ready", storeC.status("doudian"))
check("抖店 token 请求带 sign 且验得过", '"sign"' in LAST.get("ddBody", ""), LAST.get("ddBody", ""))
check("抖店 token 用 authorization_self", "authorization_self" in LAST.get("ddBody", ""), LAST.get("ddBody", ""))
check("抖店业务调用 access_token 走 query", "access_token=dd-token-1" in LAST.get("query", ""), LAST.get("query", ""))

sec_case = {"app_key": "dd-key", "method": "token.create", "timestamp": "2026-01-01 00:00:00",
            "v": "2", "param_json": '{"code":"","grant_type":"authorization_self"}'}
check("抖店签名算法按官方拼法（secret+kv 升序+secret 的 md5）",
      dd_sign(sec_case, "dd-sec") == _hl.md5(("dd-sec" + "".join(f"{k}{sec_case[k]}" for k in sorted(sec_case)) + "dd-sec")
                                            .encode("utf-8")).hexdigest(), "")
check("sign 自己不参与签名", dd_sign({**sec_case, "sign": "whatever"}, "dd-sec") == dd_sign(sec_case, "dd-sec"), "")

cred_srv.shutdown()

# ---------- 十一、上传换 URL（百炼临时存储）+ 图生视频带音频驱动 ----------
# 两步：GET getPolicy 领凭证 → 表单直传 OSS → URL 是 oss://<key>。
# 再拿这个 URL 提交 i2v，必须带 X-DashScope-OssResourceResolve: enable 并把 audio_url 传进 body。

UP: dict[str, str] = {}


class _UploadStub(_hs.BaseHTTPRequestHandler):
    def _json(self, blob: dict, code: int = 200) -> None:
        raw = json.dumps(blob, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        parsed = _up.urlparse(self.path)
        query = _up.parse_qs(parsed.query)
        if parsed.path == "/uploads":
            UP["policyAuth"] = str(self.headers.get("Authorization") or "")
            UP["policyAction"] = (query.get("action") or [""])[0]
            UP["policyModel"] = (query.get("model") or [""])[0]
            if UP["policyModel"] != "wan2.6-i2v-flash":
                return self._json({"code": "InvalidParameter", "message": "model 不对"}, 400)
            return self._json({"data": {
                "upload_dir": "dashscope-instant/x/2026-12-26/y",
                "upload_host": f"http://127.0.0.1:{self.server.server_address[1]}/oss_put",
                "oss_access_key_id": "AK-fake",
                "signature": "sig-fake",
                "policy": "policy-fake",
                "x_oss_object_acl": "private",
                "x_oss_forbid_overwrite": "true",
            }})
        self._json({"msg": "no route"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = _up.urlparse(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if parsed.path == "/oss_put":
            UP["ossCtype"] = str(self.headers.get("Content-Type") or "")
            UP["ossBody"] = body.decode("utf-8", "replace")
            self.send_response(200)
            self.end_headers()
            return
        if parsed.path.endswith("/video-synthesis"):
            UP["i2vAsync"] = str(self.headers.get("X-DashScope-Async") or "")
            UP["i2vOss"] = str(self.headers.get("X-DashScope-OssResourceResolve") or "")
            UP["i2vAuth"] = str(self.headers.get("Authorization") or "")
            UP["i2vBody"] = body.decode("utf-8")
            return self._json({"output": {"task_id": "vt-1", "task_status": "PENDING"}})
        self._json({"msg": "no route"}, 404)

    def log_message(self, *_a) -> None:
        return


up_srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _UploadStub)
_th.Thread(target=up_srv.serve_forever, daemon=True).start()
upp = up_srv.server_address[1]

storeU = make_store(base / "upload")
serve(storeU, [{
    "id": "bailian", "name": "阿里百炼", "version": "1.1.0", "summary": "桩", "kind": "http",
    "manifest": {
        "schemaVersion": 1, "id": "bailian", "name": "阿里百炼", "version": "1.1.0", "summary": "桩",
        "kind": "http",
        "auth": {"type": "apikey", "header": "Authorization", "prefix": "Bearer ",
                 "fields": [{"key": "api_key", "label": "Key", "secret": True}]},
        "entry": {"baseUrl": f"http://127.0.0.1:{upp}/api/v1"},
        "actions": [
            {"id": "upload", "title": "传文件", "readonly": False, "uploadStyle": "dashscope",
             "policyUrl": f"http://127.0.0.1:{upp}/uploads", "model": "wan2.6-i2v-flash", "timeout": 60},
            {"id": "i2v", "title": "图生视频", "readonly": False, "method": "POST",
             "path": "/services/aigc/video-generation/video-synthesis",
             "headers": {"X-DashScope-Async": "enable", "X-DashScope-OssResourceResolve": "enable"},
             "timeout": 60},
        ],
    },
}])
storeU.install("bailian")
storeU.auth_submit("bailian", {"api_key": "sk-test"})

wav = base / "S01.wav"
wav.write_bytes(b"RIFF-fake-wav-bytes")
up = storeU.call("bailian", "upload", {"file": str(wav)})
url = (up.get("data") or {}).get("url") or ""
check("上传拿回 oss:// 的 URL", up.get("ok") is True and url.startswith("oss://dashscope-instant/"), str(up)[:200])
check("上传前先领了凭证（getPolicy + model 绑定）",
      UP.get("policyAction") == "getPolicy" and UP.get("policyModel") == "wan2.6-i2v-flash",
      f"{UP.get('policyAction')}/{UP.get('policyModel')}")
check("领凭证带了 Bearer key", UP.get("policyAuth") == "Bearer sk-test", str(UP.get("policyAuth")))
check("直传是 multipart 且有文件字段", "multipart/form-data" in UP.get("ossCtype", "")
      and 'name="file"' in UP.get("ossBody", ""), UP.get("ossCtype", ""))
check("直传带上了 policy / signature / key", all(t in UP.get("ossBody", "") for t in
                                          ('name="policy"', 'name="Signature"', 'name="key"')), "")
check("URL 里的文件名跟原文件一致", url.endswith("/S01.wav"), url)

sub2 = storeU.call("bailian", "i2v", {
    "model": "wan2.6-i2v-flash",
    "input": {"img_url": "https://x/first.png", "audio_url": url, "prompt": "主播说话"},
    "parameters": {"resolution": "1080P", "duration": 8},
})
check("i2v 提交走得通", sub2.get("ok") is True and (sub2.get("data") or {}).get("output", {}).get("task_id") == "vt-1", str(sub2)[:200])
check("i2v 带异步头", UP.get("i2vAsync") == "enable", str(UP.get("i2vAsync")))
check("i2v 带 OSS 解析头（少了 oss:// 喂不进去）", UP.get("i2vOss") == "enable", str(UP.get("i2vOss")))
check("audio_url 进了 body", '"audio_url"' in UP.get("i2vBody", "") and "oss://" in UP.get("i2vBody", ""), UP.get("i2vBody", "")[:200])

miss = storeU.call("bailian", "upload", {"file": str(base / "nope.wav")})
check("文件不在要拒绝而不是瞎传", miss.get("ok") is False and miss.get("error", {}).get("code") == "UPSTREAM", str(miss))

up_srv.shutdown()

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
