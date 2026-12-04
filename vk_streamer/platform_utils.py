"""Cross-platform path and binary discovery for source and PyInstaller frozen bundles."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def resource_path(relative: str) -> Path:
    """Resolve package-relative data files for both source and frozen PyInstaller builds."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "vk_streamer" / relative
        if candidate.exists():
            return candidate
    return Path(__file__).parent / relative


def _bundled_bin_dir() -> Path | None:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "bin"
        if candidate.exists():
            return candidate
    return None


def find_ffmpeg() -> str | None:
    """Locate ffmpeg executable from bundle, PATH, or imageio-ffmpeg."""
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"

    bundled = _bundled_bin_dir()
    if bundled and (bundled / exe_name).exists():
        return str(bundled / exe_name)

    found = shutil.which("ffmpeg")
    if found:
        return found

    for extra in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(extra).exists():
            return extra

    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass

    return None


def find_whisper_cli() -> str | None:
    """Locate whisper-cli executable from bundle, cache, PATH, or Homebrew."""
    exe_name = "whisper-cli.exe" if sys.platform == "win32" else "whisper-cli"

    bundled = _bundled_bin_dir()
    if bundled and (bundled / exe_name).exists():
        return str(bundled / exe_name)

    cached = Path.home() / ".cache" / "vk-streamer" / "bin" / exe_name
    if cached.exists():
        return str(cached)

    found = shutil.which("whisper-cli")
    if found:
        return found

    if sys.platform == "darwin":
        for extra in ("/opt/homebrew/bin/whisper-cli", "/usr/local/bin/whisper-cli"):
            if Path(extra).exists():
                return extra

    return None


def subprocess_env() -> dict[str, str]:
    """Return environment with bundled bin directory prepended for shared libraries."""
    env = dict(os.environ)
    bundled = _bundled_bin_dir()
    if bundled:
        sep = ";" if sys.platform == "win32" else ":"
        env["PATH"] = f"{bundled}{sep}{env.get('PATH', '')}"
        if sys.platform == "darwin":
            env["DYLD_LIBRARY_PATH"] = f"{bundled}:{env.get('DYLD_LIBRARY_PATH', '')}".rstrip(":")
    return env
