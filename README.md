# VeloStream

**VeloStream** is a local multi-connection video streaming proxy, parallel downloader, custom web player, and real-time subtitle & voice-dubbing studio.

It solves slow buffering and single-connection CDN throttling in browsers (on YouTube, VK Video / `vkvideo.ru`, and progressive MP4/HLS streams) by splitting transfers across concurrent connections with a lookahead memory cache on `127.0.0.1` — while optionally translating spoken audio into live English captions and dubbed audio on the fly.

---

## Features

- **Parallel MP4 Byte-Range Accelerator**: Splits progressive MP4/WebM streams into 1 MiB chunks and pre-fetches a configurable lookahead buffer (16–128 MiB) across up to 16 concurrent connections, serving `206 Partial Content` directly from RAM for instant Chrome playback and scrubbing.
- **Parallel HLS (`.m3u8`) Proxy & Prefetcher**: Rewrites playlists through the local proxy and pre-fetches upcoming media segments concurrently before `hls.js` or your desktop player requests them.
- **Resilient YouTube, VK & Direct URL Resolver**: Resolves `youtube.com` / `youtu.be` (including split DASH & HLS video+audio streams up to 4K), `vk.com` and `vkvideo.ru` URLs via `yt-dlp` (with automatic `vk.com` → `vkvideo.ru` fallback on transport resets) as well as direct `.mp4` / `.m3u8` URLs. Rejects DRM-protected streams.
- **High-Speed Multi-Connection Downloader**: Downloads progressive MP4s via parallel byte-range workers and HLS playlists via concurrent segment fetching (remuxed cleanly to `.mp4` with `ffmpeg` when available).
- **Live On-the-Fly English Subtitles & Voice Dubbing**:
  - Extracts rolling 16-second audio windows straight from the cached local stream via `ffmpeg`.
  - Runs local `whisper-cli` (`whisper.cpp`, hardware-accelerated on Apple Silicon Metal) in `translate` mode (`-l ru -tr`) to produce timestamped English captions ahead of playback, jumping immediately when you seek.
  - Synthesizes English voiceovers via `edge-tts` neural voices (with automatic offline fallback to macOS `say`) and smoothly ducks the original Russian audio while speaking.
  - Exports subtitles anytime as `.vtt` or `.srt`.
- **Custom Keyboard-First Player**: Built-in controls with `←`/`→` or `J`/`L` (±10s seek with accumulated on-screen HUD), double-click left/right ±10s, playback speed (`0.5x`–`2x`), buffered lookahead bar, Picture-in-Picture, and fullscreen overlay subtitles.
- **External Player Ready**: Copy the local accelerated stream URL (`http://127.0.0.1:8765/api/stream/...`) directly into VLC, IINA, or MPV.

---

## Architecture

```
Browser (<video> / hls.js) or VLC / MPV
        │
        ├── HTTP Range / HLS requests ──► Local Proxy (127.0.0.1:8765)
        │                                  ├── RangeStreamSession (N parallel Range workers + LRU RAM cache)
        │                                  └── HlsStreamSession (rewritten .m3u8 + segment prefetcher)
        │
        ├── Audio windows (16s) ─────────► TranslationSession (ffmpeg → whisper-cli → VTTCue + edge-tts/say)
        │
        └── File download jobs ──────────► DownloadManager (parallel Range / HLS segment assembly)
```

### Project Layout

| Path | Purpose |
| :--- | :--- |
| `vk_streamer/resolver.py` | URL validation, direct media probing, `yt-dlp` extraction, and `vkvideo.ru` fallback |
| `vk_streamer/range_accelerator.py` | Parallel HTTP `Range` prefetcher, chunk coalescing, and LRU cache |
| `vk_streamer/hls_accelerator.py` | `.m3u8` playlist rewriter and parallel segment prefetcher |
| `vk_streamer/downloader.py` | Multi-connection MP4/HLS downloader and `ffmpeg` remuxer |
| `vk_streamer/translator.py` | Rolling `ffmpeg` + `whisper-cli` translator, `.vtt`/`.srt` exporter, and TTS dubbing |
| `vk_streamer/server.py` | `aiohttp` web server, REST API, and CLI entrypoint |
| `vk_streamer/static/` | Accessible dark/light-adaptive web UI, custom player, and live dubbing scheduler |
| `tests/test_streamer.py` | Automated async test suite with a local mock upstream server |

---

## Prerequisites

- **Python 3.9+** and [**uv**](https://docs.astral.sh/uv/)
- **macOS / Linux / Windows** *(offline `say` voice fallback and Metal GPU acceleration in `whisper.cpp` are tailored for macOS; `edge-tts` works cross-platform)*
- Optional (required for live translation & HLS `.mp4` remuxing):
  ```bash
  # macOS (Homebrew)
  brew install ffmpeg whisper-cpp
  ```

---

## Installation & Quick Start

### Option 1: Standalone Desktop App (No Terminal Required)

Download the latest installer from the [Releases page](https://github.com/prabhjot-s/velostream/releases):

- **macOS (Apple Silicon)**: Download `VeloStream-macOS-arm64.dmg`, open it, and drag **VeloStream** into **Applications**.
- **Windows (x64)**: Download and run `VeloStream-Setup-x64.exe` (or extract `VeloStream-Windows-x64.zip`).

The desktop app bundles `ffmpeg` and `whisper-cli` inside the application package and opens a native window backed by the local `127.0.0.1` engine.

### Option 2: Run from Source (CLI / Browser)

```bash
git clone https://github.com/prabhjot-s/velostream.git
cd velostream
uv sync --extra dev
```

Start the local server and open the web UI:

```bash
uv run velostream --open-browser
```

Or launch the desktop window directly from source:

```bash
uv run velostream-desktop
```

*(Or `uv run python -m vk_streamer --open-browser`.)*

### CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8765` | HTTP listen port |
| `--download-dir` | `~/Downloads/vk-streamer` | Output folder for downloaded videos |
| `--open-browser` | `false` | Launch default browser on startup |

---

## Player Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `←` / `→` or `J` / `L` | Seek `-10s` / `+10s` (stacks on rapid presses) |
| `Space` / `K` | Play / Pause |
| `↑` / `↓` | Volume `+10%` / `-10%` |
| `M` | Mute / Unmute |
| `C` | Toggle live English captions |
| `F` | Toggle fullscreen |
| `<` / `>` | Decrease / Increase playback speed |
| `0` – `9` | Jump to `0%` – `90%` of video duration |
| Double-click left / right | Seek `-10s` / `+10s` |

---

## HTTP API Reference

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/health` | `GET` | Engine status, available Whisper models, and TTS voices |
| `/api/resolve` | `POST` | Resolve a VK or direct media URL into playable formats |
| `/api/sessions` | `POST` | Create an accelerated MP4 or HLS proxy session |
| `/api/sessions/{id}/stats` | `GET` | Live throughput, cache hit/miss counts, and active workers |
| `/api/stream/{id}/media` | `GET`, `HEAD` | Accelerated MP4 byte-range stream |
| `/api/stream/{id}/hls` | `GET` | Rewritten HLS playlist and prefetched segment proxy |
| `/api/translate` | `POST` | Start rolling Russian → English translation on an active session |
| `/api/translate/{tid}/cues` | `GET` | Poll translated cues (`?after=<cue_id>`) |
| `/api/translate/{tid}/state` | `POST` | Update playhead, seek position, dubbing toggle, or voice |
| `/api/translate/{tid}/dub/{cue_id}` | `GET` | Fetch synthesized English dub audio clip |
| `/api/translate/{tid}/subtitles.{vtt\|srt}` | `GET` | Export generated English subtitles |
| `/api/downloads` | `GET`, `POST` | List or start parallel download jobs |
| `/api/downloads/{job_id}/cancel` | `POST` | Cancel an active download |

---

## Running Tests

```bash
uv run pytest -v
```

---

## Scope & License

VeloStream runs locally on `127.0.0.1` and only processes publicly accessible or user-authorized non-DRM streams. Released under the [MIT License](LICENSE).
