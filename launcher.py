"""Windows 桌面启动器：双击打开就起服务 + 自动开浏览器。

和 `run.py` 的区别：
  · run.py   —— 命令行 / 服务器用，端口和数据目录靠环境变量，前台跑 uvicorn
  · launcher.py —— 打包成 exe 用，自己挑数据目录（写到 LOCALAPPDATA，不放在临时解压目录里），
                  自己挑端口，等服务起来再打开默认浏览器

打包：python -m PyInstaller wxwb.spec
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

APP_TITLE = "内容工作台 · 桌面版"


def data_dir() -> Path:
    """数据放哪。

    onefile 打包后 `BASE_DIR` 指向 PyInstaller 的临时解压目录（_MEIPASS），
    每次退出就删，数据库和图片都会丢。所以桌面版必须把 WXWB_DATA 指到持久位置。
    """
    env = (os.environ.get("WXWB_DATA") or "").strip()
    if env:
        return Path(env).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "wxwb"


def pick_port(preferred: int) -> int:
    """从 preferred 往上找一个能绑的端口（上一次没退干净时 8899 可能被占）。"""
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise SystemExit(f"{preferred} 附近 20 个端口都被占了，先关掉别的实例再试")


def wait_ready(url: str, timeout: float = 60.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001 - 没起来就是连不上，继续等
            time.sleep(0.3)
    return False


def main() -> None:
    data = data_dir()
    data.mkdir(parents=True, exist_ok=True)

    # 这三行必须在 import app 之前：settings.py 在模块加载时就把 DATA_DIR 定死了
    os.environ["WXWB_DATA"] = str(data)
    os.environ.setdefault("WXWB_HOST", "127.0.0.1")
    os.environ.pop("WXWB_PREFIX", None)          # 桌面版不走反代子路径

    port = pick_port(int(os.environ.get("WXWB_PORT") or 8899))
    os.environ["WXWB_PORT"] = str(port)
    url = f"http://127.0.0.1:{port}/"

    print("=" * 62)
    print(f"  {APP_TITLE}")
    print(f"  数据目录 : {data}")
    print(f"  访问地址 : {url}")
    print("  关掉这个窗口就等于退出服务。")
    print("  第一次启动会在下面打印管理员密码，登录后请自己改一个。")
    print("=" * 62)

    try:
        import uvicorn

        from app.main import app as fastapi_app
    except Exception as exc:  # noqa: BLE001
        print(f"\n启动失败：{exc}")
        print("如果是缺依赖，在源码目录执行：pip install -r requirements.txt")
        input("按回车退出…")
        raise SystemExit(1)

    server = uvicorn.Server(uvicorn.Config(
        fastapi_app, host="127.0.0.1", port=port, log_level="info", access_log=False))
    worker = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    worker.start()

    if wait_ready(f"http://127.0.0.1:{port}/healthz"):
        print(f"\n  已就绪，正在打开浏览器：{url}\n")
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - 打不开浏览器不算失败，手点地址也能用
            pass
    else:
        print("\n  服务没在预期时间内起来，看看上面的报错。")

    try:
        while worker.is_alive():
            worker.join(0.5)
    except KeyboardInterrupt:
        print("\n  正在退出…")
    finally:
        server.should_exit = True
        worker.join(5)


if __name__ == "__main__":
    main()
