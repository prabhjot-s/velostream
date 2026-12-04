"""Standalone native desktop window entrypoint for VeloStream (macOS & Windows)."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import threading
import urllib.request

from aiohttp import web
import webview

from vk_streamer.server import DOWNLOADS_KEY, TRANSLATIONS_KEY, create_app


class _ServerController:
    """Runs the local aiohttp server on a background asyncio thread."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.runner: web.AppRunner | None = None
        self.app: web.Application | None = None
        self.port: int | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="velostream-server", daemon=True)

    def start(self) -> int:
        self._thread.start()
        self._ready.wait(timeout=15)
        if self._error is not None:
            raise RuntimeError(f"Failed to start local VeloStream engine: {self._error}")
        if self.port is None:
            raise RuntimeError("Local VeloStream engine timed out during startup.")
        return self.port

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        try:
            loop.run_until_complete(self._serve())
        except BaseException as err:
            self._error = err
            self._ready.set()
        finally:
            loop.close()

    async def _serve(self) -> None:
        app = create_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()

        sockets = site._server.sockets if site._server else []
        if not sockets:
            raise RuntimeError("Could not bind local loopback port.")
        self.port = int(sockets[0].getsockname()[1])
        self.app = app
        self.runner = runner
        self._ready.set()

        self._stop_event = asyncio.Event()
        await self._stop_event.wait()
        await runner.cleanup()

    def stop(self) -> None:
        if self.loop and not self.loop.is_closed() and hasattr(self, "_stop_event"):
            self.loop.call_soon_threadsafe(self._stop_event.set)
            self._thread.join(timeout=3)


class DesktopBridge:
    """JS-to-Python bridge exposed as window.pywebview.api inside the desktop app."""

    def __init__(self, server: _ServerController) -> None:
        self._server = server
        self.window: webview.Window | None = None
        self._is_fullscreen = False

    def read_clipboard(self) -> str:
        try:
            if sys.platform == "darwin":
                return subprocess.check_output(["pbpaste"], text=True)
            if sys.platform == "win32":
                return subprocess.check_output(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard"],
                    text=True,
                )
        except Exception:
            pass
        return ""

    def toggle_fullscreen(self, want_fullscreen: bool | None = None) -> bool:
        if not self.window:
            return False
        target = (not self._is_fullscreen) if want_fullscreen is None else bool(want_fullscreen)
        if target != self._is_fullscreen:
            self.window.toggle_fullscreen()
            self._is_fullscreen = target
        return self._is_fullscreen

    def open_downloads_folder(self) -> str:
        if not self._server.app:
            return ""
        folder = Path(self._server.app[DOWNLOADS_KEY].download_dir)
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        elif sys.platform == "win32":
            os.startfile(str(folder))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        return str(folder)

    def save_subtitles(self, translation_id: str, fmt: str) -> bool:
        if not self._server.app or not self.window:
            return False
        tr = self._server.app[TRANSLATIONS_KEY].get(translation_id)
        if not tr:
            return False

        ext = "srt" if fmt.lower() == "srt" else "vtt"
        content = tr.export_srt() if ext == "srt" else tr.export_vtt()
        save_type = getattr(webview, "FileDialog", None)
        dialog_mode = save_type.SAVE if save_type else webview.SAVE_DIALOG
        result = self.window.create_file_dialog(
            dialog_mode,
            save_filename=f"subtitles_en.{ext}",
            file_types=(f"Subtitles (*.{ext})",),
        )
        if not result:
            return False
        dest = Path(result[0] if isinstance(result, (list, tuple)) else result)
        dest.write_text(content, encoding="utf-8")
        return True


def _wait_for_health(port: int) -> None:
    url = f"http://127.0.0.1:{port}/api/health"
    for _ in range(30):
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass


def main() -> None:
    multiprocessing.freeze_support()
    server = _ServerController()
    port = server.start()
    _wait_for_health(port)

    bridge = DesktopBridge(server)
    storage_dir = Path.home() / ".cache" / "velostream" / "webview"
    storage_dir.mkdir(parents=True, exist_ok=True)

    window = webview.create_window(
        "VeloStream",
        f"http://127.0.0.1:{port}",
        js_api=bridge,
        width=1280,
        height=860,
        min_size=(920, 640),
        text_select=True,
    )
    bridge.window = window
    window.events.closed += lambda: server.stop()

    try:
        webview.start(
            private_mode=False,
            storage_path=str(storage_dir),
        )
    finally:
        server.stop()


if __name__ == "__main__":
    main()
