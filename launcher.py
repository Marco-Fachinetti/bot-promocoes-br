"""Standalone desktop launcher for Bot Promoções BR (.exe entrypoint).

Starts the local FastAPI/Uvicorn server on 127.0.0.1 and automatically opens
the web UI in the user's default browser.
"""
from __future__ import annotations

import multiprocessing
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

import uvicorn

from app.main import app


def _find_free_port(preferred: int = 8000) -> int:
    for port in (preferred, 8001, 8080, 8888, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferred


def _open_browser_when_ready(url: str) -> None:
    health_url = f"{url}/api/health"
    for _ in range(40):
        time.sleep(0.25)
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    webbrowser.open(url)
                    return
        except Exception:
            continue
    webbrowser.open(url)


def main() -> None:
    multiprocessing.freeze_support()
    port = _find_free_port(8000)
    url = f"http://127.0.0.1:{port}"

    print("=" * 64)
    print("  Bot Promoções BR — Multi-Store Deal & Coupon Finder")
    print("=" * 64)
    print(f"  Opening in your browser: {url}")
    print("  Keep this window open while using the app.")
    print("  Close this window (or press Ctrl+C) to stop.")
    print("=" * 64)

    if "--no-browser" not in sys.argv:
        threading.Thread(target=_open_browser_when_ready, args=(url,), daemon=True).start()

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
