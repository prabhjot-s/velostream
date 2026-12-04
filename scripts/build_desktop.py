"""Cross-platform PyInstaller packager for VeloStream (macOS .app/.dmg & Windows .exe)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
DIST = ROOT / "dist"
STAGE_BIN = ROOT / "build" / "stage_bin"


def _resolve_rpath_dep(name: str, search_dirs: list[Path]) -> Path | None:
    for d in search_dirs:
        candidate = d / name
        if candidate.exists():
            return candidate
    return None


def _stage_macos_whisper(whisper_cli: Path, dest_dir: Path) -> None:
    """Copy whisper-cli, libwhisper, ggml, and backend plugins into dest_dir with @loader_path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    whisper_root = whisper_cli.resolve().parent.parent
    search_dirs = [
        whisper_root / "lib",
        Path("/opt/homebrew/opt/whisper-cpp/lib"),
        Path("/opt/homebrew/opt/ggml/lib"),
        Path("/opt/homebrew/opt/libomp/lib"),
        Path("/usr/local/opt/whisper-cpp/lib"),
        Path("/usr/local/opt/ggml/lib"),
        Path("/usr/local/opt/libomp/lib"),
    ]

    # Store as (source_path, target_name) so symlinks like libwhisper.1.dylib keep their soname
    seen_names: set[str] = set()
    queue: list[tuple[Path, str]] = [(whisper_cli.resolve(), "whisper-cli")]

    # Include ggml Metal/CPU/BLAS backend plugins if present
    for ggml_libexec in (
        Path("/opt/homebrew/opt/ggml/libexec"),
        Path("/usr/local/opt/ggml/libexec"),
    ):
        if ggml_libexec.exists():
            for plugin in ggml_libexec.glob("libggml-*.so"):
                queue.append((plugin.resolve(), plugin.name))

    while queue:
        src, target_name = queue.pop(0)
        if target_name in seen_names or not src.exists():
            continue
        seen_names.add(target_name)
        target = dest_dir / target_name
        shutil.copy2(src.resolve(), target)
        target.chmod(0o755)

        out = subprocess.check_output(["otool", "-L", str(target)], text=True)
        for line in out.splitlines()[1:]:
            dep = line.strip().split(" (", 1)[0]
            if dep.startswith(("/opt/homebrew/", "/usr/local/")):
                dep_path = Path(dep)
                if dep_path.name not in seen_names:
                    queue.append((dep_path, dep_path.name))
            elif dep.startswith("@rpath/"):
                dep_name = dep[len("@rpath/") :]
                found = _resolve_rpath_dep(dep_name, search_dirs)
                if found and dep_name not in seen_names:
                    queue.append((found, dep_name))

    # Rewrite dylib references to @loader_path so the app works on any Mac
    for item in dest_dir.iterdir():
        if not item.is_file():
            continue
        out = subprocess.check_output(["otool", "-L", str(item)], text=True)
        for line in out.splitlines()[1:]:
            dep = line.strip().split(" (", 1)[0]
            if dep.startswith(("/opt/homebrew/", "/usr/local/")):
                dep_name = Path(dep).name
                subprocess.run(
                    ["install_name_tool", "-change", dep, f"@loader_path/{dep_name}", str(item)],
                    check=False,
                )
            elif dep.startswith("@rpath/"):
                dep_name = dep[len("@rpath/") :]
                subprocess.run(
                    ["install_name_tool", "-change", dep, f"@loader_path/{dep_name}", str(item)],
                    check=False,
                )
        subprocess.run(["install_name_tool", "-add_rpath", "@loader_path", str(item)], check=False)
        if item.suffix in (".dylib", ".so"):
            subprocess.run(
                ["install_name_tool", "-id", f"@loader_path/{item.name}", str(item)],
                check=False,
            )


def _stage_binaries(whisper_dir: Path | None) -> list[Path]:
    shutil.rmtree(STAGE_BIN, ignore_errors=True)
    STAGE_BIN.mkdir(parents=True, exist_ok=True)
    staged: list[Path] = []

    # 1. Stage ffmpeg from imageio-ffmpeg
    try:
        import imageio_ffmpeg

        ffmpeg_src = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if ffmpeg_src.exists():
            ffmpeg_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
            dst = STAGE_BIN / ffmpeg_name
            shutil.copy2(ffmpeg_src, dst)
            if sys.platform != "win32":
                dst.chmod(0o755)
            staged.append(dst)
    except Exception as err:
        print(f"Warning: could not stage imageio-ffmpeg: {err}")

    # 2. Stage whisper-cli (plus dylibs/dlls) if available
    if whisper_dir and whisper_dir.exists():
        for item in whisper_dir.iterdir():
            if item.is_file() and (
                item.name.startswith("whisper") or item.suffix.lower() in (".dll", ".dylib", ".exe")
            ):
                dst = STAGE_BIN / item.name
                shutil.copy2(item, dst)
                if sys.platform != "win32":
                    dst.chmod(0o755)
                staged.append(dst)
    elif sys.platform == "darwin":
        for candidate in (
            shutil.which("whisper-cli"),
            "/opt/homebrew/bin/whisper-cli",
            "/usr/local/bin/whisper-cli",
        ):
            if candidate and Path(candidate).exists():
                _stage_macos_whisper(Path(candidate), STAGE_BIN)
                break
    elif sys.platform == "win32":
        w = shutil.which("whisper-cli.exe") or shutil.which("whisper-cli")
        if w:
            for item in Path(w).parent.iterdir():
                if item.is_file() and item.suffix.lower() in (".exe", ".dll"):
                    dst = STAGE_BIN / item.name
                    shutil.copy2(item, dst)

    return list(STAGE_BIN.iterdir())


def _create_macos_dmg(app_path: Path, dmg_path: Path) -> None:
    dmg_stage = ROOT / "build" / "dmg_stage"
    shutil.rmtree(dmg_stage, ignore_errors=True)
    dmg_stage.mkdir(parents=True, exist_ok=True)

    staged_app = dmg_stage / app_path.name
    shutil.copytree(app_path, staged_app, symlinks=True)
    (dmg_stage / "Applications").symlink_to("/Applications")

    dmg_path.unlink(missing_ok=True)
    subprocess.run(
        [
            "hdiutil",
            "create",
            "-volname",
            "VeloStream",
            "-srcfolder",
            str(dmg_stage),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ],
        check=True,
    )
    shutil.rmtree(dmg_stage, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build standalone VeloStream desktop app.")
    parser.add_argument(
        "--whisper-dir",
        type=Path,
        default=None,
        help="Optional directory containing whisper-cli and shared libraries",
    )
    parser.add_argument(
        "--dmg",
        action="store_true",
        help="On macOS, also create dist/VeloStream-macOS.dmg",
    )
    args = parser.parse_args()

    # Ensure icons exist
    if not (ASSETS / "icon.icns").exists() or not (ASSETS / "icon.ico").exists():
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_icons.py")], check=True)

    staged_bins = _stage_binaries(args.whisper_dir)
    icon_file = ASSETS / ("icon.icns" if sys.platform == "darwin" else "icon.ico")
    sep = os.pathsep

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        "VeloStream",
        "--icon",
        str(icon_file),
        "--add-data",
        f"{ROOT / 'vk_streamer' / 'static'}{sep}vk_streamer/static",
        "--collect-submodules",
        "yt_dlp",
        "--collect-submodules",
        "webview",
        "--collect-all",
        "edge_tts",
        "--collect-all",
        "imageio_ffmpeg",
        "--hidden-import",
        "aiohttp",
    ]

    for bin_file in staged_bins:
        cmd.extend(["--add-binary", f"{bin_file}{sep}bin"])

    if sys.platform == "darwin":
        cmd.extend(["--osx-bundle-identifier", "dev.velostream.app"])

    cmd.append(str(ROOT / "vk_streamer" / "desktop.py"))

    print("Running PyInstaller:", " ".join(cmd))
    env = dict(os.environ)
    pyi_cache = ROOT / "build" / "pyinstaller_cache"
    pyi_cache.mkdir(parents=True, exist_ok=True)
    env["PYINSTALLER_CONFIG_DIR"] = str(pyi_cache)
    subprocess.run(cmd, cwd=str(ROOT), env=env, check=True)

    if sys.platform == "darwin":
        app_path = DIST / "VeloStream.app"
        # Ad-hoc sign the bundle so macOS executes bundled dylibs cleanly
        subprocess.run(
            ["codesign", "--force", "--deep", "--sign", "-", str(app_path)],
            check=False,
        )
        print(f"Built macOS app: {app_path}")
        if args.dmg:
            dmg_path = DIST / "VeloStream-macOS.dmg"
            _create_macos_dmg(app_path, dmg_path)
            print(f"Built macOS DMG: {dmg_path}")
    else:
        print(f"Built Windows app directory: {DIST / 'VeloStream'}")


if __name__ == "__main__":
    main()
