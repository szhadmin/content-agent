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
        runtime_tmpdir=None,
        console=True,       # 保留控制台：首次启动的管理员密码要打在窗口里
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
