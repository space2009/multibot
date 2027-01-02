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
import os
import re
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

# 库内骨架（按画板那张树：三个分支）。系统另外要两个：成片（产物落点）与 _sys（账本/缩略图）。
# 名字就是给人看的目录名，不带 01_/02_ 这类编号。
LIBRARY_DIRS: tuple[str, ...] = (
    "产品资产",
    "形象资产/达人",
    "形象资产/数字人",
    "形象资产/漫剧角色",
    "知识库/口播稿",
    "知识库/直播话术",
    "知识库/剧本库",
    "知识库/公司规程/员工手册",
    "知识库/公司规程/岗位SOP",
    "成片",
    "_sys/thumb",
    "_sys/proxy",
    "_sys/trash",
)

# 每个产品卡下面固定这几格：包装图、动作参考、卖点、说明书。空着也比后面乱建好。
PRODUCT_DIRS: tuple[str, ...] = (
    "说明书",
    "包装静态图/外包装",
    "包装静态图/内包装",
    "动作参考/开盒",
    "动作参考/开盖",
    "动作参考/开盒出料",
    "辅助参考/文字层平面图",
    "辅助参考/大小参照图",
    "卖点",
)

_BAD_DIR_CHARS = '<>:"/\\|?*'

# 固定骨架按画板顺序排，别让中文按码点乱序（"成片"会跑到"知识库"前面）。
_DIR_ORDER = {name: i for i, name in enumerate(
    ["产品资产", "形象资产", "达人", "数字人", "漫剧角色", "知识库",
     "口播稿", "直播话术", "剧本库", "公司规程", "员工手册", "岗位SOP", "成片"])}


def safe_dir(name: str) -> str:
    """目录名用品牌/产品自己的名字，只把 Windows 不允许的字符换掉。"""
    text = "".join("_" if ch in _BAD_DIR_CHARS else ch for ch in str(name or "").strip())
    return text.strip(" .") or "_"


def ensure_library_tree(root: str | Path) -> Path:
    base = Path(root)
    for rel in LIBRARY_DIRS:
        (base / rel).mkdir(parents=True, exist_ok=True)
    return base

# 编号只认形状，不认内容：b01、b07… 与 b01-P0003。号由后端发，人不用编。
_BRAND_ID_RE = re.compile(r"b(\d+)")
_PRODUCT_ID_RE = re.compile(r"(b\d+)-P(\d+)")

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

-- ===========================================================================
-- 资产库骨架：按《资产库设计方案》第 6 节建。字段名、语义与设计对齐，
-- 只是方言换成 SQLite（timestamptz→text 存 ISO、text[]→text 存逗号分隔、
-- vector→text 存 JSON，上 PG 时逐列换回原类型，见 docs/资产库表结构.md）。
-- 这张骨架表先建全，功能一层层挂上来，不再边做功能边补表。
-- ===========================================================================

-- 1 品牌：品牌是数据，不是常量（代码里不许出现品牌名或内置码表）
create table if not exists brand (
    brand_id   text primary key,               -- 后端生成 b01 / b02…（无内置码表）
    name       text not null,                  -- 品牌名，可改
    status     text not null default 'active',
    created_at text
);

-- 2 产品
create table if not exists product (
    product_id text primary key,               -- {brand_id}-P0001，后端生成
    brand_id   text not null references brand(brand_id),
    name       text not null,
    category   text,
    status     text not null default 'active',
    created_at text
);
create index if not exists ix_product_brand on product(brand_id, status);

-- 3 说明书结构化：事实层，锁死
create table if not exists product_fact (
    product_id   text not null references product(product_id),
    fact_key     text not null,                -- efficacy|ingredient|price|model|cert
    fact_value   text not null,
    source_asset text,                         -- 说明书资产 id
    locked       integer not null default 1,
    primary key (product_id, fact_key, fact_value)
);

-- 4（asset 主表在上方，本迁移只给它补列，见 _MIGRATIONS）

-- 5 标签：卖点、场景、片型、钩子类型都走这一张
--   （老库里这张表叫 tag，列名 group_name/name，语义与本表一致，不改名不搬数据）
-- create table if not exists asset_tag (
--     asset_id  text not null,
--     tag_type  text not null,                -- selling_point|scene|film_type|hook_type|shot
--     tag_value text not null
-- );

-- 6 卖点库
create table if not exists selling_point (
    sp_id      text primary key,
    product_id text references product(product_id),
    type       text,                           -- 成分|含量|场景|对比|资质
    mechanism  text,                           -- 机理
    perceived  text,                           -- 用户能感知到的变化
    evidence   text,                           -- 数据/检测/资质
    forbidden  text,                           -- 禁用表述
    source     text                            -- 同款口播稿提炼 | 同品类仿写
);
create index if not exists ix_sp_product on selling_point(product_id, type);

-- 7 钩子库（黄金 3 秒）
create table if not exists hook (
    hook_id    text primary key,
    type       text,                           -- 悬念|价格|痛点|对比|反常识
    text       text not null,
    visual     text,                           -- 画面要求
    fit_film   text,                           -- 设计为 text[]，这里存 {IP塑片,混剪}
    completion real,                           -- 完播率回流
    status     text default 'active'
);

-- 8 形象资产
create table if not exists talent (
    talent_id   text primary key,               -- 后端生成 TR01…
    kind        text not null,                  -- 达人|数字人|漫剧角色
    name        text,
    persona     text,                           -- 人设卡摘要
    brand_scope text,                           -- 设计为 text[]
    status      text default 'active'
);

-- 9 口播稿 / 剧本（同一张，按 doc_type 区分）
create table if not exists script_doc (
    script_id  text primary key,
    doc_type   text not null,                   -- 口播稿|直播话术|剧本
    product_id text,
    talent_id  text,
    topic      text,                            -- 题材（剧本）
    body       text not null,                   -- 原文（不可变快照）
    target_sec integer,
    proofread  integer default 0,               -- 校字是否完成（未校字不进正式库）
    embedding  text,                            -- 设计为 vector(1536)，这里存 JSON
    created_at text
);
create index if not exists ix_script_product on script_doc(product_id, doc_type);

-- 10 成片
create table if not exists film (
    film_id    text primary key,
    product_id text references product(product_id),
    film_type  text not null,                   -- IP塑片|口播片|剧情片|混剪
    version    integer not null default 1,
    dir        text not null,                   -- v{n} 目录
    duration   real,                            -- 秒
    status     text default 'draft',            -- draft|review|published|archived
    group_id   text,                            -- 生产小组 id（video6 等）
    created_at text
);
create index if not exists ix_film_product on film(product_id, status);

-- 11 镜头级：返工与归因的最小单位
create table if not exists film_shot (
    film_id    text not null references film(film_id),
    shot_no    integer not null,
    start_sec  real,
    end_sec    real,
    clip_path  text,
    vo_text    text,
    primary key (film_id, shot_no)
);

-- 12 成片/镜头 ↔ 常量资产引用（归因的骨架）
--   设计里 shot_no 为 null 表示整片级；SQLite 的复合主键不约束 null，
--   所以整片级统一写 0，不上 null。
create table if not exists film_link (
    film_id  text not null references film(film_id),
    shot_no  integer not null default 0,        -- 0 = 整片级
    asset_id text not null,
    role     text not null,                     -- 人物一致性|产品一致性|素材|人设
    primary key (film_id, shot_no, asset_id, role)
);
create index if not exists ix_film_link_asset on film_link(asset_id);

-- 13 投放回流
create table if not exists publish_record (
    film_id    text not null references film(film_id),
    channel    text not null,                   -- 抖音|千川|…
    spend      real,
    gmv        real,
    roi        real,
    views      integer,
    completion real,
    stat_date  text not null,
    primary key (film_id, channel, stat_date)
);

-- 14 剧集（短剧创作台的顶层：一个剧名 = 一个 project，下挂多集）
--    真相同时在文件里（project.json 等），这张表只做"有哪些剧、排到第几集"的索引。
create table if not exists drama_project (
    project_id      text primary key,
    name            text not null,              -- 剧名
    brand_id        text,
    brand_name      text,
    product_id      text,
    product_name    text,
    crew_id         text,                       -- 承接生产的小组（drama7）
    director_bot_id text,                       -- 编导 bot：派单只发给它
    synopsis        text,                       -- 剧情概要（人填，一句话到一段话都行）
    genre           text,                       -- 剧情
    aspect          text,                       -- 9:16 / 16:9（首帧锁定后不能改）
    fps             integer,
    style           text,
    recipe_id       text,                       -- 配方在 _sys/recipes/<id>.json
    recipe_version  integer,
    status          text not null default 'draft',
    root_dir        text not null,              -- 成片\品牌\产品\剧情\剧名
    created_at      text,
    updated_at      text
);
create index if not exists ix_drama_project_status on drama_project(status);

-- 15 集
create table if not exists drama_episode (
    episode_id      text primary key,
    project_id      text not null references drama_project(project_id),
    ep_no           integer not null,
    title           text,
    status          text not null default 'draft',   -- 阶段键：script|casting|…|approved
    target_duration_s integer,
    script_path     text,
    final_asset_id  text,
    locked_at       text,                            -- G1 锁脚本时间
    created_at      text,
    updated_at      text
);
create unique index if not exists ux_drama_episode_no on drama_episode(project_id, ep_no);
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
    # 设计第 4 张表 asset 的其余字段：老库只补列，不动数据。
    # domain 是设计里的域（product|talent|knowledge|film），分类口径先由
    # docs/资产库规范.md 约束，这一列留给后续按域筛选时用。
    ("domain", "alter table asset add column domain text not null default ''"),
    ("subtype", "alter table asset add column subtype text not null default ''"),
    ("mime", "alter table asset add column mime text"),
    ("version", "alter table asset add column version integer not null default 1"),
    ("ai_generated", "alter table asset add column ai_generated integer not null default 0"),
    ("owner_id", "alter table asset add column owner_id text"),
)

# 镜头级也要跟着长：创作台要按镜头记"这一镜重跑了几次、为什么失败、脸对不对"。
# 归因靠这四个字段，缺了就只能整片重来——所以它们跟 film_shot 一起进老库。
_SHOT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("prompt_hash", "alter table film_shot add column prompt_hash text"),
    ("attempts", "alter table film_shot add column attempts integer not null default 0"),
    ("fail_class", "alter table film_shot add column fail_class text"),
    ("face_check", "alter table film_shot add column face_check text"),
)

# 剧集表补列：老库的 drama_project 没有 synopsis（开场只问两件事之后新增的剧情概要）
_DRAMA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("synopsis", "alter table drama_project add column synopsis text"),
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
    """资产管理：库根就是一个普通文件夹，账本在它自己的 `_sys` 里。

    库长这样（设计第五节的树，靠脚本建，不靠人记）：

        01_产品/  02_形象/  03_知识库/  04_成片/
        _sys/ assets.db   thumb/   proxy/   trash/

    账本跟着库走，所以"备份"就是拷这一个文件夹、"换机器"就是把这一个文件夹带走；
    素材仍然不搬（原位索引），只是系统自己产的东西从此只落在这棵树里。
    """

    def __init__(self, library_root: str | Path, *,
                 legacy_db: str | Path | None = None,
                 legacy_thumbs: str | Path | None = None) -> None:
        root = Path(library_root)
        sys_dir = root / "_sys"
        ensure_library_tree(root)
        sys_dir.mkdir(parents=True, exist_ok=True)
        self.library = root
        self.base = sys_dir
        self.db = sys_dir / "assets.db"
        self.thumb_dir = sys_dir / "thumb"
        # 老版本账本在 <数据目录>/assets 下：库根换成大硬盘后，账本跟着搬一次，
        # 只搬账本与缩略图，素材一条不动（路径本来就是原位的）。
        if legacy_db and not self.db.exists():
            old = Path(legacy_db)
            if old.is_file():
                try:
                    shutil.copy2(old, self.db)
                except OSError:
                    pass
        if legacy_thumbs and not self.thumb_dir.exists():
            old_t = Path(legacy_thumbs)
            if old_t.is_dir():
                try:
                    shutil.copytree(old_t, self.thumb_dir)
                except OSError:
                    pass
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
        # 镜头级四列：老库里 film_shot 没有这四列时补上，只加列不动数据
        shot_cols = {r[1] for r in conn.execute("pragma table_info(film_shot)").fetchall()}
        for col, sql in _SHOT_COLUMNS:
            if col not in shot_cols:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError:
                    pass
        # 剧集表：老库里 drama_project 还没有 synopsis 时补上
        drama_cols = {r[1] for r in conn.execute("pragma table_info(drama_project)").fetchall()}
        for col, sql in _DRAMA_COLUMNS:
            if col not in drama_cols:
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
        # 设计的复合索引 asset(product_id, domain, subtype, status)：同上，补列后再建
        try:
            conn.execute(
                "create index if not exists ix_asset_domain"
                " on asset(product_id, domain, subtype, status)"
            )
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
    def product_of_path(self, path: str | Path) -> str:
        """文件在产品卡目录里躺着，就按目录认它属于哪个产品（`产品资产\\品牌\\产品名\\…`）。"""
        try:
            rel = Path(str(path)).resolve().relative_to(self.library.resolve())
        except (ValueError, OSError):
            return ""
        parts = rel.parts
        if len(parts) >= 3 and parts[0] == "产品资产":
            return self.resolve_product(parts[2])
        return ""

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
        # 归户传产品名也认：落库统一成产品号（认不出来的老值原样保留）
        p = Path(str(path)).expanduser()
        if not p.is_file():
            raise FileNotFoundError(str(path))
        # 文件已经躺在 产品资产\<品牌>\<产品名>\ 里，就不必再问它是哪个产品
        product_id = self.resolve_product(product_id) if product_id else self.product_of_path(p)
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
        if product_id is not None:
            # 传产品名也认，落库只存编号（或库里在用的老值）
            product_id = self.resolve_product(product_id)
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

    # -- 品牌 / 产品：编号一律由这里生成，代码里没有品牌名、也没有码表 ---------
    # 人只提供两样东西：品牌叫什么、产品叫什么（都来自包装上的实物证据）。
    # b01 / b01-P0001 这种号由后端发，谁都不用手工编，也就不会编错、不会撞号。
    def _brand_row(self, conn: sqlite3.Connection, brand: str) -> sqlite3.Row | None:
        tok = str(brand or "").strip()
        if not tok:
            return None
        return (conn.execute("select brand_id, name from brand where brand_id = ?", (tok,)).fetchone()
                or conn.execute("select brand_id, name from brand where lower(name) = lower(?)",
                                (tok,)).fetchone())

    def _ensure_brand(self, conn: sqlite3.Connection, name: str) -> sqlite3.Row:
        row = self._brand_row(conn, name)
        if row is not None:
            return row
        n = 0
        for (bid,) in conn.execute("select brand_id from brand").fetchall():
            m = _BRAND_ID_RE.fullmatch(str(bid or ""))
            if m:
                n = max(n, int(m.group(1)))
        bid = f"b{n + 1:02d}"
        conn.execute("insert into brand (brand_id, name, status, created_at) values (?,?,?,?)",
                     (bid, name, "active", _now()))
        return conn.execute("select brand_id, name from brand where brand_id = ?", (bid,)).fetchone()

    def brand_dir(self, brand_name: str) -> Path:
        return self.library / "产品资产" / safe_dir(brand_name)

    def product_dir(self, brand_name: str, product_name: str) -> Path:
        return self.brand_dir(brand_name) / safe_dir(product_name)

    def ensure_product_dirs(self, brand_name: str, product_name: str) -> Path:
        """新产品一建立，产品卡那几格目录就跟着建出来（空着也比后面乱建好）。"""
        base = self.product_dir(brand_name, product_name)
        for rel in PRODUCT_DIRS:
            (base / rel).mkdir(parents=True, exist_ok=True)
        return base

    def create_brand(self, name: str) -> dict[str, Any]:
        name = str(name or "").strip()
        if not name:
            raise ValueError("品牌名不能空")
        with self._conn() as conn:
            row = self._brand_row(conn, name)
            existed = row is not None
            row = row or self._ensure_brand(conn, name)
        self.brand_dir(str(row["name"])).mkdir(parents=True, exist_ok=True)
        return {"brand_id": row["brand_id"], "name": row["name"], "existed": existed,
                "dir": str(self.brand_dir(str(row["name"])))}

    def create_product(self, *, brand: str, name: str, category: str = "") -> dict[str, Any]:
        """建一个产品号。品牌不存在就顺手建（品牌只是数据，多一个不算错）。"""
        name = str(name or "").strip()
        if not name:
            raise ValueError("产品名不能空")
        with self._conn() as conn:
            brow = self._ensure_brand(conn, str(brand or "").strip())
            hit = conn.execute("select product_id, name from product"
                               " where brand_id = ? and lower(name) = lower(?)",
                               (brow["brand_id"], name)).fetchone()
            if hit is not None:
                pid, pname, existed = hit["product_id"], hit["name"], True
            else:
                n = 0
                for (old,) in conn.execute("select product_id from product where brand_id = ?",
                                           (brow["brand_id"],)).fetchall():
                    m = _PRODUCT_ID_RE.fullmatch(str(old or ""))
                    if m:
                        n = max(n, int(m.group(2)))
                pid, pname, existed = f"{brow['brand_id']}-P{n + 1:04d}", name, False
                conn.execute("insert into product (product_id, brand_id, name, category, status, created_at)"
                             " values (?,?,?,?,?,?)",
                             (pid, brow["brand_id"], pname, category or None, "active", _now()))
        folder = self.ensure_product_dirs(str(brow["name"]), pname)
        return {"product_id": pid, "name": pname, "brand_id": brow["brand_id"],
                "brand_name": brow["name"], "existed": existed, "dir": str(folder)}

    def resolve_product(self, token: str) -> str:
        """把「人说的话」换成产品号：认编码、认产品名、认「品牌-产品名」。

        认不出来就原样返回 —— 库里已经在用的老值不能因为这次改名就失联。
        """
        tok = str(token or "").strip()
        if not tok:
            return ""
        with self._conn() as conn:
            hit = conn.execute("select product_id from product where product_id = ?", (tok,)).fetchone()
            if hit is not None:
                return hit[0]
            hit = conn.execute("select product_id from product where lower(name) = lower(?)",
                               (tok,)).fetchone()
            if hit is not None:
                return hit[0]
            if "-" in tok:
                bname, pname = tok.split("-", 1)
                hit = conn.execute(
                    "select p.product_id from product p join brand b on b.brand_id = p.brand_id"
                    " where (b.brand_id = ? or lower(b.name) = lower(?)) and lower(p.name) = lower(?)",
                    (bname.strip(), bname.strip(), pname.strip())).fetchone()
                if hit is not None:
                    return hit[0]
        return tok

    def rehome_product(self, src: str, dst: str) -> dict[str, Any]:
        """把一个旧产品号下的素材整体换到正式产品号上（改名/建号后收尾用）。"""
        s = str(src or "").strip()
        d = self.resolve_product(dst)
        if not s or not d:
            raise ValueError("from / to 都得给")
        with self._conn() as conn:
            known = conn.execute("select 1 from product where product_id = ?", (d,)).fetchone()
            if known is None and conn.execute("select 1 from asset where product_id = ?", (d,)).fetchone() is None:
                raise KeyError(d)
            n = conn.execute("update asset set product_id = ?, updated = ? where product_id = ?",
                             (d, _now(), s)).rowcount
        return {"from": s, "to": d, "moved": n}

    def brands(self) -> dict[str, Any]:
        """品牌 → 产品 → 条数。前端按品牌分组就靠这一份。"""
        conn = self._conn()
        try:
            rows = []
            for b in conn.execute("select brand_id, name, status from brand order by brand_id").fetchall():
                prods = [{"product_id": r[0], "name": r[1], "count": r[2]}
                         for r in conn.execute(
                             "select p.product_id, p.name,"
                             " (select count(*) from asset a where a.product_id = p.product_id)"
                             " from product p where p.brand_id = ? order by p.product_id",
                             (b["brand_id"],)).fetchall()]
                rows.append({"brand_id": b["brand_id"], "name": b["name"], "status": b["status"],
                             "products": prods,
                             "count": sum(p["count"] for p in prods)})
            return {"rows": rows}
        finally:
            conn.close()

    def products(self) -> dict[str, Any]:
        """产品筛选下拉：已建产品的都在（哪怕 0 条素材），库里在用的旧值也不藏。

        ``registered=false`` 的那几行就是还没建产品号、但素材已经挂在某个
        字符串下面的情况（例如按产品名手工写的第一批），提示一次 rehome 就干净了。
        """
        conn = self._conn()
        try:
            rows = [{"product_id": r[0], "name": r[1] or "", "brand_id": r[2] or "",
                     "brand_name": r[3] or "", "category": r[4] or "",
                     "count": r[5], "registered": True}
                    for r in conn.execute(
                        "select p.product_id, p.name, p.brand_id, b.name, p.category,"
                        " (select count(*) from asset a where a.product_id = p.product_id)"
                        " from product p left join brand b on b.brand_id = p.brand_id"
                        " order by p.brand_id, p.product_id").fetchall()]
            for r in conn.execute(
                    "select product_id, count(*) c from asset"
                    " where product_id is not null and product_id != ''"
                    " and product_id not in (select product_id from product)"
                    " group by product_id order by product_id").fetchall():
                rows.append({"product_id": r[0], "name": "", "brand_id": "", "brand_name": "",
                             "category": "", "count": r[1], "registered": False})
            for r in rows:
                if r["registered"] and r["brand_name"] and r["name"]:
                    # 下拉选产品时直接跳到这格目录，前端不用自己拼路径
                    r["dir"] = self.product_dir(r["brand_name"], r["name"]).relative_to(
                        self.library).as_posix()
                else:
                    r["dir"] = ""
            return {"rows": rows}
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

    # -- 库根与文件树 -------------------------------------------------------
    def library_info(self) -> dict[str, Any]:
        """库在哪、账本在哪、还剩多少空间。UI 顶上那一行就用它。"""
        root = self.library
        out: dict[str, Any] = {"root": str(root), "db": str(self.db), "exists": root.is_dir()}
        try:
            usage = shutil.disk_usage(str(root))
            out["free"] = int(usage.free)
            out["total"] = int(usage.total)
        except OSError:
            pass
        return out

    def tree(self, path: str = "") -> dict[str, Any]:
        """看一层目录：磁盘上真实有什么，配上账本里的状态。

        树读磁盘、不读账本——没入库的文件照样看得见，这才是"管文件"；
        它只是没有 id 与状态（``in_db=false``）。路径只认库内，出库一律拒。
        """
        root = self.library.resolve()
        target = (root / path).resolve() if path else root
        if target != root and root not in target.parents:
            raise ValueError("路径不在资产库里")
        if not target.is_dir():
            raise NotADirectoryError(str(target))
        dirs, files = [], []
        with os.scandir(target) as it:
            for e in it:
                if e.name.startswith(".") or e.name == "_sys":
                    continue
                if e.is_dir():
                    dirs.append({"name": e.name, "path": str(Path(e.path))})
                else:
                    try:
                        size = e.stat().st_size
                    except OSError:
                        size = 0
                    files.append({"name": e.name, "path": str(Path(e.path)), "bytes": size,
                                  "kind": DEFAULT_KINDS.get(Path(e.name).suffix.lower(), "file")})
        dirs.sort(key=lambda d: (_DIR_ORDER.get(d["name"], len(_DIR_ORDER)), d["name"]))
        files.sort(key=lambda f: f["name"])
        known = self._by_paths([f["path"] for f in files])
        for f in files:
            hit = known.get(f["path"]) or {}
            f["id"] = hit.get("id", "")
            f["status"] = hit.get("status", "")
            f["product_id"] = hit.get("product_id") or ""
            f["in_db"] = bool(hit)
        rel = "" if target == root else str(target.relative_to(root)).replace(os.sep, "/")
        parent = "" if not rel else str(Path(rel).parent).replace(os.sep, "/")
        return {"root": str(root), "path": str(target), "rel": rel,
                "parent": "" if parent in (".", "") else parent,
                "dirs": dirs, "files": files}

    def _by_paths(self, paths: Iterable[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        items = [str(p) for p in paths]
        if not items:
            return out
        conn = self._conn()
        try:
            for i in range(0, len(items), 400):
                chunk = items[i:i + 400]
                marks = ",".join("?" * len(chunk))
                for r in conn.execute(
                        f"select id, path, status, product_id, kind from asset where path in ({marks})",
                        chunk).fetchall():
                    out[str(r["path"])] = dict(r)
        finally:
            conn.close()
        return out

    def in_dir(self, dir: str, *, recursive: bool = False, limit: int = 400) -> dict[str, Any]:
        """树里点中一个目录，右边卡片就列直接躺在它里面的素材。

        ``dir`` 给相对库根的路径（`产品资产/瑜然美/…`）就行，前端不用拼盘符。
        """
        raw = Path(str(dir or "."))
        base = str((raw if raw.is_absolute() else (self.library / raw)).resolve())
        conn = self._conn()
        try:
            rows = conn.execute(
                "select * from asset a where a.path = ? or a.path like ? order by a.path",
                (base, base + os.sep + "%")).fetchall()
            picked = [self._row(r, conn=conn) for r in rows
                      if recursive or str(Path(str(r["path"])).parent) == base]
        finally:
            conn.close()
        for row in picked:
            if not row.get("name"):
                row["name"] = Path(str(row.get("path") or "")).name
            try:
                row["rel"] = str(Path(str(row.get("path") or "")).relative_to(self.library.resolve()).as_posix())
            except (ValueError, OSError):
                row["rel"] = ""
        return {"dir": base, "total": len(picked), "rows": picked[:int(limit)]}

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

    @app.get("/ai/assets/brands")
    def brands() -> dict[str, Any]:
        return store.brands()

    @app.post("/ai/assets/brands")
    def create_brand(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return store.create_brand(payload.get("name", ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "bad_name", "msg": str(exc)})

    @app.post("/ai/assets/products")
    def create_product(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return store.create_product(brand=payload.get("brand", ""),
                                        name=payload.get("name", ""),
                                        category=payload.get("category", "") or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "bad_product", "msg": str(exc)})

    @app.post("/ai/assets/products/rehome")
    def rehome_product(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return store.rehome_product(payload.get("from", ""), payload.get("to", ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "bad_rehome", "msg": str(exc)})
        except KeyError:
            raise HTTPException(status_code=404,
                                detail={"code": "no_product", "msg": "目标产品号不存在，先建产品"})

    @app.post("/ai/library/reveal")
    def library_reveal(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        rel = str(payload.get("rel") or "")
        target = (store.library / rel) if rel else store.library
        if not target.exists():
            raise HTTPException(status_code=404, detail={"code": "no_dir", "msg": "目录不在了"})
        ok, msg = reveal_in_folder(target)
        return {"ok": ok, "msg": msg, "path": str(target)}

    @app.get("/ai/library")
    def library_info() -> dict[str, Any]:
        return store.library_info()

    @app.get("/ai/library/tree")
    def library_tree(path: str = "") -> dict[str, Any]:
        try:
            return store.tree(path)
        except ValueError:
            raise HTTPException(status_code=400,
                                detail={"code": "out_of_library", "msg": "路径不在资产库里"})
        except NotADirectoryError:
            raise HTTPException(status_code=404, detail={"code": "no_dir", "msg": "目录不存在"})

    @app.get("/ai/assets/in_dir")
    def assets_in_dir(dir: str = "", recursive: bool = False,
                      limit: int = Query(400, ge=1, le=2000)) -> dict[str, Any]:
        return store.in_dir(dir, recursive=recursive, limit=limit)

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
