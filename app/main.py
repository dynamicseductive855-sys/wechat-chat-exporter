"""桌面端/本地服务入口。

命令：
    py -m app.main --web-only --port 8791     # 只起 HTTP 服务（浏览器调 / 黑盒验收）
    py -m app.main                            # 起服务 + 原生窗口（默认）

服务永远只绑定 ``127.0.0.1``；端口缺省取随机空闲端口，token 每次启动重新生成。
"""

from __future__ import annotations

import argparse
import contextlib
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn

from app.api.routes import create_app


def pick_free_port(preferred: int | None = None) -> int:
    """挑一个 loopback 上的空闲端口。"""

    if preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", int(preferred)))
            except OSError:
                pass
            else:
                return int(preferred)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_health(port: int, timeout: float = 20.0) -> bool:
    """轮询 ``/health`` 直到就绪（避免窗口先于服务打开）。"""

    import json
    import urllib.request

    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:  # noqa: S310 - 仅 loopback
                if resp.status == 200 and json.loads(resp.read().decode("utf-8")).get("ok"):
                    return True
        except Exception:  # noqa: BLE001 - 服务还没起来
            time.sleep(0.15)
    return False


class ServerThread:
    """在后台线程里跑 uvicorn，便于与 pywebview 主线程共存。"""

    def __init__(self, app: Any, port: int) -> None:
        self.app = app
        self.port = port
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, name="uvicorn", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=8)

    def join(self, timeout: float | None = None) -> None:
        """阻塞等后台 uvicorn 结束（浏览器兜底模式用）。"""

        if self.thread is not None:
            try:
                while self.thread.is_alive():
                    self.thread.join(timeout=timeout if timeout is not None else 0.5)
                    if timeout is not None:
                        break
            except KeyboardInterrupt:  # pragma: no cover - Ctrl+C 直接退出
                self.stop()


def run_desktop(state_db_path: str | None = None, port: int | None = None) -> int:
    """起服务 + pywebview 原生窗口；窗口关闭即停服务。

    没装 pywebview 时自动退回默认浏览器打开同一地址（对小白更友好，不至于双击就退出）。
    """

    from app.desktop import open_desktop_window

    chosen = pick_free_port(port)
    app = create_app(state_db_path=state_db_path)
    server = ServerThread(app, chosen)
    server.start()
    if not wait_for_health(chosen):
        server.stop()
        print("服务启动失败：/health 未就绪", file=sys.stderr)
        return 3
    url = f"http://127.0.0.1:{chosen}/"
    try:
        window = open_desktop_window(url, app, block=False)
        if window is None:
            # 缺 pywebview：退回浏览器，并把服务保持到用户 Ctrl+C / 关闭控制台
            print(f"已改用默认浏览器打开：{url}  (Ctrl+C 结束服务)")
            with contextlib.suppress(Exception):
                webbrowser.open(url)
            with contextlib.suppress(KeyboardInterrupt):
                server.join()
            return 0
        import webview  # type: ignore[import-not-found]

        webview.start()
    finally:
        server.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WeChat AI Exporter · 微信聊天与文件专属导出台")
    parser.add_argument("--web-only", action="store_true", help="只起 HTTP 服务，不开原生窗口")
    parser.add_argument("--port", type=int, default=None, help="指定端口（默认随机空闲端口）")
    parser.add_argument("--state-db", default=None, help="状态库路径（默认 data/exporter_state.db）")
    args = parser.parse_args(argv)

    if args.web_only:
        port = pick_free_port(args.port)
        app = create_app(state_db_path=args.state_db)
        print(f"服务已启动：http://127.0.0.1:{port}/  (仅本机可访问，Ctrl+C 结束)")
        with contextlib.suppress(KeyboardInterrupt):
            uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
        return 0

    return run_desktop(state_db_path=args.state_db, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
