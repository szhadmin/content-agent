#!/usr/bin/env python3
"""Docker 部署：上传代码 → 服务器上 build → compose up → 健康检查。

用法（凭据走环境变量，别写进代码）:

    export WXWB_SSH_HOST=your.server.com
    export WXWB_SSH_USER=root
    export WXWB_SSH_PASS='你的密码'

    python deploy/deploy_docker.py              # 更新代码并重启容器
    python deploy/deploy_docker.py --no-build   # 只重启，不重新构建
    python deploy/deploy_docker.py --logs       # 顺便看 30 行日志

和 deploy.py 的区别：deploy.py 那套是 systemd + venv + Caddy 子路径，
这个脚本是 Docker Compose 方案（端口只绑 127.0.0.1，外网交给 Caddy 反代域名）。
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import tarfile
import time
from pathlib import Path

import paramiko

HOST = os.environ.get("WXWB_SSH_HOST", "").strip()
USER = os.environ.get("WXWB_SSH_USER", "root").strip()
PASSWORD = os.environ.get("WXWB_SSH_PASS", "").strip()
REMOTE_DIR = os.environ.get("WXWB_REMOTE_DIR", "/opt/wxwb").strip()
DOMAIN = os.environ.get("WXWB_DOMAIN", "").strip()
PORT = 8899

INCLUDE = ["app", "run.py", "requirements.txt", "tools",
           "Dockerfile", "docker-compose.yml", ".dockerignore"]

if not HOST or not PASSWORD:
    raise SystemExit(
        "需要先设置 SSH 目标：\n"
        "  export WXWB_SSH_HOST=your.server.com\n"
        "  export WXWB_SSH_USER=root\n"
        "  export WXWB_SSH_PASS='你的密码'")

LOCAL = Path(__file__).resolve().parent.parent


def build_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for item in INCLUDE:
            p = LOCAL / item
            if not p.exists():
                continue
            tar.add(p, arcname=item,
                    filter=lambda ti: None if "__pycache__" in ti.name or ti.name.endswith(".pyc") else ti)
    return buf.getvalue()


class Remote:
    def __init__(self) -> None:
        self.c = paramiko.SSHClient()
        self.c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.c.connect(HOST, username=USER, password=PASSWORD, timeout=25, banner_timeout=40)

    def run(self, cmd: str, timeout: int = 300) -> str:
        _, out, err = self.c.exec_command(cmd, timeout=timeout)
        return (out.read().decode("utf-8", "replace")
                + err.read().decode("utf-8", "replace")).strip()

    def put(self, data: bytes, remote: str) -> None:
        sftp = self.c.open_sftp()
        with sftp.file(remote, "wb") as f:
            f.write(data)
        sftp.close()

    def close(self) -> None:
        self.c.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-build", action="store_true", help="跳过 build，只重启容器")
    ap.add_argument("--logs", action="store_true", help="结束后打印日志")
    args = ap.parse_args()

    r = Remote()
    try:
        print(f"[1/4] 打包上传到 {HOST}:{REMOTE_DIR}")
        blob = build_tarball()
        r.put(blob, "/tmp/wxwb-docker.tar.gz")
        print("      " + r.run(f"cd {REMOTE_DIR} && tar -xzf /tmp/wxwb-docker.tar.gz && echo ok"))
        print(f"      {len(blob) // 1024} KB")

        if args.no_build:
            print("[2/4] 跳过构建")
        else:
            print("[2/4] docker compose build（国内源，几分钟）")
            r.run(f"cd {REMOTE_DIR} && rm -f /tmp/wxwb-build.log && "
                  "nohup docker compose build "
                  "--build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn "
                  "--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple "
                  "> /tmp/wxwb-build.log 2>&1 & echo started")
            deadline = time.time() + 1200
            while time.time() < deadline:
                time.sleep(10)
                alive = r.run("pgrep -f 'docker compose build' | head -1")
                if not alive:
                    break
            log = r.run("tail -12 /tmp/wxwb-build.log")
            print("      " + log.replace("\n", "\n      "))
            if "ERROR" in log.upper() or "failed to solve" in log.lower():
                raise SystemExit("构建失败，看上面的日志")

        print("[3/4] 重启容器")
        print("      " + r.run(f"cd {REMOTE_DIR} && docker compose up -d 2>&1 | tail -6", timeout=300))

        print("[4/4] 健康检查")
        for _ in range(15):
            time.sleep(3)
            code = r.run(f"curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{PORT}/healthz")
            if code == "200":
                print(f"      local /healthz -> 200")
                break
        else:
            print("      ⚠ healthz 没通，看日志")
        print("      " + r.run(f"cd {REMOTE_DIR} && docker compose ps --format '{{{{.Name}}}} {{{{.Status}}}}'"))

        if args.logs:
            print("\n--- 最近 30 行 ---")
            print(r.run(f"cd {REMOTE_DIR} && docker compose logs --tail 30 2>&1"))

        print()
        print("=" * 60)
        if DOMAIN:
            print(f"  访问地址: https://{DOMAIN}/")
        print(f"  容器    : wxwb（端口只绑 127.0.0.1:{PORT}，外网走 Caddy）")
        print(f"  数据目录: {REMOTE_DIR}/data")
        print("=" * 60)
    finally:
        r.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"部署失败: {exc}", file=sys.stderr)
        sys.exit(1)
