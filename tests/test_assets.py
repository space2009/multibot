# -*- coding: utf-8 -*-
"""资产索引自测：收、去重、标签、溯源、表现、审片、扫目录。

跑法：py -3.12 tests\\test_assets.py
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.assets import AssetsStore  # noqa: E402


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mb-assets-"))
    store = AssetsStore(tmp)

    media = tmp / "media"
    media.mkdir()
    a = media / "clip.mp4"
    a.write_bytes(b"\x00\x01fake-video" * 100)
    b = media / "note.txt"
    b.write_text("口播稿第一版", encoding="utf-8")

    # 1. 收一条视频
    row = store.ingest(path=str(a), origin={"crew": "video6", "run": "r1", "slot": "sh01"},
                       cost=0.5, tags=[["卖点", "控油"], ["场景", "厨房"]])
    assert row["kind"] == "video", row["kind"]
    assert row["status"] == "draft"
    assert row["existed"] is False
    assert len(row["tags"]) == 2, row["tags"]
    assert row["fp"], "指纹必须有"
    print("1 收素材 OK", row["id"])

    # 2. 同一个文件再收一次：合并，不新增
    again = store.ingest(path=str(a))
    assert again["existed"] is True and again["id"] == row["id"]
    assert store.count() == 1, store.count()
    print("2 去重 OK")

    # 3. 文件不存在必须报错，不能假成功
    try:
        store.ingest(path=str(media / "nope.mp4"))
        raise AssertionError("不存在文件竟然收进来了")
    except FileNotFoundError:
        print("3 缺文件报错 OK")

    # 4. 标签增删 + 检索
    store.add_tag(row["id"], "人设", "宝妈")
    hit = store.list(tag="宝妈")
    assert hit["total"] == 1, hit
    store.del_tag(row["id"], "人设", "宝妈")
    assert store.list(tag="宝妈")["total"] == 0
    assert store.list(q="clip.mp4")["total"] == 1
    assert store.list(kind="video")["total"] == 1
    assert store.list(kind="text")["total"] == 0
    print("4 标签与检索 OK")

    # 5. 溯源：镜头 → 素材
    store.link(row["id"], "shot_sh01", "is_shot_of")
    links = store.links(row["id"])
    assert len(links["rows"]) == 1 and links["rows"][0]["rel"] == "is_shot_of"
    print("5 溯源 OK")

    # 6. 表现回填
    store.metric(row["id"], "2026-12-01", spend=120.5, clicks=320, conv=12, gmv=980)
    store.metric(row["id"], "2026-12-01", spend=130.0, clicks=330, conv=13, gmv=1020)
    ms = store.metrics(row["id"])["rows"]
    assert len(ms) == 1 and ms[0]["spend"] == 130.0 and ms[0]["gmv"] == 1020
    print("6 表现回填 OK（同日覆盖）")

    # 7. 审片：通过后 asset.status 跟着变
    store.review(row["id"], "rejected", by="me", note="第3秒字幕错", tcode=3.0)
    assert store.get(row["id"])["status"] == "rejected"
    store.review(row["id"], "approved", by="me")
    assert store.get(row["id"])["status"] == "approved"
    assert len(store.reviews(row["id"])["rows"]) == 2
    print("7 审片 OK")

    # 8. 扫目录：新增 1（txt），跳过 1（mp4 已收）
    stats = store.scan(str(media))
    assert stats["added"] == 1 and stats["skipped"] == 1, stats
    assert store.count() == 2, store.count()
    print("8 扫目录 OK", stats)

    # 9. 统计
    st = store.stats()
    assert st["total"] == 2 and st["by_kind"]["video"] == 1
    print("9 统计 OK", st["by_kind"], st["by_status"])

    # 10. 口播稿全文可搜（text 字段）
    store.ingest(path=str(b), text="宝妈口播：这个不粘锅真的不粘，三十秒讲完")
    assert store.list(q="不粘锅")["total"] == 1, store.list(q="不粘锅")
    assert store.list(q="宝妈口播")["total"] == 1
    print("10 口播稿检索 OK")

    # 11. 真视频：ffprobe 读参数 + ffmpeg 抽封面（没有就跳过，不假装成功）
    import shutil
    import subprocess
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        real = media / "real.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
             "-i", "testsrc=duration=1:size=320x240:rate=10", "-pix_fmt", "yuv420p", str(real)],
            check=True, capture_output=True,
        )
        v = store.ingest(path=str(real), thumb=True)
        assert v["kind"] == "video"
        assert v["width"] == 320 and v["height"] == 240, (v["width"], v["height"])
        assert 0.5 < (v["duration"] or 0) < 1.5, v["duration"]
        assert v["thumb"] and Path(v["thumb"]).is_file(), v["thumb"]
        print("11 ffprobe + 封面 OK", v["duration"], v["width"], "x", v["height"])
    else:
        print("11 跳过（本机没有 ffmpeg）")

    # 12. 标签词表
    vocab = store.tag_vocab()
    assert "卖点" in vocab and "控油" in vocab["卖点"], vocab
    print("12 标签词表 OK", vocab)

    # 13. 产品维度：能入库、能筛、能改；已有产品不被后来的采集覆盖
    store.patch(row["id"], product_id="p_demo_0001")
    assert store.get(row["id"])["product_id"] == "p_demo_0001"
    assert store.list(product_id="p_demo_0001")["total"] == 1
    assert store.list(product_id="p_demo_9999")["total"] == 0
    again2 = store.ingest(path=str(a), product_id="p_demo_9999")
    assert again2["product_id"] == "p_demo_0001", again2
    print("13 产品维度 OK")

    # 14. 老库补列：没有 product_id 列的库启动后自动补上，旧数据不丢
    old = Path(tempfile.mkdtemp(prefix="mb-assets-old-"))
    (old / "assets").mkdir(parents=True)
    con = sqlite3.connect(str(old / "assets" / "assets.db"))
    con.execute("create table asset (id text primary key, tenant_id text, kind text, path text,"
                " bytes integer, status text, cost real, created text, updated text, meta text)")
    con.execute("insert into asset values ('a_old', 'local', 'video', '/tmp/x.mp4', 1,"
                " 'draft', 0, 'now', 'now', null)")
    con.commit()
    con.close()
    old_store = AssetsStore(old, legacy_db=old / "assets" / "assets.db")
    old_store.patch("a_old", product_id="p_demo_0001")
    assert old_store.get("a_old")["product_id"] == "p_demo_0001"
    assert old_store.count() == 1
    print("14 老库补列 OK")

    # 15. 品牌与产品号：号由后端发，同名不重复发号
    br = store.create_brand("瑜然美")
    assert br["brand_id"] == "b01", br
    assert store.create_brand("瑜然美")["existed"] is True
    p1 = store.create_product(brand="瑜然美", name="氨甲环酸美白淡斑霜", category="面霜")
    assert p1["product_id"] == "b01-P0001", p1
    p1b = store.create_product(brand="b01", name="氨甲环酸美白淡斑霜")
    assert p1b["existed"] is True and p1b["product_id"] == "b01-P0001", p1b
    p2 = store.create_product(brand="b01", name="烟酰胺精华")
    assert p2["product_id"] == "b01-P0002", p2
    print("15 品牌/产品号 OK", br, p1["product_id"], p2["product_id"])

    # 16. 归户认名字、认得「品牌-产品名」，落库统一存号
    assert store.resolve_product("氨甲环酸美白淡斑霜") == "b01-P0001"
    assert store.resolve_product("瑜然美-氨甲环酸美白淡斑霜") == "b01-P0001"
    assert store.resolve_product("b01-P0002") == "b01-P0002"
    assert store.resolve_product("没建过的旧值") == "没建过的旧值"
    by_name = store.ingest(path=str(b), product_id="烟酰胺精华")
    assert by_name["product_id"] == "b01-P0002", by_name
    print("16 产品名归户 OK", by_name["product_id"])

    # 17. rehome：早期手工写的旧值（现在也认不出来的那种）整体换到正式产品号上
    store.patch(row["id"], product_id="手工旧号-面霜A")
    moved = store.rehome_product("手工旧号-面霜A", "b01-P0001")
    assert moved["moved"] == 1 and moved["to"] == "b01-P0001", moved
    assert store.get(row["id"])["product_id"] == "b01-P0001"
    prods = store.products()["rows"]
    ids = {r["product_id"]: r for r in prods}
    assert ids["b01-P0001"]["count"] == 1 and ids["b01-P0001"]["registered"], ids["b01-P0001"]
    assert ids["b01-P0001"]["brand_name"] == "瑜然美", ids["b01-P0001"]
    assert all(r["registered"] for r in prods), "换完之后不该再有未建号的旧值"
    brands = store.brands()["rows"]
    assert brands[0]["brand_id"] == "b01" and len(brands[0]["products"]) == 2, brands
    print("17 rehome + 品牌视图 OK", moved, [p["product_id"] for p in brands[0]["products"]])

    # 18. 库树：骨架一次建全，品牌/产品目录跟着建出来，树读磁盘、小文件认得账本
    for rel in ("产品资产", "形象资产/达人", "形象资产/数字人", "形象资产/漫剧角色",
                "知识库/口播稿", "知识库/直播话术", "知识库/剧本库",
                "知识库/公司规程/员工手册", "知识库/公司规程/岗位SOP", "成片"):
        assert (tmp / rel).is_dir(), rel
    assert (tmp / "_sys" / "assets.db").is_file()
    pdir = tmp / "产品资产" / "瑜然美" / "氨甲环酸美白淡斑霜"
    for rel in ("说明书", "包装静态图/外包装", "包装静态图/内包装", "动作参考/开盒",
                "动作参考/开盖", "动作参考/开盒出料", "辅助参考/文字层平面图", "辅助参考/大小参照图", "卖点"):
        assert (pdir / rel).is_dir(), rel
    top = store.tree("")
    top_names = [d["name"] for d in top["dirs"] if d["name"] != "media"]
    assert top_names == ["产品资产", "形象资产", "知识库", "成片"], top_names
    assert all(d["name"] != "_sys" for d in top["dirs"]), "账本目录不进树"
    lv2 = store.tree("产品资产")
    assert [d["name"] for d in lv2["dirs"]] == ["瑜然美"], lv2["dirs"]
    lv3 = store.tree("产品资产/瑜然美")
    assert [d["name"] for d in lv3["dirs"]] == ["氨甲环酸美白淡斑霜", "烟酰胺精华"], lv3["dirs"]
    copy = pdir / "包装静态图" / "外包装" / "外包装.png"
    copy.write_bytes(b"\x89PNG-fake" * 20)
    store.ingest(path=str(copy), kind="image", product_id="b01-P0001")
    leaf = store.tree("产品资产/瑜然美/氨甲环酸美白淡斑霜/包装静态图/外包装")
    assert leaf["files"] and leaf["files"][0]["in_db"] and leaf["files"][0]["id"], leaf["files"]
    assert store.tree("产品资产/瑜然美/氨甲环酸美白淡斑霜/包装静态图/外包装")["rel"].startswith("产品资产/")
    print("18 库树 OK", [d["name"] for d in top["dirs"]], leaf["files"][0]["name"])

    # 19. 文件躺在产品卡目录里，入库不问产品也认得出是谁的；in_dir 递归列名
    other = pdir / "卖点" / "成分.png"
    other.write_bytes(b"\x89PNG-sellpoint" * 20)
    got = store.ingest(path=str(other), kind="image")
    assert got["product_id"] == "b01-P0001", got
    inside = store.in_dir("产品资产/瑜然美/氨甲环酸美白淡斑霜", recursive=True)
    assert inside["total"] >= 2, inside["total"]
    assert all(r.get("name") for r in inside["rows"]), inside["rows"]
    assert any(r["rel"].endswith("卖点/成分.png") for r in inside["rows"]), inside["rows"]
    print("19 目录自动归户 OK", got["product_id"], inside["total"], "条")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
