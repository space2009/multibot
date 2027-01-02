# -*- coding: utf-8 -*-
"""短剧创作台：剧集维度的业务层（剧集 = 一组镜头，一组镜头 = 一集成片）。

定位：**不重造调度**。派活仍然由编导 Bot 用 ``multibot send`` 往下发，创作台
只做三件事——把口径结构化落成文件、在闸门处等人点一下、把结果聚合成一块板。

为什么落点是文件而不是数据库：

1. 编导每轮都是全新 CLI 进程、只带最近 12 条历史（``agent_chat.MAX_HISTORY_TURNS``），
   Bot 记不住上一集的设定，所以真相只能落文件、且每轮派单正文写死绝对路径；
2. 文件能整体拷走、能进 git、能人肉打开看——账本（``_sys/assets.db``）只记
   "这条成片属于谁、表现如何"，不记"这一镜该怎么拍"。

目录形状（`<库根>` 就是资产库根）：

    成片\\<品牌>\\<产品>\\剧情\\<剧名>\\
        project.json          # 剧集级设定：画幅、风格、配方、角色引用、闸门
        cast.json             # 全剧角色卡（定妆图/音色 + 指纹 + 是否已锁定）
        ep01\\
            script.json       # 编导作业单：visual 是八个槽，不是一段自由文本
            firstframe\\S01.png
            attempts\\S01.json
            media\\S01.mp4
            sub\\S01.srt       asr\\S01.json  asr\\diff.md
            manifest.json     video.mp4  cover.jpg  meta.json

三道闸门（人点，Bot 只能产 draft / review）：

- G1 锁脚本：分镜与台词定死，``script.json`` 记 ``locked_at``；
- G2 定妆：锁 ``cast.json`` 的 image / voice_ref 路径 + sha256（**不含首帧**，
  首帧在 G2 之后才出，第一批 3 镜由人过一眼放行）；
- G3 过审：写 ``review`` 流水、置 ``approved``，并把这一集收进资产账。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path

# 路由签名里要认 Request（FastAPI 靠类型注解判断"这是原始请求"），而
# ``from __future__ import annotations`` 会把注解留成字符串、在模块全局里找这个名字，
# 所以不能只在函数内部 import，必须放在模块级。
try:  # 只跑业务层时没有 fastapi 也不该炸
    from fastapi import Request
except ImportError:  # pragma: no cover
    Request = Any  # type: ignore[assignment,misc]
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)

STUDIO_PROJECTS = "/ai/studio/projects"
STUDIO_PROJECT = "/ai/studio/projects/{project_id}"
STUDIO_PROJECT_CREW = "/ai/studio/projects/{project_id}/crew"
STUDIO_EPISODES = "/ai/studio/projects/{project_id}/episodes"
STUDIO_EPISODE = "/ai/studio/episodes/{episode_id}"
STUDIO_DISPATCH = "/ai/studio/episodes/{episode_id}/dispatch"
STUDIO_STORY = "/ai/studio/episodes/{episode_id}/story"
STUDIO_BOARD = "/ai/studio/episodes/{episode_id}/board"
STUDIO_REWORK = "/ai/studio/shots/{shot_id}/rework"
STUDIO_ATTEMPTS = "/ai/studio/shots/{shot_id}/attempts"
STUDIO_RELEASE = "/ai/studio/episodes/{episode_id}/firstframe/release"
STUDIO_GATE = "/ai/studio/gates/{gate}"

FILM_DIR = "成片"
GENRE_DIR = "剧情"
RECIPE_DIR = "_sys/recipes"
DEFAULT_RECIPE = "drama-realistic"

# 阶段顺序就是流程顺序：前一个没过闸门，后一个不许开工。
STAGES: tuple[tuple[str, str], ...] = (
    ("story", "剧本"),
    ("script", "立项·分镜"),
    ("casting", "定妆"),
    ("firstframe", "首帧"),
    ("visual", "画面出镜"),
    ("subtitle", "字幕核对"),
    ("editor", "剪辑合成"),
    ("qc", "质检·审片"),
)
STAGE_KEYS = tuple(key for key, _label in STAGES)
STAGE_LABELS = dict(STAGES)

# 每个阶段派给编导的那句话。落点绝对路径由 ``_dispatch_body`` 补在正文第一行。
STAGE_BRIEF: dict[str, str] = {
    "story": (
        "本阶段只写剧本 story.md：分场、谁说什么、动作与画面（只写看到什么，不写特写/推镜/俯拍/转场），"
        "无台词处明写「（无台词）」，每场标题行带「约 N 秒」，产品出现处标【产品】。"
        "同时交 3 句钩子，三种不同角度（对手的恶意 / 结果前置 / 身份反差），不要同一句换说法。"
        "写完停下，等主人改台词并点「锁剧本」。"
    ),
    "script": (
        "本阶段只写作业单：出 script.json，visual 只填八个格"
        "（size / camera / blocking / beats / emotion / env / type / refs），"
        "并停下等主人过「锁脚本」。"
    ),
    "casting": (
        "本阶段派给角色工位：每角色出 3–4 张定妆候选挑 1 + 一条音色样音，"
        "写 cast.json（image / voice_ref 绝对路径 + 两个 sha256 + locked:false）。"
        "回来就停下，报主人去点「定妆定稿」，别自己往下发。"
    ),
    "firstframe": (
        "本阶段派给角色工位出每镜首帧：用已定稿的定妆图 + 静态槽出 firstframe/Sxx.png，"
        "每镜 2–3 张挑 1；**只出前 3 镜就停下**，等主人在创作台点「首帧放行」。"
    ),
    "visual": (
        "首帧已放行，本阶段派给画面工位：一镜一文件，参考素材只有该镜首帧 + 该镜 speaker 的音色，"
        "audio_mode=self_play，时长卡 dur_s，常量块从配方文件原样读。"
    ),
    "subtitle": "本阶段派给字务工位：对 media/ 逐镜 ASR 回取，再拿 script.json 的 line 逐句核，出 sub/ 与 asr/diff.md。",
    "editor": "本阶段派给剪辑工位：按 script.json + media/ + sub/ 合成 video.mp4，保留每镜自演音轨，接缝 20ms 淡入淡出。",
    "qc": "本阶段派给质检工位：五项抽检（角色一致性 / 首帧一致性 / 音轨来源 / 字幕 / 口型），按 shot 打回，并报每镜尝试次数与失败分类。",
}

_SHOT_RE = re.compile(r"(\d+)")

# 剧本（story.md）的落点名与解析口径。剧本是项目第一件产物，独立过 G0，
# 与分镜作业单 script.json 不是同一个东西——不共名，免得混。
STORY_NAME = "story.md"
# 开场 3 秒内要出钩子：中文口播约 4–5 字/秒，3 秒给到 15 字（偏宽，宁宽不误杀）。
HOOK_MAX_CHARS = 15
_SCENE_RE = re.compile(r"^\s*\*{0,2}\s*S(\d+)\s*(.*?)（\s*约\s*(\d+)\s*秒\s*）")
_LINE_RE = re.compile(r"^\s*([^\s（(：:]{1,16})\s*(?:[（(][^）)]*[）)])?\s*[：:]\s*(.+?)\s*$")


def _squash(text: str) -> str:
    """去掉空白、标点与括号，只留字：逐字核对时不该被标点差异绊住。"""
    return re.sub(r"[\s，。！？、；：,.!?;:\"“”'‘’…—\-（）()【】\[\]]", "", str(text or ""))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe(name: str) -> str:
    """剧本名/品牌名会拼进目录：只换掉 Windows 不允许的字符，别改中文。"""
    bad = '<>:"/\\|?*'
    text = "".join("_" if ch in bad else ch for ch in str(name or "").strip())
    return text.strip(" .") or "_"


def _shot_no(shot_id: str) -> int:
    """S03 / shot-3 / 3 → 3。取最后一串数字，取不到就 0。"""
    hits = _SHOT_RE.findall(str(shot_id or ""))
    return int(hits[-1]) if hits else 0


_EP_RE = re.compile(r"^ep\d+$", re.IGNORECASE)


def _ep_dirs(project_dir: Path) -> list[Path]:
    """一部剧下面有哪些集：只认名字长得像 epNN 的目录，别的（cast、_sys）都跳过。"""
    try:
        return sorted(p for p in project_dir.iterdir() if p.is_dir() and _EP_RE.match(p.name))
    except OSError:
        return []


class StudioError(RuntimeError):
    """能直接给人看的一句错。"""


class StudioStore:
    """剧集维度的读写。所有方法都按"文件为主、账本为辅"落。"""

    def __init__(
        self,
        *,
        assets: Any,
        crews: Any = None,
        chat: Any = None,
        bots: Any = None,
        seed_root: str | Path | None = None,
    ) -> None:
        self.assets = assets
        self.crews = crews
        self.chat = chat
        self.bots = bots
        self.library = Path(assets.library)
        self.seed_root = Path(seed_root) if seed_root else None
        self.sys_dir = self.library / "_sys"
        self.recipes_dir = self.library / RECIPE_DIR

    # ------------------------------------------------------------ 基础工具

    def _conn(self):
        return self.assets._conn()  # noqa: SLF001 - 同一个账本，不开第二套连接池

    def project_root(self, brand: str, product: str, name: str) -> Path:
        return self.library / FILM_DIR / _safe(brand) / _safe(product) / GENRE_DIR / _safe(name)

    def ensure_recipe(self, recipe_id: str = DEFAULT_RECIPE) -> dict[str, Any]:
        """配方落地：库根 `_sys/recipes/` 下没有就从随包那份铺一份过去。

        配方是"怎么拍"的唯一出处（常量块 + 阈值），所以它必须可改、可版本化，
        又不能躲在程序里——换个风格就是换一个 JSON，不触发发版。
        """
        rid = re.sub(r"[^A-Za-z0-9_.-]", "", str(recipe_id or DEFAULT_RECIPE)) or DEFAULT_RECIPE
        target = self.recipes_dir / f"{rid}.json"
        if not target.is_file():
            seed = None
            if self.seed_root is not None:
                seed = self.seed_root / "recipes" / f"{rid}.json"
            if seed is None or not seed.is_file():
                raise StudioError(f"配方 {rid} 不存在，随包种子里也没有")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(seed, target)
        data = _read_json(target, {})
        if not isinstance(data, dict) or not data.get("const_block"):
            raise StudioError(f"配方 {rid} 读不出来（缺少 const_block）")
        return data

    def recipe_path(self, recipe_id: str) -> Path:
        return self.recipes_dir / f"{recipe_id}.json"

    # ------------------------------------------------------------ 项目

    def _project_row(self, project_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "select * from drama_project where project_id = ?", (str(project_id),)
            ).fetchone()
        if row is None:
            raise StudioError(f"没有这个剧集：{project_id}")
        return dict(row)

    def _episode_row(self, episode_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "select * from drama_episode where episode_id = ?", (str(episode_id),)
            ).fetchone()
        if row is None:
            raise StudioError(f"没有这一集：{episode_id}")
        return dict(row)

    def _product_by_id(self, product_id: str) -> tuple[str, str, str, str]:
        """产品只从资产库里选：不新建，也不靠名字反推目录。

        为什么断掉手打：手打一个和磁盘目录差一个字的名字，资产库会新建一个空产品号、
        再建一套空目录，编导拿着这个空目录只看到零张图，产品样子全靠编。
        """
        pid = str(product_id or "").strip()
        if not pid:
            raise StudioError("先选一个产品：产品来自资产库，不在这里新建")
        rows = self.assets.products().get("rows") or []
        hit = next(
            (r for r in rows if str(r.get("product_id")) == pid and r.get("registered")),
            None,
        )
        if hit is None:
            raise StudioError(f"资产库里没有这个产品：{pid}")
        brand_name = str(hit.get("brand_name") or "").strip()
        product_name = str(hit.get("name") or "").strip()
        if not brand_name or not product_name:
            raise StudioError("这个产品缺品牌或名字，先回资产库补齐")
        return str(hit.get("brand_id") or ""), brand_name, pid, product_name

    def product_dir_of(self, brand_name: str, product_name: str) -> Path:
        """产品资产目录（里面是包装图、动作参考）。派单要把这个绝对路径给编导。"""
        return self.assets.product_dir(brand_name, product_name)

    def _crew_director(self, crew_id: str) -> dict[str, Any]:
        """从小组里找编导。编导是"唯一对外的人"，所以派单只发给它。"""
        if not crew_id or self.crews is None:
            return {}
        crew = self.crews.get(crew_id)
        if not crew:
            return {}
        for member in crew.get("members") or []:
            if str(member.get("key")) == "director":
                return member
        return {}

    def _crew_required(self, crew_id: str) -> tuple[str, str]:
        """剧集必须挂在一个有编导的小组上，返回 (crewId, 编导 bot id)。

        为什么强制：派单、返工、首帧放行全都发给编导；挂不上小组的剧集
        连一个动作都发不出去，建出来就是个死目录。
        """
        cid = str(crew_id or "").strip()
        if not cid:
            raise StudioError("先选一个生产小组：剧集不挂小组，派单没处派")
        if self.crews is None:
            raise StudioError("没有小组服务，建不了剧集")
        director = self._crew_director(cid)
        if not director or not director.get("botId"):
            raise StudioError(f"小组 {cid} 里没有编导工位，换个小组")
        return cid, str(director["botId"])

    def create_project(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise StudioError("剧名必填")
        crew_id, director_bot = self._crew_required(str(payload.get("crewId") or ""))
        brand_id, brand_name, product_id, product_name = self._product_by_id(
            str(payload.get("productId") or "")
        )
        recipe_id = str(payload.get("recipeId") or DEFAULT_RECIPE)
        recipe = self.ensure_recipe(recipe_id)
        crew_id, director_bot = self._crew_required(str(payload.get("crewId") or ""))
        root = self.project_root(brand_name, product_name, name)
        if (root / "project.json").is_file():
            raise StudioError(f"这个剧已经存在：{root}")
        project_id = f"prj-{uuid.uuid4().hex[:8]}"
        now = _now()
        synopsis = str(payload.get("synopsis") or "").strip()
        project = {
            "id": project_id,
            "name": name,
            "brand": brand_name,
            "brandId": brand_id,
            "product": product_name,
            "productId": product_id,
            "synopsis": synopsis,
            "crewId": crew_id,
            "directorBotId": director_bot,
            "genre": str(payload.get("genre") or "剧情"),
            "aspect": str(payload.get("aspect") or "9:16"),
            "fps": int(payload.get("fps") or 24),
            "style": str(payload.get("style") or recipe.get("style") or "写实"),
            "recipeId": recipe_id,
            "recipeVersion": int(recipe.get("version") or 1),
            "status": "draft",
            "rootDir": str(root),
            "episodes": [],
            "gates": {"G0": {}, "G1": {}, "G2": {}, "G3": {}},
            "hooks": str(payload.get("hook") or ""),
            "sellingPoints": str(payload.get("sellingPoints") or ""),
            "createdAt": now,
        }
        root.mkdir(parents=True, exist_ok=True)
        # 定妆图与音色是全剧共用的一份（跨集不重出），所以 cast\ 挂在剧名目录下，
        # 不是每集一份——cast.json 只记路径与指纹，文件在 cast\ 里。
        (root / "cast").mkdir(exist_ok=True)
        _write_json(root / "project.json", project)
        if not (root / "cast.json").is_file():
            _write_json(root / "cast.json", {"run": project_id, "chars": []})
        with self._conn() as conn:
            conn.execute(
                "insert into drama_project (project_id, name, brand_id, brand_name, product_id,"
                " product_name, crew_id, director_bot_id, synopsis, genre, aspect, fps, style,"
                " recipe_id, recipe_version, status, root_dir, created_at, updated_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project_id, name, brand_id, brand_name, product_id, product_name, crew_id,
                    director_bot, synopsis, project["genre"], project["aspect"], project["fps"],
                    project["style"], recipe_id, project["recipeVersion"], "draft", str(root),
                    now, now,
                ),
            )
        want_episodes = int(payload.get("episodes") or 1)
        for _ in range(max(1, min(want_episodes, 60))):
            self.create_episode(project_id, {})
        return self.project_detail(project_id)

    def bind_crew(self, project_id: str, crew_id: str) -> dict[str, Any]:
        """给已经建出来的剧补绑/换组：早期没强绑的存量剧靠这个救回来。"""
        row = self._project_row(project_id)
        cid, director_bot = self._crew_required(crew_id)
        root = Path(str(row["root_dir"]))
        project = _read_json(root / "project.json", {}) or {}
        project["crewId"] = cid
        project["directorBotId"] = director_bot
        _write_json(root / "project.json", project)
        with self._conn() as conn:
            conn.execute(
                "update drama_project set crew_id = ?, director_bot_id = ?, updated_at = ?"
                " where project_id = ?",
                (cid, director_bot, _now(), str(project_id)),
            )
            last = conn.execute(
                "select script_path from drama_episode where project_id = ?"
                " order by ep_no desc limit 1",
                (str(project_id),),
            ).fetchone()
        # 已经开出来的集要把落点写进新组的 CREW.md：编导换了组，得知道当前这集在哪。
        script_path = str((dict(last) if last else {}).get("script_path") or "")
        if script_path and self.crews is not None:
            try:
                self.crews.set_episode_root(cid, str(Path(script_path).parent))
            except Exception:  # noqa: BLE001 - 写不进 CREW.md 不该让补绑失败
                logger.warning("补绑后写当集落点失败 crew=%s", cid, exc_info=True)
        return self.project_detail(project_id)

    def _stray_files(self, root: Path) -> list[Path]:
        """"资源文件"= 骨架之外的任何文件。

        骨架只有三样：project.json、cast.json、以及还没写镜头的 epNN/script.json
        （立项时自动铺的空作业单）。定妆图、首帧、音轨、成片、写进了镜头的作业单
        都算资源——一旦有，就不许删剧集。
        """
        if not root.is_dir():
            return []
        out: list[Path] = []
        for path in sorted(root.rglob("*")):
            if path.is_dir():
                continue
            if path.parent == root and path.name in {"project.json", "cast.json"}:
                continue
            if path.parent.parent == root and path.name == "script.json":
                script = _read_json(path, {}) or {}
                if not script.get("shots"):
                    continue
            out.append(path)
        return out

    def delete_project(self, project_id: str) -> dict[str, Any]:
        """删剧集：目录里还有素材就不给删，让人先搬走再回来删。

        为什么不连带删：这个库是资产库，成片、定妆图、首帧都算资产，一次误点
        删掉的可能是跑了几小时的东西。所以只允许删"空壳"——除 project.json /
        cast.json 之外没有文件。想清空就先自己搬走，删的动作只处理空目录。
        """
        row = self._project_row(project_id)
        root = Path(str(row["root_dir"]))
        strays = self._stray_files(root)
        if strays:
            sample = "、".join(str(p.relative_to(root)) for p in strays[:5])
            more = "" if len(strays) <= 5 else f" 等 {len(strays)} 处"
            raise StudioError(f"目录里还有文件，先搬走再删：{sample}{more}")
        with self._conn() as conn:
            conn.execute("delete from drama_episode where project_id = ?", (str(project_id),))
            conn.execute("delete from drama_project where project_id = ?", (str(project_id),))
        shutil.rmtree(root, ignore_errors=True)
        return {"ok": True, "projectId": str(project_id), "removedDir": str(root)}

    def list_projects(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "select * from drama_project order by created_at desc"
            ).fetchall()]
            counts = {
                str(r["project_id"]): dict(r)
                for r in conn.execute(
                    "select project_id, count(*) as n,"
                    " sum(case when status='locked' then 1 else 0 end) as locked"
                    " from drama_episode group by project_id"
                ).fetchall()
            }
        out = []
        for row in rows:
            stat = counts.get(str(row["project_id"])) or {}
            out.append({
                "id": row["project_id"],
                "name": row["name"],
                "brand": row["brand_name"],
                "product": row["product_name"],
                "aspect": row["aspect"],
                "style": row["style"],
                "status": row["status"],
                "rootDir": row["root_dir"],
                "recipeId": row["recipe_id"],
                "recipeVersion": row["recipe_version"],
                "episodes": int(stat.get("n") or 0),
                "lockedEpisodes": int(stat.get("locked") or 0),
                "createdAt": row["created_at"],
            })
        return out

    def project_detail(self, project_id: str) -> dict[str, Any]:
        row = self._project_row(project_id)
        root = Path(row["root_dir"])
        project = _read_json(root / "project.json", {}) or {}
        with self._conn() as conn:
            eps = [dict(r) for r in conn.execute(
                "select * from drama_episode where project_id = ? order by ep_no",
                (str(project_id),),
            ).fetchall()]
        recipe = _read_json(self.recipe_path(str(row["recipe_id"])), {})
        crew = self.crews.get(row["crew_id"]) if (self.crews and row["crew_id"]) else None
        director = self._crew_director(str(row["crew_id"]))
        return {
            "project": {
                **project,
                "id": row["project_id"],
                "name": row["name"],
                "rootDir": str(root),
                "brand": row["brand_name"],
                "product": row["product_name"],
                "aspect": row["aspect"],
                "fps": row["fps"],
                "style": row["style"],
                "recipeId": row["recipe_id"],
                "recipeVersion": row["recipe_version"],
                "crewId": row["crew_id"],
                "directorBotId": row["director_bot_id"],
                "gates": (project or {}).get("gates") or {},
                "exists": (root / "project.json").is_file(),
            },
            "episodes": [self._episode_public(e, project) for e in eps],
            "recipe": {
                "id": row["recipe_id"],
                "version": row["recipe_version"],
                "path": str(self.recipe_path(str(row["recipe_id"]))),
                "thresholds": (recipe or {}).get("thresholds") or {},
                "creditCeiling": (recipe or {}).get("credit_ceiling"),
            },
            "crew": {
                "id": row["crew_id"],
                "name": (crew or {}).get("name") or "",
                "members": (crew or {}).get("members") or [],
                "warnings": (crew or {}).get("warnings") or [],
                "director": director,
            },
            "stages": [{"key": key, "label": label} for key, label in STAGES],
        }

    # ------------------------------------------------------------ 集

    def _episode_public(self, row: Mapping[str, Any], project: Mapping[str, Any]) -> dict[str, Any]:
        ep_no = int(row.get("ep_no") or 0)
        ep_id = str(row.get("episode_id") or "")
        root = Path(str(row.get("script_path") or "")).parent if row.get("script_path") else Path()
        return {
            "id": ep_id,
            "projectId": row.get("project_id"),
            "ep": ep_no,
            "label": f"ep{ep_no:02d}",
            "title": row.get("title") or f"第 {ep_no} 集",
            "status": row.get("status") or "draft",
            "stageLabel": STAGE_LABELS.get(str(row.get("status") or ""), ""),
            "targetDurationS": row.get("target_duration_s"),
            "scriptPath": row.get("script_path") or "",
            "dir": str(root) if str(root) not in ("", ".") else "",
            "finalAssetId": row.get("final_asset_id") or "",
            "lockedAt": row.get("locked_at") or "",
            "firstframeReleased": bool((project.get("episodes") or {}).get(ep_id, {}).get("firstframeReleased")) if isinstance(project.get("episodes"), dict) else False,
        }

    def _ep_dir(self, project_row: Mapping[str, Any], ep_no: int) -> Path:
        return Path(str(project_row["root_dir"])) / f"ep{int(ep_no):02d}"

    def create_episode(self, project_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        row = self._project_row(project_id)
        with self._conn() as conn:
            last = conn.execute(
                "select max(ep_no) as n from drama_episode where project_id = ?", (str(project_id),)
            ).fetchone()
        ep_no = int((last or {})["n"] or 0) + 1 if last and last["n"] else 1
        ep_dir = self._ep_dir(row, ep_no)
        for sub in ("firstframe", "attempts", "media", "sub", "asr"):
            (ep_dir / sub).mkdir(parents=True, exist_ok=True)
        script_path = ep_dir / "script.json"
        if not script_path.is_file():
            _write_json(script_path, {
                "run": f"{project_id}-ep{ep_no:02d}",
                "title": str(payload.get("title") or f"第 {ep_no} 集"),
                "global": {
                    "aspect": row["aspect"],
                    "fps": row["fps"],
                    "target_duration_s": int(payload.get("targetDurationS") or 60),
                    "platform": str(payload.get("platform") or ""),
                    "style": row["style"],
                    "products": [],
                    "cast": [],
                    "recipe_id": row["recipe_id"],
                },
                "scenes": [],
                "shots": [],
                "assets_needed": [],
                "acceptance": {
                    "character_consistency": True,
                    "audio_source": "self_play",
                    "subtitle_burn": True,
                },
                "degrade": {},
                "locked_at": "",
            })
        episode_id = f"ep-{uuid.uuid4().hex[:8]}"
        now = _now()
        with self._conn() as conn:
            conn.execute(
                "insert into drama_episode (episode_id, project_id, ep_no, title, status,"
                " target_duration_s, script_path, final_asset_id, locked_at, created_at, updated_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    episode_id, str(project_id), ep_no,
                    str(payload.get("title") or f"第 {ep_no} 集"),
                    "draft", int(payload.get("targetDurationS") or 60), str(script_path),
                    "", "", now, now,
                ),
            )
        self._sync_project_episodes(project_id)
        # 当集落点写进 CREW.md：编导每轮只带 12 条历史，记不住"上一集在哪"，
        # 所以每开一集就把这一段重写成当前这一集的绝对路径。
        if row["crew_id"] and self.crews is not None:
            try:
                self.crews.set_episode_root(str(row["crew_id"]), str(ep_dir))
            except Exception:  # noqa: BLE001 - 写不进 CREW.md 不该让建集失败
                logger.warning("写当集落点失败 crew=%s", row["crew_id"], exc_info=True)
        return self._episode_public(self._episode_row(episode_id), _read_json(
            Path(str(row["root_dir"])) / "project.json", {}
        ))

    def _sync_project_episodes(self, project_id: str) -> dict[str, Any]:
        row = self._project_row(project_id)
        root = Path(str(row["root_dir"]))
        data = _read_json(root / "project.json", {}) or {}
        with self._conn() as conn:
            eps = [dict(r) for r in conn.execute(
                "select * from drama_episode where project_id = ? order by ep_no",
                (str(project_id),),
            ).fetchall()]
        marks = data.get("episodes")
        if not isinstance(marks, dict):
            marks = {}
        data["episodes"] = marks
        data["episodeList"] = [
            {
                "id": str(e["episode_id"]),
                "ep": int(e["ep_no"]),
                "label": f"ep{int(e['ep_no']):02d}",
                "title": e.get("title") or "",
                "status": e.get("status") or "draft",
            }
            for e in eps
        ]
        _write_json(root / "project.json", data)
        return data

    def set_episode_stage(self, episode_id: str, stage: str, *, note: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "update drama_episode set status = ?, updated_at = ? where episode_id = ?",
                (str(stage), _now(), str(episode_id)),
            )
        row = self._episode_row(episode_id)
        project_row = self._project_row(str(row["project_id"]))
        data = _read_json(Path(str(project_row["root_dir"])) / "project.json", {}) or {}
        stages = data.get("stageLog")
        if not isinstance(stages, dict):
            stages = {}
        stages[str(episode_id)] = {"stage": str(stage), "at": _now(), "note": str(note or "")}
        data["stageLog"] = stages
        _write_json(Path(str(project_row["root_dir"])) / "project.json", data)

    # ------------------------------------------------------------ 剧本

    def _ep_dir_of(self, episode_id: str) -> tuple[Path, dict[str, Any]]:
        row = self._episode_row(episode_id)
        return Path(str(row["script_path"])).parent, row

    def story_path(self, episode_id: str) -> Path:
        ep_dir, _row = self._ep_dir_of(episode_id)
        return ep_dir / STORY_NAME

    def _parse_story(self, text: str) -> dict[str, Any]:
        """把 story.md 解析成「几场、几秒、几句台词、第一句是什么」。"""
        scenes: list[dict[str, Any]] = []
        lines: list[dict[str, Any]] = []
        marks: list[dict[str, Any]] = []   # 产品露出点：只用于显示，不参与 G0
        cur: dict[str, Any] | None = None
        for raw in str(text or "").splitlines():
            s = raw.strip()
            if not s:
                continue
            hit = _SCENE_RE.match(s)
            if hit:
                cur = {
                    "no": int(hit.group(1)),
                    "title": re.sub(r"\*+", "", hit.group(2)).strip(" ·　"),
                    "sec": int(hit.group(3)),
                    "lines": 0,
                }
                scenes.append(cur)
                continue
            if "【产品】" in s and cur is not None:
                marks.append({"scene": cur["no"], "title": cur["title"]})
            if s.startswith("（") or s.startswith("("):
                continue  # 动作行 / 无台词提示
            m = _LINE_RE.match(s)
            if not m or cur is None:
                continue
            body = m.group(2).strip()
            if not body or set(body) <= set("…."):
                continue
            lines.append({"scene": cur["no"], "speaker": m.group(1), "text": body})
            cur["lines"] += 1
        head = lines[0] if lines else None
        return {
            "scenes": scenes,
            "lineCount": len(lines),
            "totalSec": sum(sc["sec"] for sc in scenes),
            "firstLine": head,
            "hookChars": len(_squash(head["text"])) if head else 0,
            "productMarks": marks,
        }

    def _check_story(self, parsed: Mapping[str, Any], target_sec: int) -> dict[str, Any]:
        """G0 的三条硬条件。少一条就不让锁，理由逐条说清。"""
        problems: list[str] = []
        scenes = parsed.get("scenes") or []
        if not scenes:
            problems.append("还没有场次（场标题行要写成「S1 场景·时间（约 12 秒）」）")
        if int(parsed.get("lineCount") or 0) <= 0:
            problems.append("没有台词：通篇只有画面提示，锁不了")
        need = int(float(target_sec or 60) * 0.9)
        total = int(parsed.get("totalSec") or 0)
        if scenes and total < need:
            problems.append(f"时长不够：当前 {total} 秒，至少要 {need} 秒（目标的 90%）")
        head = parsed.get("firstLine")
        if head:
            if int(head.get("scene") or 0) != 1:
                problems.append(f"钩子不在开场：第一句台词在第 {head['scene']} 场，要挪进 S1")
            chars = int(parsed.get("hookChars") or 0)
            if chars > HOOK_MAX_CHARS:
                problems.append(f"第一句 {chars} 字，3 秒念不完（上限 {HOOK_MAX_CHARS} 字）")
        return {"ok": not problems, "problems": problems, "needSec": need}

    def read_story(self, episode_id: str) -> dict[str, Any]:
        row = self._episode_row(episode_id)
        ep_dir = Path(str(row["script_path"])).parent
        path = ep_dir / STORY_NAME
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        target = int(row.get("target_duration_s") or 60)
        project_row = self._project_row(str(row["project_id"]))
        gates = self._project_gates(project_row)
        parsed = self._parse_story(text)
        return {
            "episodeId": episode_id,
            "path": str(path),
            "exists": path.is_file(),
            "text": text,
            "targetDurationS": target,
            "locked": bool((gates.get("G0") or {}).get(str(episode_id))),
            "meta": parsed,
            "check": self._check_story(parsed, target),
        }

    def save_story(self, episode_id: str, text: str) -> dict[str, Any]:
        """人直接改字。剧本一变，G0 就作废——人得重新看一眼。"""
        path = self.story_path(episode_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(text or ""), encoding="utf-8")
        project_row = self._project_row(str(self._episode_row(episode_id)["project_id"]))
        root = Path(str(project_row["root_dir"]))
        data = _read_json(root / "project.json", {}) or {}
        gates = data.get("gates") if isinstance(data.get("gates"), dict) else {}
        g0 = gates.get("G0") if isinstance(gates.get("G0"), dict) else {}
        if str(episode_id) in g0:
            g0.pop(str(episode_id), None)
            gates["G0"] = g0
            data["gates"] = gates
            _write_json(root / "project.json", data)
        return self.read_story(episode_id)

    def _scene_block(self, text: str, scene: str) -> str:
        hit = re.search(r"(\d+)", str(scene or ""))
        if not hit:
            return ""
        want = int(hit.group(1))
        out: list[str] = []
        cur: int | None = None
        for raw in str(text or "").splitlines():
            m = _SCENE_RE.match(raw.strip())
            if m:
                cur = int(m.group(1))
            if cur == want:
                out.append(raw)
            elif out:
                break
        return "\n".join(out).strip()

    def dispatch_story(self, episode_id: str, *, scene: str = "", note: str = "") -> dict[str, Any]:
        """派编导写剧本；给了 scene 就只重写这一场，其余一字不动。"""
        row = self._episode_row(episode_id)
        project_row = self._project_row(str(row["project_id"]))
        if not project_row["director_bot_id"]:
            raise StudioError("这个剧没绑编导：先给它绑一个 drama7 小组")
        ep_dir = Path(str(row["script_path"])).parent
        parts: list[str] = []
        scene = str(scene or "").strip()
        if scene:
            path = ep_dir / STORY_NAME
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            block = self._scene_block(text, scene)
            if not block:
                raise StudioError(f"剧本里找不到 {scene} 这一场")
            parts += [f"只重写 {scene} 这一场，其他场一字不动，出 2–3 版供主人挑：", "", block, ""]
        if note:
            parts.append(str(note).strip())
        body = self._dispatch_body(ep_dir=ep_dir, stage="story", extra="\n".join(parts))
        started = self._say(str(project_row["director_bot_id"]), body)
        self.set_episode_stage(episode_id, "story", note=note)
        return {"ok": True, "started": started, "scene": scene, "body": body}

    # ------------------------------------------------------------ 派单

    def _dispatch_body(self, *, ep_dir: Path, stage: str, extra: str = "") -> str:
        """派单正文：**第一行必须是落点绝对路径**。

        CLI 工位每轮都是新进程、只带 12 条历史，唯一每轮重新注入的通道就是正文，
        所以路径写在这里，不指望它去翻 CREW.md。
        剧情概要也写在这里：只带落点等于让编导空转，它只会回头问主人要剧本。
        """
        project = _read_json(ep_dir.parent / "project.json", {}) or {}
        recipe_id = str((project or {}).get("recipeId") or DEFAULT_RECIPE)
        lines = [
            f"{ep_dir}",
            "",
            f"【创作台·{STAGE_LABELS.get(stage, stage)}】",
            STAGE_BRIEF.get(stage, ""),
            "",
            f"落点：{ep_dir}",
            f"剧本：{ep_dir / STORY_NAME}",
            f"作业单：{ep_dir / 'script.json'}",
            f"角色卡：{ep_dir.parent / 'cast.json'}",
            f"配方：{self.recipe_path(recipe_id)}",
        ]
        brand_name = str((project or {}).get("brand") or "").strip()
        product_name = str((project or {}).get("product") or "").strip()
        if brand_name and product_name:
            # 产品样子只有这一处来源：编导每轮都是新进程，路径必须写进正文。
            lines += [
                "",
                f"产品：{brand_name} · {product_name}",
                f"产品资产：{self.product_dir_of(brand_name, product_name)}",
            ]
        synopsis = str((project or {}).get("synopsis") or "").strip()
        if synopsis:
            lines += ["", f"本剧剧情概要：{synopsis}"]
        hooks = str((project or {}).get("hooks") or "").strip()
        if hooks:
            lines.append(f"已定的钩子：{hooks}")
        if extra:
            lines += ["", extra]
        return "\n".join(lines)

    def dispatch(self, episode_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        stage = str(payload.get("stage") or "").strip()
        if stage not in STAGE_KEYS:
            raise StudioError(f"stage 只能是 {'/'.join(STAGE_KEYS)}")
        row = self._episode_row(episode_id)
        project_row = self._project_row(str(row["project_id"]))
        if not project_row["director_bot_id"]:
            raise StudioError("这个剧没绑编导：先给它绑一个 drama7 小组")
        ep_dir = Path(str(row["script_path"])).parent
        body = self._dispatch_body(
            ep_dir=ep_dir, stage=stage, extra=str(payload.get("note") or "").strip()
        )
        started = self._say(str(project_row["director_bot_id"]), body)
        self.set_episode_stage(episode_id, stage, note=str(payload.get("note") or ""))
        return {"ok": True, "stage": stage, "started": started, "body": body}

    def _say(self, bot_id: str, message: str) -> bool:
        """让某个 Bot 开一轮。编导忙就如实回报，不排队、不顶掉它正在跑的那轮。"""
        if self.chat is None:
            raise StudioError("对话服务没装，派不出去")
        bot = (self.bots.get(bot_id) if self.bots is not None else None) or {}
        cli_id = str(bot.get("cliId") or "")
        if not cli_id:
            raise StudioError(f"{bot.get('name') or bot_id} 还没绑 CLI，派不出去")
        try:
            self.chat.start(bot_id=bot_id, cli_id=cli_id, message=message, origin="studio")
        except Exception as exc:  # noqa: BLE001 - BotBusy 之类，原话回给人
            raise StudioError(f"派不出去：{exc}") from exc
        return True

    # ---------- 扫盘投影与卡片回写（新形态：不查库、不硬拦） ----------

    def scan(self, bot_id: str = "") -> dict[str, Any]:
        """扫库根找出所有剧，给对话上的浮层用。

        新形态下编导自己建目录、不插库，所以列表只能从盘上读：见到 ``project.json``
        就是一个剧。``project.json`` 里写了 ``bot_id`` 的按 bot 过滤；没写的老剧照列，
        免得看不见。
        """
        root = self.library / FILM_DIR
        rows: list[dict[str, Any]] = []
        if root.is_dir():
            for preset in sorted(root.glob(f"*/*/{GENRE_DIR}/*/project.json")):
                meta = _read_json(preset, None)
                if not isinstance(meta, dict):
                    continue
                owner = str(meta.get("bot_id") or "")
                if bot_id and owner and owner != bot_id:
                    continue
                proj = preset.parent
                rows.append({
                    "name": str(meta.get("run") or proj.name),
                    "dir": str(proj),
                    "brand": str(meta.get("brand") or ""),
                    "product": str(meta.get("product") or ""),
                    "master": str(meta.get("product_master") or ""),
                    "target": meta.get("target_duration_s") or 0,
                    "botId": owner,
                    "episodes": [self._scan_episode(d, proj) for d in _ep_dirs(proj)],
                })
        return {"ok": True, "library": str(self.library), "projects": rows}

    def _scan_episode(self, ep: Path, proj: Path) -> dict[str, Any]:
        """一集的节点投影：每一步有没有产物、闸门过没过。只看文件，不猜。"""
        state = _read_json(ep / "state.json", {}) or {}
        if not isinstance(state, dict):
            state = {}
        gates = state.get("gates") if isinstance(state.get("gates"), dict) else {}
        cast = _read_json(proj / "cast.json", {}) or {}
        chars = cast.get("chars") if isinstance(cast, dict) else None
        cast_total = len(chars) if isinstance(chars, list) else 0
        script = _read_json(ep / "script.json", {}) or {}
        shots = script.get("shots") if isinstance(script, dict) else None
        total = len(shots) if isinstance(shots, list) else 0

        def _files(sub: str, pattern: str) -> list[str]:
            d = ep / sub
            if not d.is_dir():
                return []
            return sorted(p.name for p in d.glob(pattern) if p.is_file())

        ff = _files("firstframe", "*.png")
        media = _files("media", "*.mp4")
        subs = _files("sub", "*.srt")
        has_story = (ep / "story.md").is_file()
        has_script = (ep / "script.json").is_file()
        has_cast = (proj / "cast.json").is_file()
        has_manifest = (ep / "manifest.json").is_file()
        # 成片就是 ep 根那份 video.mp4（剪辑 worker 的产物，见 SKILL 第五节的阶段表）
        video = [p.name for p in sorted(ep.glob("*.mp4")) if p.is_file()]
        def _rel(p: str) -> str:
            """产物路径统一成相对库根，前端拼 URL 用；出不了库就原样回去。"""
            if not p:
                return ""
            try:
                return str(Path(p).resolve().relative_to(Path(self.library).resolve()))
            except Exception:
                return str(p)

        # 分镜和定妆在弹窗里要给「镜头」「角色」本身，不是一份 JSON 原文
        shots_brief: list[dict[str, Any]] = []
        if isinstance(shots, list):
            for s in shots:
                if not isinstance(s, dict):
                    continue
                vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
                shots_brief.append({
                    "id": str(s.get("id") or ""),
                    "scene": str(s.get("scene_id") or ""),
                    "dur": s.get("dur_s") or 0,
                    "chars": [str(c) for c in (s.get("chars") or []) if str(c).strip()],
                    "size": str(vis.get("size") or ""),
                    "camera": str(vis.get("camera") or ""),
                    "line": str(s.get("line") or ""),
                })
        chars_brief: list[dict[str, Any]] = []
        if isinstance(chars, list):
            for c in chars:
                if not isinstance(c, dict):
                    continue
                chars_brief.append({
                    "id": str(c.get("id") or c.get("name") or ""),
                    "name": str(c.get("name") or c.get("id") or ""),
                    "look": str(c.get("look") or ""),
                    "image": _rel(str(c.get("image") or "")),
                    "locked": bool(c.get("locked")),
                })

        nodes = [
            {"key": "story", "name": "剧本", "count": 1 if has_story else 0, "total": 1,
             "files": ["story.md"] if has_story else []},
            {"key": "script", "name": "分镜", "count": total, "total": total,
             "files": ["script.json"] if has_script else [], "shots": shots_brief},
            {"key": "casting", "name": "定妆", "count": cast_total, "total": cast_total,
             "files": ["cast.json"] if has_cast else [], "chars": chars_brief},
            {"key": "firstframe", "name": "首帧", "count": len(ff), "total": total, "files": ff[:12]},
            {"key": "visual", "name": "画面", "count": len(media), "total": total, "files": media[:12]},
            {"key": "subtitle", "name": "字幕", "count": len(subs), "total": total, "files": subs[:12]},
            {"key": "editor", "name": "合成", "count": 1 if has_manifest else 0, "total": 1,
             "files": ["manifest.json"] if has_manifest else []},
            {"key": "final", "name": "成片", "count": 1 if video else 0, "total": 1, "files": video[:4]},
        ]
        return {
            "name": ep.name,
            "dir": str(ep),
            "stage": str(state.get("stage") or ""),
            "gates": gates,
            "nodes": nodes,
            "shots": total,
            "updatedAt": str(state.get("updated_at") or ""),
        }

    # ---- 产物文件：文字回内容，图片/视频回原始字节（视频要能拖，所以带 Range） ----

    IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
    VIDEO_EXT = (".mp4", ".mov", ".webm", ".m4v")

    def resolve_file(self, rel: str) -> Path:
        """把产物路径认下来：相对库根或绝对路径都行，但不许出库（防越界读盘）。"""
        text = str(rel or "").strip()
        if not text:
            raise StudioError("要带文件路径")
        raw = Path(text)
        path = (raw if raw.is_absolute() else self.library / text).resolve()
        root = self.library.resolve()
        if path != root and root not in path.parents:
            raise StudioError("这个路径不在资产库里")
        if not path.is_file():
            raise StudioError(f"文件不在了：{path.name}")
        return path

    def file_kind(self, path: Path) -> str:
        ext = path.suffix.lower()
        if ext in self.IMAGE_EXT:
            return "image"
        if ext in self.VIDEO_EXT:
            return "video"
        return "text"

    def read_text_file(self, path: Path, limit: int = 20000) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")[:limit]
        except OSError as exc:
            raise StudioError(f"读不了：{exc}") from exc

    def apply_card(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """卡片点完做两件事：把闸门状态写进 ``state.json``，再给编导回一句话。

        后端**不复核硬条件**——闸门是编导的自检清单，人点了就算过。这是 2027-01-02
        定下来的口径，别在这儿加校验。
        """
        dir_text = str(payload.get("dir") or "").strip()
        gate = str(payload.get("gate") or "").strip().upper()
        action = str(payload.get("action") or "pass").strip()
        reason = str(payload.get("reason") or "").strip()
        if not dir_text:
            raise StudioError("卡片要带这一集的目录")
        ep = Path(dir_text)
        if not ep.is_dir():
            raise StudioError(f"找不到这一集：{dir_text}")
        if gate not in ("G0", "G1", "G2", "G3"):
            raise StudioError(f"不认识的闸门：{gate}")
        if action not in ("pass", "reject"):
            raise StudioError(f"不认识的动作：{action}")

        path = ep / "state.json"
        state = _read_json(path, {}) or {}
        if not isinstance(state, dict):
            state = {}
        gates = state.get("gates")
        if not isinstance(gates, dict):
            gates = {}
        stamp = _now()
        if action == "pass":
            gates[gate] = {"by": "human", "at": stamp}
        else:
            gates[gate] = {"by": "human", "at": stamp, "rejected": True, "reason": reason}
        state["gates"] = gates
        state["updated_at"] = stamp
        _write_json(path, state)

        proj = _read_json(ep.parent / "project.json", {}) or {}
        bot_id = str(proj.get("bot_id") or "") if isinstance(proj, dict) else ""
        notified = False
        if bot_id and self.chat is not None:
            text = f"〔闸门〕{'通过' if action == 'pass' else '打回'} {gate}"
            if reason:
                text += f"：{reason}"
            text += f"。这一集的目录：{ep}"
            try:
                notified = self._say(bot_id, text)
            except StudioError:
                notified = False
        return {"ok": True, "gate": gate, "action": action, "gates": gates,
                "notified": notified, "dir": str(ep)}

    def rework(self, shot_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        episode_id = str(payload.get("episodeId") or "")
        if not episode_id:
            raise StudioError("返工要带 episodeId")
        row = self._episode_row(episode_id)
        project_row = self._project_row(str(row["project_id"]))
        if not project_row["director_bot_id"]:
            raise StudioError("这个剧没绑编导，返工派不出去")
        ep_dir = Path(str(row["script_path"])).parent
        stage = str(payload.get("stage") or "visual")
        note = str(payload.get("note") or "").strip() or "未填问题描述"
        body = "\n".join([
            f"{ep_dir}",
            "",
            f"【创作台·返工 {shot_id}】",
            f"只重做这一条镜头，别整集重跑：{shot_id}。",
            f"打回的环节：{STAGE_LABELS.get(stage, stage)}。问题：{note}",
            "按配方 fail_map 的做法改一个字段再跑（别『再抽一次看看』），改了什么要在回信里写清。",
            "",
            f"作业单：{ep_dir / 'script.json'}",
            f"该镜素材目录：{ep_dir}",
        ])
        self._say(str(project_row["director_bot_id"]), body)
        self._bump_attempt(ep_dir, shot_id, {"kind": "rework", "note": note, "stage": stage})
        return {"ok": True, "shot": shot_id}

    def _attempts_path(self, ep_dir: Path, shot_id: str) -> Path:
        return ep_dir / "attempts" / f"{shot_id}.json"

    def _read_attempts(self, ep_dir: Path, shot_id: str) -> dict[str, Any]:
        data = _read_json(self._attempts_path(ep_dir, shot_id), {}) or {}
        if not isinstance(data, dict):
            data = {}
        if not isinstance(data.get("attempts"), list):
            data = {"shot": shot_id, "attempts": []}
        return data

    def _bump_attempt(self, ep_dir: Path, shot_id: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        data = self._read_attempts(ep_dir, shot_id)
        n = len(data["attempts"]) + 1
        row = {"attempt": n, "at": _now(), **{k: v for k, v in entry.items() if k != "attempt"}}
        data["shot"] = shot_id
        data["attempts"].append(row)
        data["count"] = n
        data["last"] = row
        _write_json(self._attempts_path(ep_dir, shot_id), data)
        return data

    def add_attempt(self, shot_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """人工放行第 3 次：必须填理由。这里是唯一的"继续抽"入口。"""
        episode_id = str(payload.get("episodeId") or "")
        if not episode_id:
            raise StudioError("继续抽要带 episodeId")
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise StudioError("继续抽必须填理由")
        row = self._episode_row(episode_id)
        ep_dir = Path(str(row["script_path"])).parent
        data = self._bump_attempt(ep_dir, shot_id, {
            "kind": "manual_retry",
            "reason": reason,
            "field": str(payload.get("field") or ""),
            "by": "human",
        })
        return {"ok": True, "shot": shot_id, "count": data["count"]}

    def release_firstframe(self, episode_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """首批 3 镜放行：人过一眼配方可用，才让其余镜头批量跑。"""
        row = self._episode_row(episode_id)
        project_row = self._project_row(str(row["project_id"]))
        root = Path(str(project_row["root_dir"]))
        data = _read_json(root / "project.json", {}) or {}
        marks = data.get("episodes") if isinstance(data.get("episodes"), dict) else {}
        marks[str(episode_id)] = {**(marks.get(str(episode_id)) or {}),
                                  "firstframeReleased": True,
                                  "firstframeReleasedAt": _now(),
                                  "firstframeReview": str(payload.get("note") or "")}
        data["episodes"] = marks
        _write_json(root / "project.json", data)
        started = False
        if project_row["director_bot_id"]:
            ep_dir = Path(str(row["script_path"])).parent
            self._say(
                str(project_row["director_bot_id"]),
                self._dispatch_body(
                    ep_dir=ep_dir, stage="firstframe",
                    extra="首批 3 镜已由主人确认放行：继续出完本集其余镜头；出完接着按流程派画面工位。",
                ),
            )
            started = True
        self.set_episode_stage(episode_id, "firstframe")
        return {"ok": True, "released": True, "started": started}

    # ------------------------------------------------------------ 板

    def _shots_of(self, ep_dir: Path) -> list[dict[str, Any]]:
        script = _read_json(ep_dir / "script.json", {}) or {}
        shots = script.get("shots")
        return [s for s in shots if isinstance(s, dict)] if isinstance(shots, list) else []

    def board(self, episode_id: str) -> dict[str, Any]:
        row = self._episode_row(episode_id)
        project_row = self._project_row(str(row["project_id"]))
        ep_dir = Path(str(row["script_path"])).parent
        script = _read_json(ep_dir / "script.json", {}) or {}
        cast = _read_json(Path(str(project_row["root_dir"])) / "cast.json", {}) or {}
        shots_out: list[dict[str, Any]] = []
        for shot in self._shots_of(ep_dir):
            sid = str(shot.get("id") or "")
            ff_dir = ep_dir / "firstframe"
            frames = sorted(p.name for p in ff_dir.glob(f"{sid}*.png")) if ff_dir.is_dir() else []
            media = ep_dir / "media" / f"{sid}.mp4"
            attempts = self._read_attempts(ep_dir, sid)
            last = attempts.get("last") or {}
            shots_out.append({
                "id": sid,
                "scene": shot.get("scene_id") or "",
                "durS": shot.get("dur_s"),
                "speaker": shot.get("speaker") or "none",
                "line": shot.get("line") or "",
                "chars": shot.get("chars") or [],
                "visual": shot.get("visual") or {},
                "firstframe": {
                    "count": len(frames),
                    "files": frames[:6],
                },
                "media": {
                    "exists": media.is_file(),
                    "bytes": media.stat().st_size if media.is_file() else 0,
                },
                "subtitle": (ep_dir / "sub" / f"{sid}.srt").is_file(),
                "attempts": attempts.get("count") or 0,
                "lastFail": last.get("fail_class") or "",
                "lastResult": last.get("result") or "",
            })
        gate_state = (self._project_gates(project_row) or {})
        recipe = _read_json(self.recipe_path(str(project_row["recipe_id"])), {}) or {}
        return {
            "episode": self._episode_public(row, _read_json(Path(str(project_row["root_dir"])) / "project.json", {})),
            "project": {
                "id": project_row["project_id"],
                "name": project_row["name"],
                "brand": project_row["brand_name"],
                "product": project_row["product_name"],
                "aspect": project_row["aspect"],
                "style": project_row["style"],
                "recipeId": project_row["recipe_id"],
                "rootDir": project_row["root_dir"],
                "directorBotId": project_row["director_bot_id"],
                "crewId": project_row["crew_id"],
            },
            "script": {
                "path": str(ep_dir / "script.json"),
                "lockedAt": script.get("locked_at") or "",
                "title": script.get("title") or "",
                "global": script.get("global") or {},
                "shotCount": len(shots_out),
            },
            "cast": {
                "path": str(Path(str(project_row["root_dir"])) / "cast.json"),
                "chars": cast.get("chars") or [],
                "locked": all(bool(c.get("locked")) for c in (cast.get("chars") or [])) and bool(cast.get("chars")),
            },
            "shots": shots_out,
            "gates": gate_state,
            # 配方随板下发一段：界面上要能把"这一镜拼出来的 prompt 长什么样"原样给人看，
            # 常量块不从后端再取一次就别处拿不到了（人只在闸门上看结果，不手写提示词）。
            "recipe": {
                "id": str(project_row["recipe_id"]),
                "version": project_row["recipe_version"],
                "path": str(self.recipe_path(str(project_row["recipe_id"]))),
                "constBlock": recipe.get("const_block") or "",
                "constBlockNoVo": recipe.get("const_block_no_vo") or "",
                "imageConst": recipe.get("image_const") or "",
                "negative": recipe.get("negative") or "",
                "creditCeiling": recipe.get("credit_ceiling"),
                "thresholds": recipe.get("thresholds") or {},
                "failMap": recipe.get("fail_map") or {},
            },
            "stages": [{"key": key, "label": label} for key, label in STAGES],
            "files": {
                "video": (ep_dir / "video.mp4").is_file(),
                "cover": (ep_dir / "cover.jpg").is_file(),
                "manifest": (ep_dir / "manifest.json").is_file(),
                "diff": (ep_dir / "asr" / "diff.md").is_file(),
            },
            "dir": str(ep_dir),
        }

    def _project_gates(self, project_row: Mapping[str, Any]) -> dict[str, Any]:
        data = _read_json(Path(str(project_row["root_dir"])) / "project.json", {}) or {}
        gates = data.get("gates")
        return gates if isinstance(gates, dict) else {}

    # ------------------------------------------------------------ 闸门

    def gate(self, gate: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        key = str(gate or "").upper().strip()
        if key in ("0", "STORY"):
            key = "G0"
        if key not in ("G0", "G1", "G2", "G3"):
            raise StudioError("闸门只有 G0 / G1 / G2 / G3")
        episode_id = str(payload.get("episodeId") or "")
        project_id = str(payload.get("projectId") or "")
        if not project_id and episode_id:
            project_id = str(self._episode_row(episode_id)["project_id"])
        if not project_id:
            raise StudioError("要带 projectId（或 episodeId）")
        project_row = self._project_row(project_id)
        root = Path(str(project_row["root_dir"]))
        data = _read_json(root / "project.json", {}) or {}
        gates = data.get("gates") if isinstance(data.get("gates"), dict) else {}
        note = str(payload.get("note") or "")

        if key == "G0":
            if not episode_id:
                raise StudioError("G0 要指明是哪一集")
            row = self._episode_row(episode_id)
            ep_dir = Path(str(row["script_path"])).parent
            path = ep_dir / STORY_NAME
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            target = int(row.get("target_duration_s") or 60)
            parsed = self._parse_story(text)
            check = self._check_story(parsed, target)
            if not check["ok"]:
                raise StudioError("剧本还不能锁：" + "；".join(check["problems"]))
            gates.setdefault("G0", {})[str(episode_id)] = {
                "at": _now(),
                "note": note,
                "scenes": len(parsed["scenes"]),
                "sec": parsed["totalSec"],
                "lines": parsed["lineCount"],
            }
            detail = {
                "episodeId": episode_id,
                "scenes": len(parsed["scenes"]),
                "sec": parsed["totalSec"],
                "lines": parsed["lineCount"],
                "path": str(path),
            }
        elif key == "G1":
            if not episode_id:
                raise StudioError("G1 要指明是哪一集")
            row = self._episode_row(episode_id)
            script_path = Path(str(row["script_path"]))
            script = _read_json(script_path, {}) or {}
            if not (script.get("shots") or []):
                raise StudioError("这一集还没有作业单，锁不了稿")
            # 台词必须逐字来自剧本：拆分镜时偷偷改词，到出片才发现就是整集返工。
            story_path = script_path.parent / STORY_NAME
            if story_path.is_file():
                story_text = _squash(story_path.read_text(encoding="utf-8"))
                bad: list[str] = []
                for sh in script.get("shots") or []:
                    line = _squash(str(sh.get("line") or ""))
                    if line and line not in story_text:
                        bad.append(str(sh.get("id") or sh.get("shot") or "?"))
                if bad:
                    more = "…" if len(bad) > 5 else ""
                    raise StudioError(
                        "台词对不上剧本（拆分镜时改了词）：" + "、".join(bad[:5]) + more
                    )
            script["locked_at"] = _now()
            script["locked_by"] = "human"
            _write_json(script_path, script)
            with self._conn() as conn:
                conn.execute(
                    "update drama_episode set locked_at = ?, updated_at = ? where episode_id = ?",
                    (_now(), _now(), str(episode_id)),
                )
            gates.setdefault("G1", {})[str(episode_id)] = {"at": _now(), "note": note}
            detail = {"episodeId": episode_id, "shots": len(script.get("shots") or [])}
        elif key == "G2":
            cast_path = root / "cast.json"
            cast = _read_json(cast_path, {}) or {}
            chars = cast.get("chars") or []
            if not chars:
                raise StudioError("还没有角色卡，定妆定不了")
            for ch in chars:
                for field, sha_field in (("image", "image_sha256"), ("voice_ref", "voice_sha256")):
                    rel = str(ch.get(field) or "").strip()
                    if not rel:
                        continue
                    p = Path(rel)
                    if p.is_file():
                        ch[sha_field] = _sha256(p)
                ch["locked"] = True
                ch["locked_at"] = _now()
            _write_json(cast_path, cast)
            gates["G2"] = {"at": _now(), "note": note, "chars": len(chars)}
            detail = {"chars": len(chars), "cast": str(cast_path)}
        else:
            if not episode_id:
                raise StudioError("G3 要指明是哪一集")
            detail = self._approve(episode_id, project_row, note=note)
            gates.setdefault("G3", {})[str(episode_id)] = {"at": _now(), "note": note, **detail}

        data["gates"] = gates
        _write_json(root / "project.json", data)
        # 人点过的闸门都记一条审片流水，谁点的、什么时候、什么结论
        if detail.get("assetId"):
            try:
                self.assets.review(str(detail["assetId"]), "approved", by="human", note=note or key)
            except Exception:  # noqa: BLE001 - 流水记不上不该让过审失败
                logger.warning("写 review 流水失败 %s", detail.get("assetId"), exc_info=True)
        return {"ok": True, "gate": key, **detail}

    def _approve(self, episode_id: str, project_row: Mapping[str, Any], *, note: str) -> dict[str, Any]:
        """G3：过审入库。写 review / film / film_shot / film_link，并把这一集收进资产账。"""
        row = self._episode_row(episode_id)
        ep_dir = Path(str(row["script_path"])).parent
        video = ep_dir / "video.mp4"
        if not video.is_file():
            raise StudioError(f"这一集还没有成片：{video}")
        ep_no = int(row["ep_no"])
        shots = self._shots_of(ep_dir)
        script = _read_json(ep_dir / "script.json", {}) or {}
        film_id = f"{project_row['project_id']}-ep{ep_no:02d}"
        # 成片与封面/字幕都收进账，同指纹会自动去重，重复过审不会攒出一堆
        main_asset = self.assets.ingest(
            path=str(video),
            kind="video",
            product_id=str(project_row["product_id"]),
            origin={"studio": project_row["project_id"], "episode": episode_id},
            meta={"ep": ep_no, "recipe": project_row["recipe_id"], "shots": len(shots)},
            text=str(row.get("title") or ""),
        )
        asset_id = str(main_asset.get("id") or "")
        cover = ep_dir / "cover.jpg"
        if cover.is_file():
            try:
                self.assets.ingest(path=str(cover), kind="image",
                                   product_id=str(project_row["product_id"]),
                                   origin={"studio": project_row["project_id"], "episode": episode_id})
            except Exception:  # noqa: BLE001
                logger.warning("封面上账失败 %s", cover, exc_info=True)
        total = 0.0
        shot_rows: list[dict[str, Any]] = []
        for shot in shots:
            sid = str(shot.get("id") or "")
            no = _shot_no(sid)
            dur = float(shot.get("dur_s") or 0)
            start = total
            total += dur
            attempts = self._read_attempts(ep_dir, sid)
            last = attempts.get("last") or {}
            clip = ep_dir / "media" / f"{sid}.mp4"
            shot_rows.append({
                "shot_no": no, "start": start, "end": total,
                "clip": str(clip) if clip.is_file() else "",
                "vo": str(shot.get("line") or ""),
                "prompt_hash": str((shot.get("visual") or {}).get("prompt_hash") or ""),
                "attempts": int(attempts.get("count") or 0),
                "fail_class": str(last.get("fail_class") or ""),
                "face_check": str(last.get("face_check") or ""),
            })
        now = _now()
        with self._conn() as conn:
            conn.execute(
                "insert or replace into film (film_id, product_id, film_type, version, dir, duration,"
                " status, group_id, created_at) values (?,?,?,?,?,?,?,?,?)",
                (film_id, str(project_row["product_id"]), "剧情片", 1, str(ep_dir),
                 round(total, 3), "published", str(project_row["crew_id"]), now),
            )
            for sh in shot_rows:
                conn.execute(
                    "insert or replace into film_shot (film_id, shot_no, start_sec, end_sec,"
                    " clip_path, vo_text, prompt_hash, attempts, fail_class, face_check)"
                    " values (?,?,?,?,?,?,?,?,?,?)",
                    (film_id, sh["shot_no"], sh["start"], sh["end"], sh["clip"], sh["vo"],
                     sh["prompt_hash"], sh["attempts"], sh["fail_class"], sh["face_check"]),
                )
            if asset_id:
                conn.execute(
                    "insert or replace into film_link (film_id, shot_no, asset_id, role)"
                    " values (?,?,?,?)",
                    (film_id, 0, asset_id, "素材"),
                )
        with self._conn() as conn:
            conn.execute(
                "update drama_episode set final_asset_id = ?, status = 'approved', updated_at = ?"
                " where episode_id = ?",
                (asset_id, now, str(episode_id)),
            )
        return {
            "assetId": asset_id,
            "filmId": film_id,
            "shots": len(shot_rows),
            "duration": round(total, 3),
            "video": str(video),
        }


# -------------------------------------------------------------------- 路由


def attach_studio_routes(app: Any, *, studio: StudioStore) -> None:
    from fastapi.responses import JSONResponse

    def _fail(exc: Exception) -> JSONResponse:
        status = 404 if isinstance(exc, KeyError) else 400
        return JSONResponse(status_code=status, content={"ok": False, "reason": str(exc)})

    @app.get(STUDIO_PROJECTS, name="studio.projects")
    def studio_projects() -> dict[str, Any]:
        return {"ok": True, "projects": studio.list_projects(), "library": str(studio.library)}

    @app.post(STUDIO_PROJECTS, name="studio.create")
    def studio_create(payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **studio.create_project(payload)}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.get(STUDIO_PROJECT, name="studio.project")
    def studio_project(project_id: str) -> Any:
        try:
            return {"ok": True, **studio.project_detail(project_id)}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_PROJECT_CREW, name="studio.project.crew")
    def studio_project_crew(project_id: str, payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **studio.bind_crew(project_id, str(payload.get("crewId") or ""))}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.delete(STUDIO_PROJECT, name="studio.project.delete")
    def studio_project_delete(project_id: str) -> Any:
        try:
            return studio.delete_project(project_id)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_EPISODES, name="studio.episode.create")
    def studio_episode_create(project_id: str, payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, "episode": studio.create_episode(project_id, payload)}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_DISPATCH, name="studio.dispatch")
    def studio_dispatch(episode_id: str, payload: dict[str, Any]) -> Any:
        try:
            return studio.dispatch(episode_id, payload)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.get(STUDIO_STORY, name="studio.story")
    def studio_story(episode_id: str) -> Any:
        try:
            return {"ok": True, **studio.read_story(episode_id)}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.put(STUDIO_STORY, name="studio.story.save")
    def studio_story_save(episode_id: str, payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **studio.save_story(episode_id, str(payload.get("text") or ""))}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_STORY, name="studio.story.dispatch")
    def studio_story_dispatch(episode_id: str, payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **studio.dispatch_story(
                episode_id,
                scene=str(payload.get("scene") or ""),
                note=str(payload.get("note") or ""),
            )}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.get(STUDIO_BOARD, name="studio.board")
    def studio_board(episode_id: str) -> Any:
        try:
            return {"ok": True, **studio.board(episode_id)}
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.get("/ai/studio/scan", name="studio.scan")
    def studio_scan(botId: str = "") -> Any:
        """浮层用：扫盘列出剧与每集节点。只看文件，不查库。"""
        try:
            return studio.scan(botId)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.get("/ai/studio/file", name="studio.file")
    def studio_file(request: Request, rel: str = "") -> Any:
        """看产物：文字回 JSON 内容，图片/视频回原始字节。

        图片走 ``<img src>``、视频走 ``<video src>``，都带不上 Authorization 头，
        所以这条允许把票挂在 ``?t=``（auth 那边已把它记进只读白名单）。
        """
        from fastapi.responses import FileResponse, StreamingResponse

        from .assets import media_type_of, parse_range

        try:
            path = studio.resolve_file(rel)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

        kind = studio.file_kind(path)
        size = path.stat().st_size
        if kind == "text":
            try:
                text = studio.read_text_file(path)
            except StudioError as exc:
                return _fail(exc)
            return {"ok": True, "kind": "text", "name": path.name, "size": size, "text": text}

        mtype = media_type_of(path)
        headers: dict[str, str] = {"Accept-Ranges": "bytes"}
        span = parse_range(request.headers.get("range") or "", size)
        if span is None:
            return FileResponse(str(path), media_type=mtype, headers=headers)
        start, end = span
        length = end - start + 1

        def body():
            with path.open("rb") as fh:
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

    @app.post("/ai/studio/card", name="studio.card")
    def studio_card(payload: dict[str, Any]) -> Any:
        """确认卡片点完的落点：写 state.json 的闸门，再叫一次编导。"""
        try:
            return studio.apply_card(payload)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_REWORK, name="studio.rework")
    def studio_rework(shot_id: str, payload: dict[str, Any]) -> Any:
        try:
            return studio.rework(shot_id, payload)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_ATTEMPTS, name="studio.attempts")
    def studio_attempts(shot_id: str, payload: dict[str, Any]) -> Any:
        try:
            return studio.add_attempt(shot_id, payload)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_RELEASE, name="studio.release")
    def studio_release(episode_id: str, payload: dict[str, Any]) -> Any:
        try:
            return studio.release_firstframe(episode_id, payload)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.post(STUDIO_GATE, name="studio.gate")
    def studio_gate(gate: str, payload: dict[str, Any]) -> Any:
        try:
            return studio.gate(gate, payload)
        except (StudioError, ValueError, OSError) as exc:
            return _fail(exc)

    @app.get("/ai/studio/recipes", name="studio.recipes")
    def studio_recipes() -> dict[str, Any]:
        """配方清单：界面上给"这一部用哪份配方"做选择。"""
        rows: list[dict[str, Any]] = []
        if studio.recipes_dir.is_dir():
            for path in sorted(studio.recipes_dir.glob("*.json")):
                data = _read_json(path, {}) or {}
                rows.append({
                    "id": str(data.get("id") or path.stem),
                    "version": data.get("version"),
                    "style": data.get("style") or "",
                    "path": str(path),
                    "calibration": data.get("calibration") or {},
                })
        return {"ok": True, "recipes": rows, "dir": str(studio.recipes_dir)}


__all__ = ["StudioStore", "StudioError", "attach_studio_routes", "STAGES"]
