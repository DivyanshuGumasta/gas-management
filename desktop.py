"""Agni Gas Agency — Windows desktop launcher."""

import os
import shutil
import subprocess
import tempfile
import threading

from waitress.server import create_server

from app import app
from backup import start_backup_scheduler

TITLE = "Agni Gas Agency"


def _find_browser() -> str | None:
    """Find Edge or Chrome for the browser fallback."""

    for name in ("msedge", "chrome", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found

    for base in (
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
    ):
        if not base:
            continue

        for rel in (
            r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe",
        ):
            path = os.path.join(base, rel)
            if os.path.exists(path):
                return path

    return None


def _app_window_fallback(url: str) -> None:
    """Open a standalone browser window if pywebview is unavailable."""

    browser = _find_browser()

    if not browser:
        import webbrowser

        webbrowser.open(url)
        threading.Event().wait()
        return

    profile = tempfile.mkdtemp(prefix="agni-window-")

    try:
        subprocess.call([
            browser,
            f"--app={url}",
            f"--user-data-dir={profile}",
            "--window-size=1366,820",
        ])
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def main() -> None:
    backup_stop, backup_thread = start_backup_scheduler()

    server = None
    server_thread = None

    try:
        # Port 0 asks Windows to assign an available port.
        # Waitress binds before the desktop window opens.
        server = create_server(
            app,
            host="127.0.0.1",
            port=0,
            threads=8,
            connection_limit=100,
        )

        port = server.effective_port
        url = f"http://127.0.0.1:{port}/"

        server_thread = threading.Thread(
            target=server.run,
            name="AgniWaitress",
            daemon=True,
        )
        server_thread.start()

        try:
            import webview
        except ImportError:
            webview = None

        if webview:
            # Keep PDF and Excel downloads working in the desktop window.
            webview.settings["ALLOW_DOWNLOADS"] = True

            from windows_share import WindowsShareBridge

            share_bridge = WindowsShareBridge(app)
            window = webview.create_window(
                TITLE,
                url,
                width=1366,
                height=820,
                min_size=(1000, 650),
                js_api=share_bridge,
            )
            # The native HWND is available once pywebview has shown its window.
            window.events.shown += lambda *_: share_bridge.attach_window(window)

            webview.start()

        else:
            _app_window_fallback(url)

    finally:
        # Stop accepting requests and close the server socket.
        if server is not None:
            server.close()

        if server_thread is not None:
            server_thread.join(timeout=5)

        # Stop automatic backup scheduling.
        backup_stop.set()
        backup_thread.join(timeout=5)


if __name__ == "__main__":
    main()