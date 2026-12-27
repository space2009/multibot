# -*- coding: utf-8 -*-
"""生产小组自测：装预设、按预设铺成员、拒绝自由搭配、整组删、快照不漂移。

跑法：py -3.12 tests\\test_crews.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.agent_bots import AgentBotStore  # noqa: E402
from core.crews import CrewStore  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _rig(tmp: Path) -> tuple[CrewStore, AgentBotStore]:
    data = tmp / "data"
    bots = AgentBotStore(data / "state" / "bots.json", home_base=data / "home")
    # 清单和包都指到仓库自带的那份，本地就能装（不走网络）
    crews = CrewStore(
        data,
        bots=bots,
        project_root=ROOT,
        catalog_url="http://127.0.0.1:9/never",  # 故意打不通：必须退到本地清单
    )
    return crews, bots


def test_catalog_falls_back_to_local(tmp: Path) -> None:
    crews, _bots = _rig(tmp)
    out = crews.catalog()
    ids = [row["id"] for row in out["crews"]]
    assert "video6" in ids, ids
    row = next(r for r in out["crews"] if r["id"] == "video6")
    assert row["installed"] is False
    # 版本跟着仓库里的清单走，升版不用改测试
    want = json.loads((ROOT / "capabilities" / "crew-catalog.json").read_text(encoding="utf-8"))
    assert row["version"] == want["crews"][0]["version"]
    assert row["flow"][0] == "编导"
    assert out["error"], "远程打不通时应该带一句原因（走本地兜底）"


def test_install_verifies_and_rejects_extra_files(tmp: Path) -> None:
    crews, _bots = _rig(tmp)
    preset = crews.install("video6")
    assert preset["id"] == "video6"
    assert len(preset["slots"]) == 6
    keys = [s["key"] for s in preset["slots"]]
    assert keys == ["director", "voice", "visual", "subtitle", "editor", "qc"]

    # 包里多带一个文件就必须整包拒（预设包不许变成第二套能力商店）
    import zipfile

    from core.crews import _safe_extract

    bad = tmp / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("preset.json", json.dumps({"id": "evil", "slots": []}))
        zf.writestr("run.py", "print(1)")
    try:
        _safe_extract(bad, tmp / "unpack")
    except ValueError as exc:
        assert "只允许一个 preset.json" in str(exc)
    else:
        raise AssertionError("带脚本的预设包应该被拒")


def test_create_makes_all_members_and_rejects_unknown_preset(tmp: Path) -> None:
    crews, bots = _rig(tmp)
    crew = crews.create("video6", "带货组", {"director": {"cliId": "claude"}})
    assert crew["presetId"] == "video6"
    assert len(crew["members"]) == 6
    names = [m["name"] for m in crew["members"]]
    assert "带货组·编导" in names
    assert "带货组·质检" in names

    stored = bots.list()
    # 仓库自带一个默认「助手」，别把它算进组成员
    made = [b for b in stored if b["name"].startswith("带货组·")]
    assert len(made) == 6, [b["name"] for b in stored]
    director = next(b for b in stored if b["name"] == "带货组·编导")
    assert director["cliId"] == "claude"
    # 编导家里要有 CREW.md：send 认 id 不认名字
    home = bots.home_of(director["id"])
    assert home and (home / "CREW.md").is_file()
    text = (home / "CREW.md").read_text(encoding="utf-8")
    assert "带货组·编导" in text and "multibot" not in text.lower().replace("multibot", "multibot")

    # 不存在的预设：直接报错，不许凭空造一个组
    try:
        crews.create("nope", "野组", {})
    except ValueError as exc:
        assert "没有这个预设" in str(exc) or "预设" in str(exc)
    else:
        raise AssertionError("未知预设应该被拒")


def test_duplicate_member_name_blocked(tmp: Path) -> None:
    crews, _bots = _rig(tmp)
    crews.create("video6", "带货组", {})
    try:
        crews.create("video6", "带货组", {})
    except ValueError as exc:
        assert "同名" in str(exc)
    else:
        raise AssertionError("同名小组应该被挡")


def test_remove_whole_crew(tmp: Path) -> None:
    crews, bots = _rig(tmp)
    crew = crews.create("video6", "带货组", {})
    homes = [bots.home_of(m["botId"]) for m in crew["members"]]
    assert all(h and h.is_dir() for h in homes)

    out = crews.remove(crew["id"])
    assert out["removed"] == 6
    # 只该剩仓库自带那个「助手」
    assert [b["name"] for b in bots.list()] == ["助手"], [b["name"] for b in bots.list()]
    assert crews.list() == []
    # 家目录跟着走，别在 home 根下留孤儿
    assert not any(h.exists() for h in homes)
    # 预设保留：还能再建
    assert crews.preset("video6") is not None


def test_drama_preset_installs_with_own_slots(tmp: Path) -> None:
    """漫剧是另一套预设：6 个工位，有「角色」没有「配音」，音轨口径写在质检里。"""
    crews, _bots = _rig(tmp)
    preset = crews.install("drama7")
    assert preset["id"] == "drama7"
    assert [s["key"] for s in preset["slots"]] == [
        "director",
        "casting",
        "visual",
        "subtitle",
        "editor",
        "qc",
    ]
    shorts = [s["short"] for s in preset["slots"]]
    assert "角色" in shorts and "配音" not in shorts, shorts
    slots = {s["key"]: s for s in preset["slots"]}
    # 画面这一棒要外部通道（任一条就绪即可）
    assert "bailian" in slots["visual"]["requiresConnectors"]
    # 音轨口径必须落在质检里：模型自演，不许混源
    assert "音轨混源" in slots["qc"]["task"]
    assert "self_play" in slots["director"]["task"]
    # 剪辑这一棒不许照抄口播组的 -an
    assert "-an" in slots["editor"]["task"]


def test_ensure_preset_gives_slots_for_editor(tmp: Path) -> None:
    """建组弹窗要工位表：清单行只有概览，ensure_preset 得把包里的 slots 拿出来。"""
    crews, _bots = _rig(tmp)
    row = next(r for r in crews.catalog()["crews"] if r["id"] == "video6")
    assert "slots" not in row, "清单行不该带工位细节"
    preset = crews.ensure_preset("video6")
    assert [s["short"] for s in preset["slots"]] == ["编导", "配音", "画面", "字幕", "剪辑", "质检"]
    # 第二次调用走已装的，不重复下载
    assert crews.ensure_preset("video6")["version"] == preset["version"]
    try:
        crews.ensure_preset("nope")
    except ValueError as exc:
        assert "没有这个预设" in str(exc)
    else:
        raise AssertionError("未知预设应该被拒")


def test_snapshot_survives_preset_change(tmp: Path) -> None:
    crews, _bots = _rig(tmp)
    crew = crews.create("video6", "老组", {})
    assert crew["snapshot"]["name"] == "视频生产小组"

    # 假装预设升到 1.1 且改了编导职责
    preset_path = crews.preset_dir("video6") / "preset.json"
    data = json.loads(preset_path.read_text(encoding="utf-8"))
    data["version"] = "1.1.0"
    data["slots"][0]["task"] = "新职责"
    preset_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    old = crews.get(crew["id"])
    want = json.loads((ROOT / "capabilities" / "crew-catalog.json").read_text(encoding="utf-8"))["crews"][0]["version"]
    assert old["presetVersion"] == crew["presetVersion"] == want
    assert "编导" in old["snapshot"]["slots"][0]["short"]
    assert old["snapshot"]["slots"][0]["task"].startswith("你是视频生产小组的编导")


def test_create_grants_slot_caps(tmp: Path) -> None:
    """建组顺手把每棒本职能力装上：装在能力商店，链接只开到这只 Bot。"""

    class FakeCaps:
        def __init__(self) -> None:
            self.have: set[str] = set()
            self.installs: list[str] = []
            self.grants: list[tuple[str, str]] = []

        def manifest(self, cid: str):
            return {"id": cid} if cid in self.have else None

        def install(self, cid: str):
            self.installs.append(cid)
            self.have.add(cid)
            return {"ok": True, "id": cid}

        def set_bot_cap(self, bot_id: str, cid: str, *, enabled: bool = True):
            self.grants.append((bot_id, cid))
            return {"ok": True, "id": cid, "enabled": enabled}

    data = tmp / "data"
    bots = AgentBotStore(data / "state" / "bots.json", home_base=data / "home")
    caps = FakeCaps()
    crews = CrewStore(data, bots=bots, caps=caps, project_root=ROOT, catalog_url="http://127.0.0.1:9/never")
    crew = crews.create("video6", "带能力组", {})
    members = {m["key"]: m for m in crew["members"]}

    # 预设里声明的能力全装上了，且只开给对应那两只 Bot
    assert caps.installs == ["voiceclone", "framekit"], caps.installs
    granted = dict((cid, bid) for bid, cid in caps.grants)
    assert granted["voiceclone"] == members["voice"]["botId"]
    assert granted["framekit"] == members["editor"]["botId"]
    assert len(caps.grants) == 2, "其它工位不该被塞能力"
    assert members["voice"]["caps"] == ["voiceclone"]
    assert members["editor"]["caps"] == ["framekit"]
    assert members["director"]["caps"] == []
    assert all(not m["missingCaps"] for m in members.values())

    # 装失败不当建组失败：缺件如实记进 missingCaps
    class BrokenCaps(FakeCaps):
        def set_bot_cap(self, bot_id: str, cid: str, *, enabled: bool = True):
            raise RuntimeError("网络不通")

    crews2 = CrewStore(
        data / "second", bots=bots, caps=BrokenCaps(), project_root=ROOT, catalog_url="http://127.0.0.1:9/never"
    )
    crew2 = crews2.create("video6", "缺件组", {})
    assert len(crew2["members"]) == 6, "能力装不上也要把组建出来"
    bad = {m["key"]: m["missingCaps"] for m in crew2["members"] if m["missingCaps"]}
    assert set(bad) == {"voice", "editor"}, bad
    assert "网络不通" in bad["voice"][0]


def test_missing_connector_warns_but_never_blocks(tmp: Path) -> None:
    """画面这一棒要外部通道：缺了只提醒、不拦建组；接上之后提醒自动消失。"""

    class FakeConn:
        def __init__(self, ready: set[str]) -> None:
            self.ready = ready

        def status(self, cid: str) -> str:
            return "ready" if cid in self.ready else "not_installed"

    data = tmp / "data"
    bots = AgentBotStore(data / "state" / "bots.json", home_base=data / "home")
    # 一个都没有：组照样建出来，只是带上 warnings
    crews = CrewStore(
        data, bots=bots, connectors=FakeConn(set()), project_root=ROOT, catalog_url="http://127.0.0.1:9/never"
    )
    crew = crews.create("video6", "空手组", {})
    assert len(crew["members"]) == 6, "缺通道不许拦建组"
    visual = next(m for m in crew["members"] if m["key"] == "visual")
    assert visual["requiresConnectors"] == ["jimeng", "ark", "bailian"]
    assert visual["missingConnectors"] == ["jimeng", "ark", "bailian"]
    assert len(crew["warnings"]) == 1 and "画面" in crew["warnings"][0], crew["warnings"]
    assert set(crew["missingConnectors"]) == {"visual"}, crew["missingConnectors"]

    # 编导的 CREW.md 里必须写明缺什么、怎么补
    director = crew["members"][0]
    text = (bots.home_of(director["botId"]) / "CREW.md").read_text(encoding="utf-8")
    assert "缺通道" in text and "能力商店" in text, text

    # 事后接上一条：再读就该清空（状态是现问的，不是建组时的快照）
    crews.connectors.ready = {"ark"}
    again = crews.get(crew["id"])
    visual = next(m for m in again["members"] if m["key"] == "visual")
    assert visual["missingConnectors"] == [], visual["missingConnectors"]
    assert again["warnings"] == [], again["warnings"]

    # 有通道的组从一开始就不该提醒
    crews2 = CrewStore(
        data / "second", bots=bots, connectors=FakeConn({"jimeng"}), project_root=ROOT,
        catalog_url="http://127.0.0.1:9/never",
    )
    crew2 = crews2.create("video6", "有通道组", {})
    assert crew2["warnings"] == [], crew2["warnings"]


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            try:
                fn(tmp)
                print(f"ok   {fn.__name__}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {fn.__name__}: {exc}")
                import traceback

                traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} 通过")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
