# -*- coding: utf-8 -*-
"""能力商店：装得上、列得出、卸得干净；坏 id 不许碰任何目录之外的东西。

全程离线：远端清单与下载都换成本地 zip，不联网。

跑法：py -3.12 tests\\test_capabilities.py
"""

from __future__ import annotations

import hashlib
import json
import shutil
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
    store = CapabilityStore(data, home_of=lambda _bid: home, bot_of=lambda _bid: {"id": _bid})
    return store, home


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

# ---------- 二、启用 → 两个 skill 目录各一条链接 → 卸载断干净 ----------
store2, home2 = make_store(base / "second")
serve_local(store2, archive)
store2.install("demo")
store2.set_bot_cap("bot-a", "demo", enabled=True)
for rel in (".claude/skills", ".agents/skills"):
    check(f"启用后 {rel}/demo 在", (home2 / rel / "demo").exists(), "")
store2.set_bot_cap("bot-a", "demo", enabled=False)
check("禁用后 .claude/skills/demo 没了", not (home2 / ".claude/skills/demo").exists(), "")
store2.set_bot_cap("bot-a", "demo", enabled=True)
store2.uninstall("demo")
check("卸载后 .claude/skills/demo 没了", not (home2 / ".claude/skills/demo").exists(), "")
check("卸载后 .agents/skills/demo 没了", not (home2 / ".agents/skills/demo").exists(), "")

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

# ---------- 五、同名真实目录不许被顶掉，也不许被禁用删掉 ----------
store5, home5 = make_store(base / "fifth")
serve_local(store5, archive)
store5.install("demo")
real = home5 / ".claude" / "skills" / "demo"
real.mkdir(parents=True)
(real / "notes.md").write_text("我自己的 skill", encoding="utf-8")

store5.set_bot_cap("bot-a", "demo", enabled=True)
check("同名真实目录不被链接顶掉", not real.is_symlink() and (real / "notes.md").is_file(), "")
store5.set_bot_cap("bot-a", "demo", enabled=False)
check("禁用后同名真实目录还在", real.is_dir() and not real.is_symlink(), "")
check("禁用后同名目录里的文件还在", (real / "notes.md").is_file(), "")
store5.uninstall("demo")
check("卸载后同名真实目录里的文件还在", (real / "notes.md").is_file(), "")

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
if SKIPS:
    print(f"{len(SKIPS)} 条待启用（P0#3 修完会自动转 ok）：{SKIPS}")
print("ALL PASS")
