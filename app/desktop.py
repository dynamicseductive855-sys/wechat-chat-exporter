"""PyWebView 桌面外壳与 JS 桥。

只暴露三个方法（PROJECT.md §6.4）：

* :meth:`DesktopBridge.pick_directory`
* :meth:`DesktopBridge.pick_file`
* :meth:`DesktopBridge.open_in_explorer`

后端对桥接返回的路径**重新授权验证**——JS 桥不是安全边界。
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

WINDOW_TITLE = "WeChat AI Exporter · 微信聊天与文件专属导出台"
WINDOW_WIDTH = 1320
WINDOW_HEIGHT = 840
WINDOW_MIN_SIZE = (1060, 700)


class DesktopBridge:
    """pywebview ``js_api`` 对象。"""

    def __init__(self, app: Any | None = None) -> None:
        self.app = app

    # -- 内部：允许根 ----------------------------------------------------
    def _roots(self) -> list[Path]:
        roots: list[Path] = []
        ctx = getattr(getattr(self.app, "state", None), "ctx", None)
        if ctx is not None:
            with contextlib.suppress(Exception):
                roots = ctx.allowed_roots()
        if not roots:
            with contextlib.suppress(Exception):
                roots = [Path.home()]
        return roots

    # -- 契约方法 --------------------------------------------------------
    def pick_directory(self) -> str | None:
        """弹目录选择框；用户取消返回 ``None``。"""

        try:
            import webview  # type: ignore[import-not-found]
        except ImportError:
            return None
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return None
        try:
            result = window.create_file_dialog(webview.FOLDER_DIALOG, directory=str(Path.home()))
        except Exception:  # noqa: BLE001 - 桥接失败不应崩窗口
            return None
        if not result:
            return None
        chosen = result[0] if isinstance(result, (list, tuple)) else result
        return str(chosen) if chosen else None

    def pick_file(self, filters: list[dict[str, str]] | None = None) -> str | None:
        """弹文件选择框；``filters`` 形如 ``[{"name": "数据库", "extensions": ["db"]}]``。"""

        try:
            import webview  # type: ignore[import-not-found]
        except ImportError:
            return None
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return None
        patterns = ["*.*"]
        if filters:
            patterns = []
            for item in filters:
                exts = item.get("extensions") or ["*"]
                patterns.extend(f"*.{ext}" if ext != "*" else "*.*" for ext in exts)
        try:
            result = window.create_file_dialog(webview.OPEN_DIALOG, directory=str(Path.home()), file_types=tuple(patterns))
        except Exception:  # noqa: BLE001
            return None
        if not result:
            return None
        chosen = result[0] if isinstance(result, (list, tuple)) else result
        return str(chosen) if chosen else None

    def open_in_explorer(self, path: str) -> bool:
        """在系统文件管理器里打开路径（必须落在允许根内且已存在）。"""

        try:
            target = Path(path).expanduser().resolve(strict=False)
        except OSError:
            return False
        roots = self._roots()
        if not any(target == root or root in target.parents for root in roots):
            return False
        if not target.exists():
            return False
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":  # pragma: no cover
                subprocess.Popen(["open", str(target)])
            else:  # pragma: no cover
                subprocess.Popen(["xdg-open", str(target)])
        except OSError:
            return False
        return True


def open_desktop_window(url: str, app: Any | None = None, *, block: bool = True) -> Any:
    """用 pywebview 打开原生窗口（缺依赖时给出中文提示并返回 ``None``）。"""

    try:
        import webview  # type: ignore[import-not-found]
    except ImportError:
        print("未安装 pywebview，无法打开原生窗口；可改用 `py -m app.main --web-only`。", file=sys.stderr)
        return None

    window = webview.create_window(
        WINDOW_TITLE,
        url,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        min_size=WINDOW_MIN_SIZE,
        js_api=DesktopBridge(app),
    )
    if block:
        webview.start()
    return window


__all__ = ["DesktopBridge", "open_desktop_window", "WINDOW_TITLE", "WINDOW_MIN_SIZE"]
