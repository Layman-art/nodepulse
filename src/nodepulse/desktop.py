"""Native Mac window for NodePulse: `nodepulse app`, or NodePulse.app in /Applications.

Starts the server in a background thread (unless one is already answering on the
port), then shows it in a WKWebView window. Closing the window or Cmd-Q stops the
server this process started. Jobs on the nodes keep running; they are detached there.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from pathlib import Path

ICON = Path(__file__).parent / "web" / "icon.png"
DARK_BG_HEX = "#0b0e14"
DARK_BG_RGB = (0x0B / 255.0, 0x0E / 255.0, 0x14 / 255.0)


def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def _brand_process() -> None:
    """Menu-bar name, Dock icon, and Dark Aqua appearance for native macOS chrome."""
    try:
        from AppKit import NSAppearance, NSAppearanceNameDarkAqua, NSApplication, NSImage
        from Foundation import NSBundle

        info = NSBundle.mainBundle().infoDictionary()
        if info is not None:
            info["CFBundleName"] = "NodePulse"
            info["NSRequiresAquaSystemAppearance"] = False
        app = NSApplication.sharedApplication()
        dark = NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua)
        if dark is not None:
            app.setAppearance_(dark)
        if ICON.exists():
            app.setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(ICON)))
    except Exception:  # noqa: BLE001 — cosmetic only
        pass


def _style_dark_titlebar(win) -> None:
    """Force macOS NSWindow titlebar to match the dark UI (#0b0e14), overriding pywebview's
    explicit `NSColor.windowBackgroundColor()` on NSTitlebarContainerView."""

    def _apply() -> None:
        try:
            from AppKit import NSAppearance, NSAppearanceNameDarkAqua, NSColor

            ns_win = getattr(win, "native", None)
            if ns_win is None:
                return
            dark = NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua)
            if dark is not None:
                ns_win.setAppearance_(dark)
            bg = NSColor.colorWithSRGBRed_green_blue_alpha_(*DARK_BG_RGB, 1.0)
            ns_win.setTitlebarAppearsTransparent_(True)
            ns_win.setBackgroundColor_(bg)
            try:
                titlebar = ns_win.contentView().superview().subviews().lastObject()
                if titlebar is not None and titlebar.respondsToSelector_("setBackgroundColor:"):
                    titlebar.setBackgroundColor_(bg)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 — cosmetic only
            pass

    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(_apply)
    except Exception:  # noqa: BLE001
        _apply()


def run_app(port: int = 7310, interval: float = 1.0) -> int:
    try:
        import webview
    except ImportError:
        raise SystemExit("the desktop window needs pywebview: uv sync --extra app") from None

    server = thread = None
    if not _alive(port):
        import uvicorn

        from nodepulse.inventory import Inventory
        from nodepulse.server import create_app

        app = create_app(Inventory(), port, interval=interval)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, name="nodepulse-server", daemon=True)
        thread.start()
        deadline = time.time() + 20
        while not server.started:
            if not thread.is_alive() or time.time() > deadline:
                raise SystemExit(
                    f"nodepulse: the server could not start on 127.0.0.1:{port} (port in use?)"
                )
            time.sleep(0.05)

    _brand_process()
    win = webview.create_window(
        "NodePulse", f"http://127.0.0.1:{port}/", width=1360, height=880, min_size=(860, 580),
        background_color=DARK_BG_HEX, text_select=True,
    )  # fmt: skip
    win.events.before_show += lambda: _style_dark_titlebar(win)
    win.events.shown += lambda: _style_dark_titlebar(win)
    webview.start()

    if server is not None:
        server.should_exit = True
        thread.join(timeout=8)
    return 0
