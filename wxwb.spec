# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（Windows）。

默认打单文件：
    python -m PyInstaller wxwb.spec          → dist/wxwb.exe

打免解压的目录版（启动更快，且不需要往 %TEMP% 写东西，
某些公司电脑/杀软会拦单文件版解压，那种情况用这个）：
    set WXWB_ONEDIR=1 && python -m PyInstaller wxwb.spec   → dist/wxwb/wxwb.exe

数据不写在 exe 里：启动器把 WXWB_DATA 指到 %LOCALAPPDATA%\\wxwb。
"""
import os

from PyInstaller.utils.hooks import collect_submodules

ONEDIR = os.environ.get("WXWB_ONEDIR", "") == "1"

# app/ 里全是运行时 import 的子模块（templates 里也用），必须显式收进来
hiddenimports = collect_submodules("app") + [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]

datas = [
    ("app/templates", "app/templates"),
    ("app/static", "app/static"),
]

a = Analysis(
    ["launcher.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 去掉用不上的大件；numpy/matplotlib 一般是被间接拉进来才需要排除
    excludes=["playwright", "matplotlib", "numpy", "tkinter", "PyQt5", "PySide6"],
    noarchive=False,
)

pyz = PYZ(a.pure)

if ONEDIR:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="wxwb",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,       # 保留控制台：首次启动的管理员密码要打在窗口里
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
        name="wxwb",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="wxwb",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        # 关键：单文件版默认解压到 %TEMP%，很多机器（装了管控软件/沙箱、
        # 或 TEMP 被重定向到不可执行目录）会在这一步失败，报
        # "Could not create temporary directory!"。改成 exe 同目录下的
        # 子文件夹，只要 exe 放在可写位置（桌面、D 盘）就能跑。
        #
        # 注意：这个目录必须「能删子目录」——每次启动都要清掉上次的残留。
        # 放进带 Everyone:DeleteSubdirectoriesAndFiles=Deny 的受管目录时，
        # 第一次能起、第二次报「拒绝访问」。那种情况改用 WXWB_ONEDIR=1 的
        # 目录版（不解压，不受限制）。
        runtime_tmpdir="_wxwb_runtime",
        console=True,       # 保留控制台：首次启动的管理员密码要打在窗口里
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
