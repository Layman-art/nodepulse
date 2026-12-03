"""Native Mac window for the deck: `rigdeck app`, or rigdeck.app in /Applications.

Starts the deck server in a background thread (unless one is already answering on the
port), then shows it in a WKWebView window. Closing the window or Cmd-Q stops the
server this process started. Jobs on the nodes keep running; they are detached there.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from pathlib import Path

ICON = Path(__file__).parent / "web" / "icon.png"


def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def _brand_process() -> None:
    """Menu-bar name and Dock icon: show 'rigdeck', not 'Python'."""
    try:
        from AppKit import NSApplication, NSImage
        from Foundation import NSBundle

        info = NSBundle.mainBundle().infoDictionary()
        if info is not None:
            info["CFBundleName"] = "rigdeck"
        if ICON.exists():
            NSApplication.sharedApplication().setApplicationIconImage_(
                NSImage.alloc().initWithContentsOfFile_(str(ICON))
            )
    except Exception:  # noqa: BLE001 — cosmetic only
        pass


def run_app(port: int = 7310, interval: float = 1.0) -> int:
    try:
        import webview
    except ImportError:
        raise SystemExit("the desktop window needs pywebview: uv sync --extra app") from None

    server = thread = None
    if not _alive(port):
        import uvicorn

        from rigdeck.inventory import Inventory
        from rigdeck.server import create_app

        app = create_app(Inventory(), port, interval=interval)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, name="rigdeck-server", daemon=True)
        thread.start()
        deadline = time.time() + 20
        while not server.started:
            if not thread.is_alive() or time.time() > deadline:
                raise SystemExit(
                    f"rigdeck: the deck server could not start on 127.0.0.1:{port} (port in use?)"
                )
            time.sleep(0.05)

    _brand_process()
    webview.create_window(
        "rigdeck", f"http://127.0.0.1:{port}/", width=1360, height=880, min_size=(860, 580),
        background_color="#0b0e14", text_select=True,
    )  # fmt: skip
    webview.start()

    if server is not None:
        server.should_exit = True
        thread.join(timeout=8)
    return 0
