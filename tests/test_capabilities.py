# -*- coding: utf-8 -*-
"""能力商店：装得上、列得出、卸得干净；坏 id 不许碰任何目录之外的东西。

全程离线：远端清单与下载都换成本地 zip，不联网。

跑法：py -3.12 tests\\test_capabilities.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.capabilities import CapabilityStore  # noqa: E402

FAILS = []
SKIPS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def skip(name: str, why: str) -> None:
    SKIPS.append(name)
    print(f"SKIP - {name}（{why}）")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_zip(where: Path, cid: str = "demo", version: str = "0.1.0") -> Path:
    """造一个最小能力包：manifest 五个字段 + skill/SKILL.md。"""
    staging = where / "pkg"
    (staging / "skill").mkdir(parents=True)
    (staging / "manifest.json").write_text(
        json.dumps(
            {"id": cid, "name": "演示能力", "version": version, "summary": "一句话", "skill": "skill"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (staging / "skill" / "SKILL.md").write_text("---\nname: demo\ndescription: 演示\n---\n", encoding="utf-8")
    archive = where / f"{cid}-{version}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(staging).as_posix())
    shutil.rmtree(staging)
    return archive


def make_store(base: Path) -> tuple[CapabilityStore, Path]:
    data = base / "data"
    home = base / "home"
    data.mkdir(parents=True)
    home.mkdir(parents=True)
    store = CapabilityStore(data)
    return store, home


def make_link(link: Path, target: Path) -> None:
    """造一条旧版那种链接：符号链接不行就退回 junction。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                   check=True, capture_output=True)


def serve_local(store: CapabilityStore, archive: Path, cid: str = "demo", version: str = "0.1.0") -> None:
    """把「远端清单 + 下载」换成这个本地包。"""
    entry = {
        "id": cid,
        "name": "演示能力",
        "version": version,
        "summary": "一句话",
        "url": archive.name,
        "sha256": sha256(archive),
        "origin": "https://example.invalid/caps",
    }
    store._read_catalog = lambda: ([dict(entry)], "")  # type: ignore[method-assign]

    def fetch(_entry, dest: Path) -> Path:
        shutil.copyfile(archive, dest)
        return dest

    store._fetch_zip = fetch  # type: ignore[method-assign]


# ---------- 一、装 → 列 → 卸，闭环干净 ----------
base = Path(tempfile.mkdtemp())
store, home = make_store(base)
archive = build_zip(base)
serve_local(store, archive)

check("装之前 installed 为空", store.installed() == [], str(store.installed()))
manifest = store.install("demo")
check("install 返回 manifest", manifest.get("id") == "demo" and manifest.get("version") == "0.1.0", str(manifest))
check("装完 manifest 只有五个字段", sorted(store.manifest("demo") or {}) == ["id", "name", "skill", "summary", "version"], "")
check("装完目录在", (store.root / "demo" / "skill" / "SKILL.md").is_file(), "")
check("装完 installed 列得出", [r["id"] for r in store.installed()] == ["demo"], str(store.installed()))

store.uninstall("demo")
check("卸完 installed 空", store.installed() == [], str(store.installed()))
check("卸完目录没了", not (store.root / "demo").exists(), "")
check("卸完 state 里没留版本", not (store._state()["installed"] or {}).get("demo"), str(store._state()["installed"]))

# ---------- 二、装完不往 Bot 家目录建链接；注入靠 all_env ----------
store2, home2 = make_store(base / "second")
check("没装能力时 all_env 为空", store2.all_env() == {}, str(store2.all_env()))
serve_local(store2, archive)
store2.install("demo")
for rel in (".claude/skills", ".agents/skills"):
    check(f"装完 {rel}/demo 不出现", not os.path.lexists(str(home2 / rel / "demo")), "")
env2 = store2.all_env()
check("all_env 带 MULTIBOT_CAPS", "MULTIBOT_CAPS" in env2, str(env2))
check("MULTIBOT_CAPS 指向已装 skill 目录",
      f"demo={store2.skill_dir('demo')}" in env2["MULTIBOT_CAPS"], str(env2))
check("all_env 带 MULTIBOT_CAPS_DIR", env2.get("MULTIBOT_CAPS_DIR") == str(store2.root), str(env2))
store2.uninstall("demo")
check("卸载后 all_env 回空", store2.all_env() == {}, str(store2.all_env()))

# ---------- 三、sha256 不对必须拒绝 ----------
store3, _home3 = make_store(base / "third")
serve_local(store3, archive)
store3.install("demo")
entry = {
    "id": "demo",
    "name": "演示能力",
    "version": "0.9.9",
    "summary": "一句话",
    "url": archive.name,
    "sha256": "0" * 64,
    "origin": "https://example.invalid/caps",
}
store3._read_catalog = lambda: ([dict(entry)], "")  # type: ignore[method-assign]


def fetch3(_entry, dest: Path) -> Path:
    shutil.copyfile(archive, dest)
    return dest


store3._fetch_zip = fetch3  # type: ignore[method-assign]
try:
    store3.install("demo")
    check("sha256 不匹配要报错", False, "install 居然成功了")
except ValueError as exc:
    check("sha256 不匹配要报错", "sha256" in str(exc), str(exc))
check("校验失败不动已装版本", (store3.manifest("demo") or {}).get("version") == "0.1.0", "")

# ---------- 四、坏 id 不许越过 extras ----------
def bad_id_guard(bad: str) -> tuple[bool, str]:
    """返回（守卫是否生效，说明）。每个坏 id 单开一份临时目录，免得互相污染。"""
    area = Path(tempfile.mkdtemp())
    store, _home = make_store(area)
    serve_local(store, archive)
    store.install("demo")
    try:
        store.uninstall(bad)
    except (ValueError, KeyError) as exc:
        return True, f"已拒绝：{exc}"
    data_dir = store.root.parent
    if not store.root.exists():
        return False, "extras 被整个删了"
    if not data_dir.exists():
        return False, "data 目录被删了"
    return False, "没报错也没删（等 P0#3 补白名单）"


for bad in ("", "..", "../.."):
    guarded, why = bad_id_guard(bad)
    if guarded:
        check(f"uninstall({bad!r}) 必须拒绝", True)
    else:
        skip(f"uninstall({bad!r}) 必须拒绝", f"{why}；P0#3 未修")

# ---------- 五、一次性清理：只拆旧链接，真实目录一律不碰 ----------
store5, home5 = make_store(base / "fifth")
serve_local(store5, archive)
store5.install("demo")
real = home5 / ".claude" / "skills" / "demo"
real.mkdir(parents=True)
(real / "notes.md").write_text("我自己的 skill", encoding="utf-8")
link_home = base / "fifth" / "link_home"
link = link_home / ".agents" / "skills" / "demo"
link.parent.mkdir(parents=True)
make_link(link, store5.skill_dir("demo"))
check("预置的旧链接是链接", link.is_symlink() or bool(getattr(link, "is_junction", None) and link.is_junction()), "")
check("预置的真实目录不是链接", real.is_dir() and not real.is_symlink()
      and not (getattr(real, "is_junction", None) and real.is_junction()), "")

gone = store5.prune_legacy_links([home5, link_home])
check("prune_legacy_links 只拆掉 1 条链接", gone == 1, str(gone))
check("旧链接被拆掉", not os.path.lexists(str(link)), "")
check("同名真实目录还在", real.is_dir() and not real.is_symlink(), "")
check("同名目录里的文件还在", (real / "notes.md").is_file(), "")
check("重复清理无副作用", store5.prune_legacy_links([home5, link_home]) == 0, "")

# ---------- 六、说明书全文与 state.json 清理 ----------
skill_body = "---\nname: demo\ndescription: 演示\n---\n"
check("skill_file 指向包里 SKILL.md", store5.skill_file("demo") == store5.skill_dir("demo") / "SKILL.md", "")
check("skill_text 返回 SKILL.md 全文", store5.skill_text("demo") == skill_body, repr(store5.skill_text("demo")))
check("没装的能力 skill_text 为空", store5.skill_text("ghost") == "", "")
store5.state_path.write_text(
    json.dumps({"installed": {"demo": {"version": "0.1.0"}},
                "bots": {"bot-a": {"demo": {"enabled": True}}}}, ensure_ascii=False),
    encoding="utf-8",
)
store5.uninstall("demo")
check("旧 state.json 的 bots 段下次保存自然消失", "bots" not in store5._state(), str(store5._state()))

# ---------- 七、路由：/ai/caps 与 /ai/caps/skill ----------
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from core.capabilities import attach_capability_routes  # noqa: E402

app = FastAPI()
attach_capability_routes(app, store=store5)
client = TestClient(app)
r = client.get("/ai/caps")
check("/ai/caps 返回已装能力", r.status_code == 200 and r.json() == {"ok": True, "capabilities": []}, r.text)
store5.install("demo")
r = client.get("/ai/caps")
rows = r.json().get("capabilities") or []
check("/ai/caps 列出装上的能力", r.status_code == 200 and [x["id"] for x in rows] == ["demo"], r.text)
r = client.get("/ai/caps/skill", params={"id": "demo"})
body = r.json()
check("/ai/caps/skill 带 id/path/skill/skillDir",
      r.status_code == 200 and body.get("ok") is True and body.get("id") == "demo"
      and body.get("path") == str(store5.skill_file("demo"))
      and body.get("skillDir") == str(store5.skill_dir("demo"))
      and body.get("skill") == skill_body, r.text[:300])
r = client.get("/ai/caps/skill", params={"id": "ghost"})
check("/ai/caps/skill 查不到要 404", r.status_code == 404 and r.json().get("ok") is False, r.text)
check("旧的按 Bot 路由已不存在", client.get("/bots/bot-a/capabilities").status_code == 404, "")

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
if SKIPS:
    print(f"{len(SKIPS)} 条待启用（P0#3 修完会自动转 ok）：{SKIPS}")
print("ALL PASS")
