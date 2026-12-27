# -*- coding: utf-8 -*-
"""连接器：只管连接——装、判、授权、注入。

不联网、不敲任何第三方：CLI 一律换成「python -c」当替身，MCP 只验配置生成。
验的是边界：包里只许三样、状态只由本机事实推、Key 只进 vault、注入只给 worker 该要的。

跑法：py -3.12 tests\\test_connectors.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.connectors import (  # noqa: E402
    AUTH_TYPES,
    KINDS,
    STATUSES,
    ConnectorStore,
    _conn_id,
)

PY = sys.executable
FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name}  <<{extra}>>")


def expect(name: str, exc_type, fn, *needles: str) -> None:
    try:
        fn()
    except exc_type as exc:  # noqa: BLE001 - 就是要抓
        text = str(exc)
        miss = [n for n in needles if n not in text]
        check(name, not miss, f"缺关键词 {miss}：{text}")
        return
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"异常类型不对：{type(exc).__name__}: {exc}")
        return
    check(name, False, "居然没报错")


def zip_pkg(path: Path, files: dict[str, str]) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return hashlib.sha256(path.read_bytes()).hexdigest()


STATUS_OK = "import sys; sys.exit(0)"
STATUS_BAD = "import sys; sys.exit(3)"
LOGIN_URL = "import time, sys; print('open https://login.example.com/auth now', flush=True); time.sleep(1.5)"


def cli_entry(cid: str, *, status: str = STATUS_OK, login: str = "", **over: object) -> dict:
    auth: dict = {"type": "cli", "hint": "在它自己那边登录"}
    if status:
        auth["status"] = {"argv": ["-c", status]}
    if login:
        auth["login"] = {"argv": ["-c", login]}
    entry = {
        "id": cid, "name": cid, "version": "2.0.0", "summary": "替身 CLI", "kind": "cli",
        "entry": {"cmd": PY, "external": True},
        "auth": auth,
    }
    entry.update(over)
    return entry


def key_entry(cid: str = "mcpx") -> dict:
    return {
        "id": cid, "name": "替身 MCP", "version": "2.0.0", "summary": "替身 MCP", "kind": "mcp",
        "entry": {
            "url": "https://mcp.example.com/sse",
            "headers": {"Access-Token": "${DEMO_KEY}", "Content-Type": "application/json"},
        },
        "auth": {"type": "key", "fields": [{"key": "DEMO_KEY", "label": "API Key"}]},
    }


def inline(entry: dict, body: str = "# 替身能力说明\n\n- 敲 `demo --help`\n") -> dict:
    """内联清单：manifest 里带能力说明正文（清单就是这么发的）。"""
    out = json.loads(json.dumps(entry))
    manifest = {k: out[k] for k in ("id", "name", "version", "summary", "kind", "entry", "auth") if k in out}
    manifest["skill"] = body
    out["manifest"] = manifest
    return out


def make_store(root: Path, connectors: list[dict], tag: str = "d") -> tuple[ConnectorStore, Path]:
    proj = root / "proj"
    (proj / "connectors").mkdir(parents=True, exist_ok=True)
    (proj / "connectors" / "catalog.json").write_text(
        json.dumps({"version": "2.0.0", "connectors": connectors}, ensure_ascii=False), encoding="utf-8"
    )
    store = ConnectorStore(root / tag, project_root=proj, catalog_url=str(root / "nope" / "catalog.json"))
    return store, proj


print("== 一、装：内联清单 / zip 包 ==")
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
    root = Path(raw)
    store, proj = make_store(root, [inline(cli_entry("demo")), inline(key_entry())])
    got = store.install("demo")
    check("内联清单装上了", got.get("id") == "demo" and got.get("kind") == "cli", str(got)[:200])
    pkg = store.pkg_dir("demo")
    check("包目录名是 conn-v2-<sha256>", bool(pkg) and pkg.name.startswith("conn-v2-"), str(pkg))
    check("包里有 connector.json", bool(pkg) and (pkg / "connector.json").is_file(), str(pkg))
    check("包里有 skill/SKILL.md", bool(pkg) and (pkg / "skill" / "SKILL.md").is_file(), str(pkg))
    check("skill 正文原样落盘", "demo --help" in store.skill_text("demo"), store.skill_text("demo")[:80])
    check("manifest 里不留 skill 字段", "skill" not in (store.manifest("demo") or {}), str(store.manifest("demo"))[:120])
    check("装好后状态只由事实推", store.status("demo") in ("ready", "installed"), store.status("demo"))
    check("审计记了一笔 install", any(r["action"] == "install" for r in store.audit("demo")), str(store.audit("demo"))[:200])

    expect("装不存在的要报错并点名", ValueError, lambda: store.install("ghost"), "清单里没有", "ghost")
    expect("id 不合法要拒", ValueError, lambda: store.install("../etc"), "不合法")

    rows = {r["id"]: r for r in store.catalog()["connectors"]}
    check("清单里带上 hasSkill/runtime/usable",
          rows["demo"]["hasSkill"] is True and isinstance(rows["demo"]["usable"], bool), str(rows["demo"])[:200])
    check("没装的那条还标 installed=False", rows["mcpx"]["installed"] is False, str(rows["mcpx"])[:120])

    # ---- zip 包：包内只许三样
    good = zip_pkg(root / "good.zip", {
        "connector.json": json.dumps({
            "id": "zipcli", "name": "包型", "version": "2.0.0", "summary": "包型", "kind": "cli",
            "entry": {"cmd": "bin/cli.py"},
            "auth": {"type": "cli", "status": {"argv": ["--status"]}},
        }, ensure_ascii=False),
        "bin/cli.py": "print('hi')\n",
        "skill/SKILL.md": "# 包型说明\n",
    })
    extra = zip_pkg(root / "extra.zip", {
        "connector.json": json.dumps({"id": "extra", "name": "多文件", "version": "2.0.0", "summary": "", "kind": "cli",
                                      "entry": {"cmd": "bin/x.py"}, "auth": {"type": "cli"}}, ensure_ascii=False),
        "bin/x.py": "print('x')\n",
        "README.md": "不该在包里\n",
    })
    outside = zip_pkg(root / "outside.zip", {
        "connector.json": json.dumps({"id": "outside", "name": "越界", "version": "2.0.0", "summary": "", "kind": "cli",
                                      "entry": {"cmd": "../../Windows/System32/cmd.exe"}, "auth": {"type": "cli"}},
                                     ensure_ascii=False),
        "bin/x.py": "print('x')\n",
    })
    bad_type = zip_pkg(root / "badtype.zip", {
        "connector.json": json.dumps({"id": "badtype", "name": "怪类型", "version": "2.0.0", "summary": "", "kind": "http",
                                      "entry": {"url": "https://x.example"}, "auth": {"type": "cli"}},
                                     ensure_ascii=False),
        "bin/x.py": "print('x')\n",
    })
    no_key = zip_pkg(root / "nokey.zip", {
        "connector.json": json.dumps({"id": "nokey", "name": "缺字段", "version": "2.0.0", "summary": "", "kind": "mcp",
                                      "entry": {"url": "https://x.example"}, "auth": {"type": "key"}},
                                     ensure_ascii=False),
        "bin/x.py": "print('x')\n",
    })
    pack_cat = [
        {"id": "zipcli", "name": "包型", "version": "2.0.0", "summary": "包型", "kind": "cli",
         "url": (root / "good.zip").as_uri(), "sha256": good},
        {"id": "extra", "name": "多文件", "version": "2.0.0", "summary": "", "kind": "cli",
         "url": (root / "extra.zip").as_uri(), "sha256": extra},
        {"id": "outside", "name": "越界", "version": "2.0.0", "summary": "", "kind": "cli",
         "url": (root / "outside.zip").as_uri(), "sha256": outside},
        {"id": "badtype", "name": "怪类型", "version": "2.0.0", "summary": "", "kind": "http",
         "url": (root / "badtype.zip").as_uri(), "sha256": bad_type},
        {"id": "nokey", "name": "缺字段", "version": "2.0.0", "summary": "", "kind": "mcp",
         "url": (root / "nokey.zip").as_uri(), "sha256": no_key},
        {"id": "wrongsha", "name": "校验错", "version": "2.0.0", "summary": "", "kind": "cli",
         "url": (root / "good.zip").as_uri(), "sha256": "0" * 64},
    ]
    (proj / "connectors" / "catalog.json").write_text(
        json.dumps({"version": "2.0.0", "connectors": pack_cat}, ensure_ascii=False), encoding="utf-8"
    )
    store2 = ConnectorStore(root / "d2", project_root=proj, catalog_url=str(root / "nope.json"))
    store2.install("zipcli")
    zrow = {r["id"]: r for r in store2.catalog()["connectors"]}["zipcli"]
    check("zip 包装上了且带 skill", zrow["installed"] and zrow["hasSkill"], str(zrow)[:160])
    check("包内命令算在本机", (zrow.get("runtime") or {}).get("found") is True, str(zrow.get("runtime")))
    check("包内命令写了三条 shim", store2.shim_path("zipcli") != ""
          and all((store2.shim_dir / f"{'zipcli'}{s}").is_file() for s in (".cmd", ".ps1", "")),
          str([p.name for p in store2.shim_dir.iterdir()]))

    expect("包里多一个文件整包拒", ValueError, lambda: store2.install("extra"), "多余文件", "README.md")
    expect("entry 指到包外要拒", ValueError, lambda: store2.install("outside"), "指到包外")
    expect("kind 只许 cli/mcp", ValueError, lambda: store2.install("badtype"), "kind", str(KINDS))
    expect("key 型必须声明 fields", ValueError, lambda: store2.install("nokey"), "fields")
    expect("sha256 不对要拒", ValueError, lambda: store2.install("wrongsha"), "校验失败")

    print("\n== 二、判：状态只由本机事实推 ==")
    store3, proj3 = make_store(root, [
        inline(cli_entry("ok_cli")),
        inline(cli_entry("bad_cli", status=STATUS_BAD)),
        inline(cli_entry("no_status", status="")),
        inline(cli_entry("gone", entry={"cmd": "mb-cli-not-installed-xyz", "external": True},
                         auth={"type": "cli", "status": {"argv": ["--status"]}})),
        inline(key_entry()),
    ], tag="d3")
    for cid in ("ok_cli", "bad_cli", "no_status", "gone", "mcpx"):
        store3.install(cid)
    check("CLI 自报登录着 → ready", store3.status("ok_cli") == "ready", store3.status("ok_cli"))
    check("CLI 自报没登录 → installed", store3.status("bad_cli") == "installed", store3.status("bad_cli"))
    check("没声明 status 就按程序在算 ready", store3.status("no_status") == "ready", store3.status("no_status"))
    check("命令不在本机 → cli_missing", store3.status("gone") == "cli_missing", store3.status("gone"))
    check("key 型没 Key → installed", store3.status("mcpx") == "installed", store3.status("mcpx"))
    check("状态只能是那五个", set(STATUSES) == {"not_installed", "cli_missing", "installed", "connecting", "ready"}, str(STATUSES))

    print("\n== 三、授权：cli 跑它自己的登录，key 只进 vault ==")
    expect("cli 型不收 Key", ValueError, lambda: store3.auth_key("ok_cli", {"DEMO_KEY": "x"}), "不用填 Key")
    expect("key 型缺字段要拒", ValueError, lambda: store3.auth_key("mcpx", {}), "缺少字段", "DEMO_KEY")
    got = store3.auth_key("mcpx", {"DEMO_KEY": "sk-demo-123"}, label="替身")
    check("Key 存完 → ready", got.get("status") == "ready", str(got))
    check("Key 取得回来", store3.secrets("mcpx").get("DEMO_KEY") == "sk-demo-123", str(store3.secrets("mcpx")))
    vault_raw = store3.vault_path.read_text(encoding="utf-8")
    check("vault 里没有明文 Key", "sk-demo-123" not in vault_raw, vault_raw[:120])
    check("账号段只记「已保存」不记值",
          "sk-demo-123" not in json.dumps(store3.catalog(), ensure_ascii=False), "")
    got = store3.auth_clear("mcpx")
    check("清掉 Key 回 installed", got.get("status") == "installed" and not store3.secrets("mcpx"), str(got))

    store4, proj4 = make_store(root, [
        inline(cli_entry("login_ok", login=LOGIN_URL)),
        inline(cli_entry("no_login")),
    ], tag="d4")
    for cid in ("login_ok", "no_login"):
        store4.install(cid)
    started = store4.login_start("login_ok")
    check("点连接跑起 CLI 自己的登录命令", started.get("ok") is True and started.get("argv"), str(started)[:160])
    check("抓到 CLI 打出来的授权地址", "https://login.example.com/auth" in str(started.get("url")), str(started.get("url")))
    polled = store4.login_poll("login_ok")
    check("进程还活着就是连接中", polled.get("status") == "connecting", str(polled)[:120])
    check("连接中的算可用", ConnectorStore.usable("connecting"), "")
    for _ in range(40):
        polled = store4.login_poll("login_ok")
        if polled.get("status") != "connecting":
            break
        time.sleep(0.2)
    check("登录进程退出后问 CLI 自己判状态", polled.get("status") == "ready", str(polled)[:160])
    expect("没声明登录命令的要说清怎么手动授权", ValueError, lambda: store4.login_start("no_login"), "没有可自动执行的登录命令")
    expect("没装的点连接要报错", KeyError, lambda: store4.login_start("ghost"), "没有装")
    expect("check 没装的也要报错", KeyError, lambda: store4.check("ghost"), "没有装")

    print("\n== 四、注入：PATH / Key / MCP 配置 ==")
    env_cli = store2.env("zipcli")
    check("cli 型注入 PATH 指向 shim 目录", str(store2.shim_dir) in env_cli.get("PATH", ""), str(env_cli)[:200])
    check("cli 型注入能力说明路径", env_cli.get("MULTIBOT_CONN_SKILL", "").endswith("SKILL.md"), str(env_cli)[:200])
    env_ext = store4.env("login_ok")
    check("external 命令不写 shim、不注入 PATH", store4.shim_path("login_ok") == "" and "PATH" not in env_ext, str(env_ext)[:120])

    store3.auth_key("mcpx", {"DEMO_KEY": "sk-demo-123"})
    env_mcp = store3.env("mcpx")
    check("mcp 型注入 Key 变量", env_mcp.get("DEMO_KEY") == "sk-demo-123", str(env_mcp)[:200])
    check("mcp 型注入配置路径", env_mcp.get("MULTIBOT_MCP_CONFIG") == str(store3.mcp_path), str(env_mcp)[:200])
    check("mcp 型注入 server 名", env_mcp.get("MULTIBOT_MCP_SERVER") == "mcpx", str(env_mcp)[:200])
    blob = store3.mcp_servers()
    server = (blob.get("mcpServers") or {}).get("mcpx") or {}
    check("mcp.json 里占位符换成了真 Key",
          (server.get("headers") or {}).get("Access-Token") == "sk-demo-123", str(server)[:200])
    check("mcp.json 真落盘",
          store3.mcp_path.is_file() and "mcpServers" in store3.mcp_path.read_text(encoding="utf-8"), "")
    all_env = store3.all_env()
    check("合起来的注入带上 Key、不带技能路径",
          all_env.get("DEMO_KEY") == "sk-demo-123" and "MULTIBOT_CONN_SKILL" not in all_env, str(all_env)[:200])
    check("外部命令的连接不额外注入变量", store4.all_env() == {}, str(store4.all_env())[:120])

    store3.auth_clear("mcpx")
    blob = store3.mcp_servers()
    check("Key 没了就不往配置里塞半张", "mcpx" not in (blob.get("mcpServers") or {}), str(blob)[:160])

    print("\n== 四·五、worker 起进程时怎么拿到这些 ==")
    from core.agent_chat import AgentChatService

    chat = AgentChatService(root / "proj", root / "state" / "sessions.json")
    chat.tools_bin = str(root / "tools-bin")
    chat.worker_token = "tk"
    shim = str(store2.shim_dir)
    chat.connector_env_provider = lambda: {"PATH": f"{shim}{os.pathsep}C:/sys", "DEMO_KEY": "v1"}
    env = chat._env_for("bot-a", "chat-1", 0)
    check("连接器 shim 目录排在 PATH 最前", env["PATH"].startswith(shim + os.pathsep), env["PATH"][:120])
    check("multibot 自己的工具目录也还在 PATH 里", str(root / "tools-bin") in env["PATH"], env["PATH"][:160])
    check("Key 也注入了", env.get("DEMO_KEY") == "v1", str(env)[:160])
    check("身份变量没被连接器挤掉", env.get("MULTIBOT_WORKER_BOT") == "bot-a"
          and env.get("MULTIBOT_WORKER_TOKEN") == "tk", str(env)[:160])

    def boom() -> dict[str, str]:
        raise RuntimeError("连接器坏了")

    chat.connector_env_provider = boom
    env = chat._env_for("bot-a", "chat-1", 0)
    check("连接器坏了也不挡这一轮对话", env.get("MULTIBOT_WORKER_BOT") == "bot-a", str(env)[:160])

    print("\n== 五、授权矩阵 / 断开 ==")
    got = store4.set_grant("login_ok", "bot-a")
    check("记下谁能用这条线", got.get("ok") is True and (store4.grants().get("login_ok") or {}).get("bot-a") is True, str(store4.grants()))
    expect("没装的不能授权", KeyError, lambda: store4.set_grant("ghost", "bot-a"), "没有装")
    pkg = store4.pkg_dir("login_ok")
    store4.remove("login_ok")
    check("断开后状态回 not_installed", store4.status("login_ok") == "not_installed", store4.status("login_ok"))
    check("断开后包目录清掉", not (pkg and pkg.exists()), str(pkg))
    check("断开后 shim 记录清掉", store4.shim_path("login_ok") == "", "")
    expect("重复断开要报错", KeyError, lambda: store4.remove("login_ok"), "没有装")

    print("\n== 六、清单兜底与安全 ==")
    store5 = ConnectorStore(root / "d5", project_root=None, catalog_url=str(root / "nope.json"))
    listing = store5.catalog()
    check("清单读不到就明说、不装样子", bool(listing["error"]) and listing["connectors"] == [], str(listing)[:200])
    for bad in ("../x", "a/b", "", "连 接"):
        expect(f"id 拒 {bad!r}", ValueError, lambda b=bad: _conn_id(b), "不合法")

print("\n== 七、常量面 ==")
check("kind 只有 cli/mcp", KINDS == ("cli", "mcp"), str(KINDS))
check("auth 只剩 cli/key", AUTH_TYPES == ("cli", "key"), str(AUTH_TYPES))
check("状态五档", STATUSES == ("not_installed", "cli_missing", "installed", "connecting", "ready"), str(STATUSES))


def wait_stage(store: ConnectorStore, cid: str, goals: tuple[str, ...], timeout: float = 12.0) -> dict:
    """等一键连接走到某个阶段（后台线程在跑，这里只是轮询）。"""
    end = time.time() + timeout
    last: dict = {}
    while time.time() < end:
        last = store.connect_poll(cid)
        if str(last.get("stage")) in goals:
            return last
        time.sleep(0.2)
    return last


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root6 = Path(tmp)
    print("\n== 八、一键连接：一个按钮走完 ==")

    # 8.1 没落包 → 自动落包 → 跑它自己的登录 → 自己变 ready
    # 替身 CLI 照真机逻辑：登录态由它自己的 status 自报（JSON authenticated），不是看退出码
    marker = root6 / "logged-in.flag"
    login_py = (
        "import pathlib, time;"
        "print('open https://login.example.com/auth now', flush=True);"
        f"pathlib.Path(r'{marker}').write_text('1');"
        "time.sleep(0.5)"
    )
    status_py = (
        "import json, pathlib;"
        f"print(json.dumps({{'ok': True, 'data': {{'authenticated': pathlib.Path(r'{marker}').exists()}}}}))"
    )
    store6, _ = make_store(
        root6, [inline(cli_entry("one_click", status=status_py, login=login_py))], tag="e1"
    )
    started = store6.connect_start("one_click")
    check("点连接先回开始", started.get("stage") == "start", str(started))
    check("连接中算可用", store6.usable(store6.status("one_click")), store6.status("one_click"))
    done = wait_stage(store6, "one_click", ("ready", "failed", "need_program", "manual"))
    check("一条链自己连上", done.get("stage") == "ready", str(done)[:300])
    check("连上报 ready", done.get("status") == "ready", str(done)[:200])
    check("登录地址没丢", "login.example.com" in str(done.get("url") or ""), str(done)[:200])

    # 8.1b 本机早就授权过（比如在豆包里登过，凭据是同一份）：接上就行，不再 init 一遍
    store6b, _ = make_store(
        root6,
        [inline(cli_entry(
            "already", status="import json; print(json.dumps({'ok': True, 'data': {'authenticated': True}}))",
            login="import sys; print('已初始化', flush=True); sys.exit(1)",
        ))],
        tag="e1b",
    )
    store6b.connect_start("already")
    done = wait_stage(store6b, "already", ("ready", "failed", "need_program", "manual"))
    check("已授权过就直接 ready", done.get("stage") == "ready", str(done)[:300])
    check("已授权不再跑登录", str(done.get("url") or "") == "", str(done)[:200])

    # 8.2 缺程序、又没声明安装命令：不是死状态，但要说清得人自己装一次
    store7, _ = make_store(
        root6,
        [inline({**cli_entry("no_recipe"), "entry": {"cmd": "mb-no-such-cli-xyz", "external": True}})],
        tag="e2",
    )
    store7.connect_start("no_recipe")
    done = wait_stage(store7, "no_recipe", ("need_program", "failed", "ready"))
    check("缺程序且没安装命令 → need_program", done.get("stage") == "need_program", str(done)[:300])
    check("提示里点名到底缺哪个命令", "mb-no-such-cli-xyz" in str(done.get("error") or ""), str(done.get("error"))[:200])

    # 8.3 缺程序、连接器自带官方安装命令：连接就把它装上
    if os.name == "nt":
        bindir = root6 / "fakebin"
        bindir.mkdir()
        script = root6 / "install.ps1"
        fake_cmd = bindir / "mb-fakecli.cmd"
        script.write_text(
            "$ErrorActionPreference='Stop'\r\n"
            f"Set-Content -LiteralPath '{fake_cmd}' -Value \"@echo off`r`nexit /b 0\" -Encoding ASCII\r\n",
            encoding="utf-8",
        )
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
        entry = {**cli_entry("auto_install", status=""), "entry": {
            "cmd": "mb-fakecli", "external": True,
            "install": {"kind": "ps1", "url": script.as_uri()},
        }}
        store8, _ = make_store(root6, [inline(entry)], tag="e3")
        store8.install("auto_install")
        check("装之前是本机没这个命令", store8.status("auto_install") == "cli_missing", store8.status("auto_install"))
        store8.connect_start("auto_install")
        done = wait_stage(store8, "auto_install", ("ready", "failed", "need_program", "manual"), timeout=90)
        check("连接自己把它装上了", fake_cmd.exists(), str(done)[:300])
        check("装完自己判成已连接", done.get("stage") == "ready", str(done)[:300])
        check("装完状态不再是缺程序", store8.status("auto_install") == "ready", store8.status("auto_install"))

    # 8.4 取消：把登录进程收掉，不留半截
    store9, _ = make_store(root6, [inline(cli_entry("cancel_me", status="", login=LOGIN_URL))], tag="e4")
    store9.connect_start("cancel_me")
    wait_stage(store9, "cancel_me", ("login", "ready"), timeout=6)
    store9.connect_cancel("cancel_me")
    check("取消后不再算连接中", store9.status("cancel_me") in ("installed", "ready"), store9.status("cancel_me"))

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
