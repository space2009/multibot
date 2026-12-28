# -*- coding: utf-8 -*-
"""资产索引：把散在磁盘上的素材收成一张可检索、可归因的表。

**这是底座，不是插件。** 理由只有一条：连插件都要用它。生产组要引用素材、
审片要改状态、归因要回填表现、配方库要按表现排序——一旦把索引做成插件，
每个插件都得自己实现一遍，最后互不相认。所以它必须唯一、内建、谁都能查。

三条硬规则：

1. **不搬文件**：只记路径与指纹，文件留在原来的磁盘。搬文件是这类系统第一批死掉的原因。
2. **同指纹即同一条**：重复生成/重复拷贝的同一素材合并成一条，不重复占位。
3. **tenant_id 一律带**：现在恒为 ``local``，将来多租户不用改表。

**元数据从哪来**（这是资产管理的成败处，不在检索算法上）：

    ① 生产链路自带 origin  —— 最准、零成本：谁生成的、哪个组、第几镜、花了多少钱
    ② ffprobe              —— 时长 / 宽高 / 编码，机械可取
    ③ 目录结构与文件名      —— 业务标签的粗线索（产品名/主播名/日期）
    ④ 人工确认与纠正        —— 只做补充，不做录入
    ⑤ AI 视觉打标           —— 最后才考虑，成本最高、误差最大

前四层拿得到的信息已经够"搜得到"。第五层等前三层真的不够用再上。

表只有五张，各管一件事：

    asset    一条素材（路径、指纹、技术参数、来源、成本、状态、描述/口播稿）
    tag      多维标签（卖点/场景/人设/结构 这些组名 + 值）
    link     溯源关系（镜头→素材→成片→投放，rel 自己定）
    metric   表现（按天记消耗/点击/转化/GMV）
    review   审片（状态流转 + 时间码批注 + 失败原因）
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

# 本文件开了 ``from __future__ import annotations``，注解在模块全局里求值。
# FastAPI 认 ``Request`` 靠的就是这个名字在全局可见 —— 只在函数里 import 会被当成
# 一个必填的 query 参数，所以这一条必须放在模块层。
from fastapi import Request  # noqa: E402

# 扫目录时默认认的扩展名。想认新的就往这里加，或在调用时传 kinds。
DEFAULT_KINDS: dict[str, str] = {
    ".mp4": "video", ".mov": "video", ".mkv": "video", ".webm": "video",
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".webp": "image",
    ".mp3": "audio", ".wav": "audio", ".m4a": "audio",
    # 编导稿与字幕也是资产：按规范落在 job 目录里的 script.json / sub/*.srt
    # 要能被"整套收"进来，否则扫一遍会正好漏掉最该沉淀的那两份文本。
    ".txt": "text", ".md": "text", ".srt": "text", ".vtt": "text", ".json": "text",
}

VIDEO_KINDS = {"video"}
AUDIO_KINDS = {"audio"}

# 直出原文件时认的类型。宁可按纯文本给（浏览器就地显示中文），也别给
# application/octet-stream —— 那会变成"下载"而不是"打开"。
MEDIA_TYPES: dict[str, str] = {
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".m4v": "video/mp4",
    ".mkv": "video/x-matroska", ".webm": "video/webm",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".aac": "audio/aac", ".flac": "audio/flac",
    ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
    ".srt": "text/plain; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".csv": "text/plain; charset=utf-8",
}


def media_type_of(path: str | Path) -> str:
    return MEDIA_TYPES.get(Path(str(path)).suffix.lower(), "application/octet-stream")


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """``bytes=a-b`` → (a, b)。给不了就不管，整段发。

    只支持单段：播放器要拖进度条时发的就是单段，多段 ranges 极少见，
    真遇到按整段回也不会坏。
    """
    text = (header or "").strip().lower()
    if not text.startswith("bytes=") or size <= 0:
        return None
    spec = text[6:].split(",")[0].strip()
    if "-" not in spec:
        return None
    first, last = spec.split("-", 1)
    try:
        if not first:
            n = int(last)
            if n <= 0:
                return None
            return max(0, size - n), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size:
        return None
    return start, min(end, size - 1)


def reveal_in_folder(path: str | Path) -> tuple[bool, str]:
    """在系统文件管理器里定位这个文件。只在"后端和用户在同一个桌面"时成立。"""
    p = Path(str(path))
    if not p.exists():
        return False, "文件不在了"
    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer", f"/select,{p}"], close_fds=True)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p if p.is_dir() else p.parent)])
    except OSError as exc:
        return False, f"打不开文件管理器：{exc}"
    return True, ""

SCHEMA = """
create table if not exists asset (
    id         text primary key,
    tenant_id  text not null default 'local',
    kind       text not null,
    product_id text,
    path       text not null,
    fp         text,
    hash       text,
    bytes      integer,
    duration   real,
    width      integer,
    height     integer,
    codec      text,
    thumb      text,
    text       text,
    origin     text,
    status     text default 'draft',
    cost       real default 0,
    created    text,
    updated    text,
    meta       text
);
create index if not exists ix_asset_kind on asset(kind);
create index if not exists ix_asset_status on asset(status);
create index if not exists ix_asset_created on asset(created);

create table if not exists tag (
    asset_id   text not null,
    group_name text not null,
    name       text not null,
    primary key (asset_id, group_name, name)
);
create index if not exists ix_tag_name on tag(group_name, name);

create table if not exists link (
    src text not null,
    dst text not null,
    rel text not null,
    primary key (src, dst, rel)
);

create table if not exists metric (
    asset_id text not null,
    day      text not null,
    spend    real default 0,
    clicks   integer default 0,
    conv     integer default 0,
    gmv      real default 0,
    primary key (asset_id, day)
);

create table if not exists review (
    id       integer primary key autoincrement,
    asset_id text not null,
    state    text not null,
    at       text not null,
    by       text,
    note     text,
    tcode    real
);
"""

# 老库补列：只加列，不动数据。新库建完就有这些列，这里是幂等的。
_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("fp", "alter table asset add column fp text"),
    ("codec", "alter table asset add column codec text"),
    ("thumb", "alter table asset add column thumb text"),
    ("text", "alter table asset add column text"),
    # 产品维度：产品维度是资产的第一个筛选轴（形象/知识域可为空），
    # 值由调用方给（product_id 由后端生成，不在代码里拼品牌名）
    ("product_id", "alter table asset add column product_id text"),
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _exe(name: str) -> str | None:
    return shutil.which(name)


def _fingerprint(path: Path, *, sample: int = 262144) -> str:
    """快速指纹：文件大小 + 头 256KB + 尾 256KB 的 sha256。

    为什么不直接全量哈希：一个 2GB 的成片全量读一遍要几十秒，扫一万条素材就是
    一整天。头尾各取 256KB 足够区分——视频只要剪过一刀、换过音轨，头或尾必变。
    真需要全量校验时显式传 ``full=True``，结果存进 hash 列。
    """
    st = path.stat()
    h = hashlib.sha256()
    h.update(str(st.st_size).encode("ascii"))
    with path.open("rb") as fh:
        h.update(fh.read(sample))
        if st.st_size > sample * 2:
            fh.seek(-sample, 2)
            h.update(fh.read(sample))
    return h.hexdigest()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _probe(path: Path) -> dict[str, Any]:
    """读时长 / 宽高 / 编码。没有 ffprobe 就返回空，不报错、不拦入库。"""
    exe = _exe("ffprobe")
    if not exe:
        return {}
    try:
        out = subprocess.run(
            [exe, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, timeout=30,
        )
        if out.returncode != 0:
            return {}
        data = json.loads(out.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    info: dict[str, Any] = {}
    fmt = data.get("format") or {}
    try:
        if fmt.get("duration"):
            info["duration"] = round(float(fmt["duration"]), 3)
    except (TypeError, ValueError):
        pass
    for st in data.get("streams") or []:
        if st.get("codec_type") == "video":
            info["width"] = st.get("width")
            info["height"] = st.get("height")
            info["codec"] = st.get("codec_name")
            break
    else:
        for st in data.get("streams") or []:
            if st.get("codec_type") == "audio":
                info["codec"] = st.get("codec_name")
                break
    return {k: v for k, v in info.items() if v not in (None, "")}


def _thumb(path: Path, out: Path) -> bool:
    """抽一张封面帧。用 thumbnail 滤镜挑代表帧，不是第 0 帧（那常常是黑场）。"""
    exe = _exe("ffmpeg")
    if not exe:
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            [exe, "-v", "error", "-y", "-i", str(path),
             "-vf", "thumbnail,scale=480:-2", "-frames:v", "1", str(out)],
            capture_output=True, timeout=60,
        )
        return res.returncode == 0 and out.is_file()
    except (OSError, subprocess.SubprocessError):
        return False


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _unjson(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class AssetsStore:
    """素材索引。一个 sqlite 文件，谁都能查，谁都不独占。"""

    def __init__(self, data_dir: str | Path) -> None:
        base = Path(data_dir) / "assets"
        base.mkdir(parents=True, exist_ok=True)
        self.base = base
        self.db = base / "assets.db"
        self.thumb_dir = base / "thumbs"
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {r[1] for r in conn.execute("pragma table_info(asset)").fetchall()}
        for col, sql in _MIGRATIONS:
            if col not in cols:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError:
                    pass
        # 去重键从 hash 换成 fp（老库可能还挂着 hash 的唯一索引）
        conn.execute("drop index if exists ux_asset_hash")
        try:
            conn.execute("create unique index if not exists ux_asset_fp on asset(fp) where fp is not null")
        except sqlite3.OperationalError:
            # 老库里已有重复 fp 时建不起来：不挡启动，扫的时候会自然合并
            pass
        # 产品维度的索引等列补齐之后再建：老库没有这一列时先进来补列
        try:
            conn.execute("create index if not exists ix_asset_product on asset(product_id)")
        except sqlite3.OperationalError:
            pass

    # -- 连接 ---------------------------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        """每次操作单独开连接：路由跑在线程池里，不能共享连接对象。"""
        conn = sqlite3.connect(str(self.db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma journal_mode=wal")
        return conn

    # -- 写入 ---------------------------------------------------------------
    def ingest(
        self,
        *,
        path: str,
        kind: str = "",
        product_id: str = "",
        origin: Any = None,
        cost: float = 0,
        tags: Iterable[Iterable[str]] | None = None,
        meta: Any = None,
        text: str = "",
        asset_id: str = "",
        full: bool = False,
        probe: bool = True,
        thumb: bool = False,
    ) -> dict[str, Any]:
        """收一条素材。文件必须在，同指纹的已存在就返回已有的那条。

        ``product_id`` 是产品维度（产品资产必填，形象/知识域可空）；值由调用方给，
        代码里不拼品牌名、不认编码规则。
        ``tags`` 的每一项是 ``[组名, 值]``，例如 ``["卖点", "控油"]``。
        ``text`` 放口播稿 / 画面描述这类可搜文本，检索时一起匹配。
        ``thumb`` 默认关：扫目录时逐条抽帧太慢，交给 ``ensure_thumb`` 按需生成。
        """
        p = Path(str(path)).expanduser()
        if not p.is_file():
            raise FileNotFoundError(str(path))
        fp = _fingerprint(p)
        now = _now()
        record = {
            "id": asset_id or f"a_{fp[:16]}",
            "kind": kind or DEFAULT_KINDS.get(p.suffix.lower(), "file"),
            "product_id": product_id or None,
            "path": str(p.resolve()),
            "fp": fp,
            "bytes": p.stat().st_size,
            "origin": _json(origin),
            "cost": float(cost or 0),
            "text": text or None,
            "meta": _json(meta),
            "created": now,
            "updated": now,
        }
        with self._conn() as conn:
            hit = conn.execute("select * from asset where fp = ?", (fp,)).fetchone()
            if hit is not None:
                # 同一条素材再登记一次：允许补充文本/成本（先入库后来稿、补备注都走这里），
                # 但不覆盖已有内容为空时的情况。
                data = self._row(hit, conn=conn)
                data["existed"] = True
                upd = {}
                if text and text != (data.get("text") or ""):
                    upd["text"] = text
                if cost and not data.get("cost"):
                    upd["cost"] = float(cost)
                if origin and not data.get("origin"):
                    upd["origin"] = _json(origin)
                if product_id and not data.get("product_id"):
                    # 先入库、后指定产品：允许补，不覆盖已归好的产品
                    upd["product_id"] = product_id
                if upd:
                    sets = ", ".join(f"{k} = ?" for k in upd)
                    conn.execute(f"update asset set {sets}, updated = ? where id = ?",
                                 [*upd.values(), _now(), data["id"]])
                    data = self.get(data["id"], conn=conn)
                    data["existed"] = True
                for pair in tags or []:
                    pair = list(pair)
                    if len(pair) >= 2:
                        conn.execute(
                            "insert or ignore into tag (asset_id, group_name, name) values (?, ?, ?)",
                            (data["id"], str(pair[0]), str(pair[1])),
                        )
                return data
            conn.execute(
                """insert into asset (id, tenant_id, kind, product_id, path, fp, hash, bytes, duration,
                                      width, height, codec, thumb, text, origin,
                                      status, cost, created, updated, meta)
                   values (?, 'local', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?)""",
                (record["id"], record["kind"], record["product_id"], record["path"], record["fp"],
                 _sha256(p) if full else None, record["bytes"], None,
                 None, None, None, None, record["text"], record["origin"],
                 record["cost"], record["created"], record["updated"], record["meta"]),
            )
            for pair in tags or []:
                pair = list(pair)
                if len(pair) >= 2:
                    conn.execute(
                        "insert or ignore into tag (asset_id, group_name, name) values (?, ?, ?)",
                        (record["id"], str(pair[0]), str(pair[1])),
                    )
        # 技术参数与封面在事务外做：外部进程失败不能把入库一起回滚
        if probe and record["kind"] in VIDEO_KINDS | AUDIO_KINDS | {"image"}:
            self._apply_probe(record["id"], p)
        if thumb:
            self.ensure_thumb(record["id"])
        data = self.get(record["id"])
        data["existed"] = False
        return data

    def _apply_probe(self, asset_id: str, path: Path) -> None:
        info = _probe(path)
        if not info:
            return
        with self._conn() as conn:
            conn.execute(
                "update asset set duration = coalesce(?, duration), width = coalesce(?, width),"
                " height = coalesce(?, height), codec = coalesce(?, codec), updated = ? where id = ?",
                (info.get("duration"), info.get("width"), info.get("height"),
                 info.get("codec"), _now(), asset_id),
            )

    def ensure_thumb(self, asset_id: str) -> str | None:
        """给一条视频/图片生成封面，返回缩略图路径。生成不了就返回 None。"""
        row = self.get(asset_id)
        if row.get("thumb"):
            return row["thumb"]
        src = Path(row["path"])
        if not src.is_file():
            return None
        out = self.thumb_dir / f"{row['id']}.jpg"
        if not _thumb(src, out):
            return None
        with self._conn() as conn:
            conn.execute("update asset set thumb = ?, updated = ? where id = ?",
                         (str(out), _now(), asset_id))
        return str(out)

    def scan(self, root: str, *, recursive: bool = True, limit: int = 5000,
             probe: bool = True, product_id: str = "") -> dict[str, Any]:
        """扫一个目录，把认得的文件全收进来。已收过的（同指纹）自动跳过。

        ``product_id`` 传了就给目录里每条都归到这个产品下（扫某个产品目录时用）。
        """
        base = Path(str(root)).expanduser()
        if not base.is_dir():
            raise NotADirectoryError(str(root))
        it = base.rglob("*") if recursive else base.glob("*")
        added, skipped, failed = 0, 0, 0
        for p in it:
            if added >= limit:
                break
            kind = DEFAULT_KINDS.get(p.suffix.lower())
            if not kind or not p.is_file():
                continue
            try:
                row = self.ingest(path=str(p), kind=kind, origin={"scan": str(base)},
                                  probe=probe, product_id=product_id)
                skipped += 1 if row.get("existed") else 0
                added += 0 if row.get("existed") else 1
            except OSError:
                failed += 1
        return {"root": str(base), "added": added, "skipped": skipped, "failed": failed}

    def patch(
        self,
        asset_id: str,
        *,
        status: str | None = None,
        cost: float | None = None,
        meta: Any = None,
        text: str | None = None,
        kind: str | None = None,
        product_id: str | None = None,
    ) -> dict[str, Any]:
        sets, args = [], []
        for col, val in (("status", status), ("cost", cost), ("text", text), ("kind", kind),
                         ("product_id", product_id)):
            if val is not None:
                sets.append(f"{col} = ?")
                args.append(val)
        if meta is not None:
            sets.append("meta = ?")
            args.append(_json(meta))
        if not sets:
            return self.get(asset_id)
        sets.append("updated = ?")
        args.append(_now())
        args.append(asset_id)
        with self._conn() as conn:
            conn.execute(f"update asset set {', '.join(sets)} where id = ?", args)
        return self.get(asset_id)

    def add_tag(self, asset_id: str, group: str, name: str) -> dict[str, Any]:
        with self._conn() as conn:
            conn.execute(
                "insert or ignore into tag (asset_id, group_name, name) values (?, ?, ?)",
                (asset_id, str(group), str(name)),
            )
        return self.get(asset_id)

    def del_tag(self, asset_id: str, group: str, name: str) -> dict[str, Any]:
        with self._conn() as conn:
            conn.execute(
                "delete from tag where asset_id = ? and group_name = ? and name = ?",
                (asset_id, str(group), str(name)),
            )
        return self.get(asset_id)

    def link(self, src: str, dst: str, rel: str) -> dict[str, Any]:
        """记一条关系。镜头→素材、成片→镜头、素材→投放计划，都用它。"""
        with self._conn() as conn:
            conn.execute("insert or ignore into link (src, dst, rel) values (?, ?, ?)",
                         (src, dst, str(rel)))
        return {"src": src, "dst": dst, "rel": rel}

    def metric(self, asset_id: str, day: str, *, spend: float = 0, clicks: int = 0,
               conv: int = 0, gmv: float = 0) -> dict[str, Any]:
        with self._conn() as conn:
            conn.execute(
                """insert into metric (asset_id, day, spend, clicks, conv, gmv)
                   values (?, ?, ?, ?, ?, ?)
                   on conflict(asset_id, day) do update set
                     spend = excluded.spend, clicks = excluded.clicks,
                     conv = excluded.conv, gmv = excluded.gmv""",
                (asset_id, str(day), float(spend or 0), int(clicks or 0),
                 int(conv or 0), float(gmv or 0)),
            )
        return {"asset": asset_id, "day": day}

    def review(self, asset_id: str, state: str, *, by: str = "", note: str = "",
               tcode: float | None = None) -> dict[str, Any]:
        with self._conn() as conn:
            conn.execute(
                "insert into review (asset_id, state, at, by, note, tcode) values (?, ?, ?, ?, ?, ?)",
                (asset_id, str(state), _now(), by, note, tcode),
            )
            if state in ("approved", "rejected"):
                conn.execute("update asset set status = ?, updated = ? where id = ?",
                             (state, _now(), asset_id))
        return self.get(asset_id)

    def products(self) -> dict[str, Any]:
        """库里出现过哪些 product_id、各有几条资材：产品筛选下拉就靠它。

        不另建产品表：产品名与编码由业务侧（后端建产品时）生成并写进 asset，
        资产索引只认这一个字段，不重复维护一份产品清单。
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "select product_id, count(*) c from asset"
                " where product_id is not null and product_id != ''"
                " group by product_id order by product_id").fetchall()
            return {"rows": [{"product_id": r[0], "count": r[1]} for r in rows]}
        finally:
            conn.close()

    def tag_vocab(self) -> dict[str, list[str]]:
        """标签词表：每个组下有哪些值，按用得多到少。前端做成可点的筛选项。"""
        conn = self._conn()
        try:
            out: dict[str, list[str]] = {}
            for g, n, c in conn.execute(
                    "select group_name, name, count(*) c from tag group by group_name, name"
                    " order by group_name, c desc").fetchall():
                out.setdefault(g, []).append(n)
            return out
        finally:
            conn.close()

    # -- 读取 ---------------------------------------------------------------
    def get(self, asset_id: str, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        own = conn is None
        conn = conn or self._conn()
        try:
            row = conn.execute("select * from asset where id = ?", (asset_id,)).fetchone()
            if row is None:
                raise KeyError(asset_id)
            return self._row(row, conn=conn)
        finally:
            if own:
                conn.close()

    def list(
        self,
        *,
        q: str = "",
        kind: str = "",
        status: str = "",
        tag: str = "",
        product_id: str = "",
        has_product: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        where, args = [], []
        if product_id:
            where.append("a.product_id = ?")
            args.append(product_id)
        elif has_product:
            # 产品域视图：只看已经归到某个产品名下的素材
            where.append("a.product_id is not null and a.product_id != ''")
        if kind:
            where.append("a.kind = ?")
            args.append(kind)
        if status:
            where.append("a.status = ?")
            args.append(status)
        if tag:
            where.append(
                "exists (select 1 from tag t where t.asset_id = a.id and (t.name = ? or t.group_name = ?))"
            )
            args.extend([tag, tag])
        if q:
            # 中文不做分词：子串匹配正好符合"我要找讲控油的那条"这种直觉。
            # 十万条以内 LIKE 全表扫是几十毫秒级，不值得引入 FTS。
            where.append(
                "(a.path like ? or a.text like ? or a.meta like ? or exists "
                "(select 1 from tag t where t.asset_id = a.id and t.name like ?))"
            )
            like = f"%{q}%"
            args.extend([like, like, like, like])
        clause = ("where " + " and ".join(where)) if where else ""
        conn = self._conn()
        try:
            total = conn.execute(f"select count(*) from asset a {clause}", args).fetchone()[0]
            rows = conn.execute(
                f"select a.* from asset a {clause} order by a.created desc limit ? offset ?",
                [*args, int(limit), int(offset)],
            ).fetchall()
            return {"total": total, "rows": [self._row(r, conn=conn) for r in rows]}
        finally:
            conn.close()

    def links(self, asset_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            out = conn.execute("select * from link where src = ? or dst = ?", (asset_id, asset_id)).fetchall()
            return {"rows": [dict(r) for r in out]}
        finally:
            conn.close()

    def metrics(self, asset_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            rows = conn.execute("select * from metric where asset_id = ? order by day", (asset_id,)).fetchall()
            return {"rows": [dict(r) for r in rows]}
        finally:
            conn.close()

    def reviews(self, asset_id: str) -> dict[str, Any]:
        conn = self._conn()
        try:
            rows = conn.execute("select * from review where asset_id = ? order by id", (asset_id,)).fetchall()
            return {"rows": [dict(r) for r in rows]}
        finally:
            conn.close()

    def count(self) -> int:
        conn = self._conn()
        try:
            return int(conn.execute("select count(*) from asset").fetchone()[0])
        finally:
            conn.close()

    def stats(self) -> dict[str, Any]:
        conn = self._conn()
        try:
            by_kind = {r[0]: r[1] for r in conn.execute(
                "select kind, count(*) from asset group by kind").fetchall()}
            by_status = {r[0]: r[1] for r in conn.execute(
                "select status, count(*) from asset group by status").fetchall()}
            total = sum(by_kind.values())
            duration = conn.execute("select coalesce(sum(duration), 0) from asset").fetchone()[0]
            cost = conn.execute("select coalesce(sum(cost), 0) from asset").fetchone()[0]
            return {"total": total, "by_kind": by_kind, "by_status": by_status,
                    "duration": round(float(duration or 0), 2), "cost": round(float(cost or 0), 4),
                    "db": str(self.db), "thumb_dir": str(self.thumb_dir),
                    "ffmpeg": bool(_exe("ffmpeg"))}
        finally:
            conn.close()

    def _row(self, row: sqlite3.Row, *, conn: sqlite3.Connection) -> dict[str, Any]:
        data = dict(row)
        data["origin"] = _unjson(data.get("origin"), {})
        data["meta"] = _unjson(data.get("meta"), {})
        data["tags"] = [{"group": r[0], "name": r[1]} for r in conn.execute(
            "select group_name, name from tag where asset_id = ? order by group_name, name",
            (data["id"],)).fetchall()]
        return data


def attach_asset_routes(app, *, store: AssetsStore) -> None:
    """把资产索引挂到 FastAPI 上。前端只认这几条路，不认库长什么样。"""
    from fastapi import Body, HTTPException, Query, Request
    from fastapi.responses import FileResponse, StreamingResponse

    @app.post("/ai/assets/ingest")
    def ingest(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return store.ingest(
                path=payload.get("path", ""),
                kind=payload.get("kind", ""),
                product_id=payload.get("product_id") or "",
                origin=payload.get("origin"),
                cost=payload.get("cost") or 0,
                tags=payload.get("tags") or [],
                meta=payload.get("meta"),
                text=payload.get("text") or "",
                asset_id=payload.get("id", ""),
                full=bool(payload.get("full", False)),
                thumb=bool(payload.get("thumb", False)),
            )
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail={"code": "no_file", "msg": "文件不存在"})

    @app.post("/ai/assets/scan")
    def scan(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return store.scan(payload.get("root", ""),
                              recursive=bool(payload.get("recursive", True)),
                              limit=int(payload.get("limit") or 5000),
                              probe=bool(payload.get("probe", True)),
                              product_id=payload.get("product_id") or "")
        except NotADirectoryError:
            raise HTTPException(status_code=404, detail={"code": "no_dir", "msg": "目录不存在"})

    @app.get("/ai/assets/list")
    def list_assets(q: str = "", kind: str = "", status: str = "", tag: str = "",
                    product_id: str = "", has_product: bool = False,
                    limit: int = Query(100, ge=1, le=500), offset: int = 0) -> dict[str, Any]:
        return store.list(q=q, kind=kind, status=status, tag=tag, product_id=product_id,
                          has_product=has_product, limit=limit, offset=offset)

    @app.get("/ai/assets/stats")
    def stats() -> dict[str, Any]:
        return store.stats()

    @app.get("/ai/assets/tags")
    def tags() -> dict[str, Any]:
        return store.tag_vocab()

    @app.get("/ai/assets/products")
    def products() -> dict[str, Any]:
        return store.products()

    @app.get("/ai/assets/{asset_id}")
    def get_asset(asset_id: str) -> dict[str, Any]:
        try:
            return store.get(asset_id)
        except KeyError:
            raise HTTPException(status_code=404, detail={"code": "no_asset", "msg": "没有这条素材"})

    @app.patch("/ai/assets/{asset_id}")
    def patch_asset(asset_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return store.patch(asset_id, status=payload.get("status"),
                           cost=payload.get("cost"), meta=payload.get("meta"),
                           text=payload.get("text"), kind=payload.get("kind"),
                           product_id=payload.get("product_id"))

    @app.get("/ai/assets/{asset_id}/thumb")
    def thumb(asset_id: str):
        try:
            path = store.ensure_thumb(asset_id)
        except KeyError:
            raise HTTPException(status_code=404, detail={"code": "no_asset", "msg": "没有这条素材"})
        if not path:
            raise HTTPException(status_code=404, detail={"code": "no_thumb", "msg": "生成不了封面"})
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/ai/assets/{asset_id}/raw")
    def raw(asset_id: str, request: Request, dl: bool = False):
        """原文件直出。带 Range，视频能拖进度条；``dl=1`` 变成下载。

        面板是网页，不能拿 ``file://`` 打开本机文件，所以"看原件"必须走这条路。
        本地和云端同一套：云端只是慢在带宽上，不用另一套实现。
        """
        try:
            row = store.get(asset_id)
        except KeyError:
            raise HTTPException(status_code=404, detail={"code": "no_asset", "msg": "没有这条素材"})
        src = Path(str(row.get("path") or ""))
        if not src.is_file():
            raise HTTPException(status_code=404,
                                detail={"code": "no_file", "msg": "原文件不在了（可能被移动或删除）"})
        size = src.stat().st_size
        mtype = media_type_of(src)
        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            # inline 才能就地预览；文件名走 RFC 5987，中文名不会乱码。
            "Content-Disposition": f"{'attachment' if dl else 'inline'}; filename*=UTF-8''{quote(src.name)}",
        }
        span = parse_range(request.headers.get("range") or "", size)
        if span is None:
            return FileResponse(str(src), media_type=mtype, headers=headers)
        start, end = span
        length = end - start + 1

        def body():
            with src.open("rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(512 * 1024, left))
                    if not chunk:
                        break
                    left -= len(chunk)
                    yield chunk

        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(length)
        return StreamingResponse(body(), status_code=206, media_type=mtype, headers=headers)

    @app.post("/ai/assets/{asset_id}/reveal")
    def reveal(asset_id: str) -> dict[str, Any]:
        """在文件管理器里选中这个文件。桌面端专属，云端调用就是"打不开"。"""
        try:
            row = store.get(asset_id)
        except KeyError:
            raise HTTPException(status_code=404, detail={"code": "no_asset", "msg": "没有这条素材"})
        ok, msg = reveal_in_folder(str(row.get("path") or ""))
        if not ok:
            raise HTTPException(status_code=400, detail={"code": "no_reveal", "msg": msg})
        return {"ok": True, "path": row.get("path")}

    @app.post("/ai/assets/{asset_id}/tag")
    def add_tag(asset_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return store.add_tag(asset_id, payload.get("group", ""), payload.get("name", ""))

    @app.delete("/ai/assets/{asset_id}/tag")
    def del_tag(asset_id: str, group: str, name: str) -> dict[str, Any]:
        return store.del_tag(asset_id, group, name)

    @app.post("/ai/assets/{asset_id}/link")
    def add_link(asset_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return store.link(asset_id, payload.get("dst", ""), payload.get("rel", ""))

    @app.get("/ai/assets/{asset_id}/links")
    def list_links(asset_id: str) -> dict[str, Any]:
        return store.links(asset_id)

    @app.post("/ai/assets/{asset_id}/metric")
    def add_metric(asset_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return store.metric(asset_id, payload.get("day", ""),
                            spend=payload.get("spend") or 0,
                            clicks=payload.get("clicks") or 0,
                            conv=payload.get("conv") or 0,
                            gmv=payload.get("gmv") or 0)

    @app.get("/ai/assets/{asset_id}/metrics")
    def list_metrics(asset_id: str) -> dict[str, Any]:
        return store.metrics(asset_id)

    @app.post("/ai/assets/{asset_id}/review")
    def add_review(asset_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return store.review(asset_id, payload.get("state", ""),
                            by=payload.get("by", ""), note=payload.get("note", ""),
                            tcode=payload.get("tcode"))

    @app.get("/ai/assets/{asset_id}/reviews")
    def list_reviews(asset_id: str) -> dict[str, Any]:
        return store.reviews(asset_id)
