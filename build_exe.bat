@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

rem 用法：
rem   build_exe.bat        打单文件 dist\wxwb.exe
rem   build_exe.bat dir    打目录版  dist\wxwb\wxwb.exe（免解压，启动快）
if /i "%~1"=="dir" (
    set WXWB_ONEDIR=1
    set MODE=目录版
) else (
    set WXWB_ONEDIR=0
    set MODE=单文件
)

echo [1/3] 检查 PyInstaller...
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo       没装，正在安装...
    python -m pip install -q --upgrade pyinstaller
    if errorlevel 1 (
        echo       安装失败，先确认 python 和网络。
        pause
        exit /b 1
    )
)

echo [2/3] 清理旧产物...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [3/3] 开始打包（%MODE%，第一次要几分钟）...
python -m PyInstaller --noconfirm --clean wxwb.spec
if errorlevel 1 (
    echo.
    echo 打包失败，把上面的报错发我。
    pause
    exit /b 1
)

echo.
echo ============================================================
if /i "%~1"=="dir" (
    echo   完成： dist\wxwb\wxwb.exe
    echo   整个 dist\wxwb 文件夹一起拷走，exe 要挨着 _internal
) else (
    echo   完成： dist\wxwb.exe
    echo   双击运行，它会自己开浏览器
)
echo   数据目录： %%LOCALAPPDATA%%\wxwb
echo ============================================================
pause
