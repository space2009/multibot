# -*- mode: python ; coding: utf-8 -*-
"""把多 bot 协作系统后端打成一个 onedir 目录（Tauri 的 sidecar）。

用法（**必须在项目根执行**）：
    py -3.12 -m PyInstaller packaging/backend.spec --noconfirm --clean

产物：dist/multibot-backend/multibot-backend.exe + _internal/
不用 onefile：每次启动要解压几十 MB 到 temp，慢且容易被杀软盯上。
"""

from pathlib import Path

# PyInstaller 执行 spec 时不注入 __file__，SPECPATH 在不同版本语义也不一致，
# 所以认工作目录：构建脚本保证先 cd 到项目根。
ROOT = Path.cwd()
if not (ROOT / "app.py").is_file():
    raise SystemExit(f"请在项目根执行（当前 {ROOT} 里没有 app.py）")

# uvicorn 用字符串名动态导入 loop / protocol 实现，静态分析看不到，必须显式列。
HIDDEN = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.loops.uvloop",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.protocols.websockets.wsproto_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
]

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "web"), "web"),
        # 建表语句是 .sql 文件，不带上就是空库，启动时 recover() 直接报 no such table
        (str(ROOT / "core" / "migrations"), "core/migrations"),
        # 宿主版本从 package.json 读（能力商店的 minHost 校验要用）。
        # 不带上，_host_version() 永远是 0.0.0，什么能力都装不上。
        (str(ROOT / "package.json"), "."),
        # 能力包照旧随包；**小组预设不随包**（crew-*.zip / crew-catalog.json / crew-presets\）。
        # 小组预设只是几 KB 编排定义，联网从商店拉即可；随包反而会留一份过期副本，
        # 断网时被 `_fetch_zip` 的本地分支优先命中，装出一份建不了组的旧预设。
        # 断网建不了组可以接受：这个软件的其余功能本来就全依赖网络。
        *[
            (str(ROOT / "capabilities" / name), "capabilities")
            for name in sorted(p.name for p in (ROOT / "capabilities").iterdir())
            if not name.startswith("crew-")
        ],
        # 连接器清单：同上，远程读不到时用这份兜底，否则「连接」tab 永远是空的。
        (str(ROOT / "connectors"), "connectors"),
        # 资产库规范：Bot 判断"什么素材放哪、怎么收"的唯一说明。
        # 首次启动会铺到数据目录（那份才生效，可改），这里是随包的种子。
        (str(ROOT / "docs"), "docs"),
    ],
    hiddenimports=HIDDEN,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc", "doctest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="multibot-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX 压缩会显著提高杀软误报，别开
    console=False,  # 无控制台窗口：它是被壳拉起来的后台服务
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="multibot-backend",
)