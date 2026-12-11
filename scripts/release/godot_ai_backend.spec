# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（E0-T02 打包 spike / E10 复用）。

构建（仓库根目录执行）：
    python -m PyInstaller --noconfirm \
        --distpath artifacts/dist-e12 --workpath artifacts/build-e12 \
        scripts/release/godot_ai_backend.spec

统一发布布局：始终产出 onefile 可执行文件
`artifacts/dist-e12/godot-ai-backend.exe`，与 `build_product.py`、`installer-windows.iss`
期望的扁平路径一致（不使用 onedir 子目录 + `_internal`，避免组装/安装器路径不一致）。
打包后运行时资源位于解包目录，代码通过 sys._MEIPASS 定位
（见 shared/contracts.py 与 infrastructure/database/manager.py）。
"""

from pathlib import Path

SPEC_DIR = Path(SPECPATH).resolve()
ROOT = SPEC_DIR.parents[1]
BACKEND = ROOT / "apps" / "backend"

hiddenimports = [
    # Alembic 通过方言与脚本动态加载，静态分析发现不了
    "alembic.ddl.sqlite",
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.dialects.sqlite.aiosqlite",
    "aiosqlite",
    # uvicorn 的协议实现按配置动态导入
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]

datas = [
    (str(BACKEND / "migrations"), "migrations"),
    (str(ROOT / "packages" / "contracts"), "packages/contracts"),
]

a = Analysis(
    [str(BACKEND / "src" / "app" / "main.py")],
    pathex=[str(BACKEND / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# onefile：单文件可执行文件，无 COLLECT / _internal。
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="godot-ai-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)
