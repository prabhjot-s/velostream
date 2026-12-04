"""Automated tests for range acceleration, HLS prefetching, downloading, and API routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from vk_streamer.desktop import _ServerController, _wait_for_health
from vk_streamer.platform_utils import find_ffmpeg, resource_path
from vk_streamer.range_accelerator import parse_range_header
from vk_streamer.resolver import select_playable_formats, strip_ansi
from vk_streamer.server import TRANSLATIONS_KEY, create_app
from vk_streamer.translator import (
    TranslatedCue,
    clean_cue_text,
    format_srt_timestamp,
    format_vtt_timestamp,
    parse_whisper_json,
    synthesize_speech,
)


def _make_sample_bytes(size: int) -> bytes:
    pattern = b"0123456789ABCDEF"
    repeats = (size // len(pattern)) + 1
    return (pattern * repeats)[:size]


def _build_mock_upstream(mp4_payload: bytes, segments: dict[str, bytes]):
    request_log: list[str] = []

    async def handle_mp4(request: web.Request) -> web.Response:
        request_log.append(f"{request.method} {request.path} {request.headers.get('Range', '')}")
        total = len(mp4_payload)
        range_hdr = request.headers.get("Range")
        if range_hdr:
            parsed = parse_range_header(range_hdr, total)
            if parsed is None:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{total}"})
            start, end = parsed
            headers = {
                "Content-Type": "video/mp4",
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
                "Accept-Ranges": "bytes",
            }
            if request.method == "HEAD":
                return web.Response(status=206, headers=headers)
            return web.Response(status=206, body=mp4_payload[start : end + 1], headers=headers)

        headers = {
            "Content-Type": "video/mp4",
            "Content-Length": str(total),
            "Accept-Ranges": "bytes",
        }
        if request.method == "HEAD":
            return web.Response(status=200, headers=headers)
        return web.Response(status=200, body=mp4_payload, headers=headers)

    async def handle_master_m3u8(_request: web.Request) -> web.Response:
        body = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720\n"
            "media.m3u8\n"
        )
        return web.Response(text=body, content_type="application/vnd.apple.mpegurl")

    async def handle_media_m3u8(_request: web.Request) -> web.Response:
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            "#EXT-X-TARGETDURATION:2",
        ]
        if "init.mp4" in segments:
            lines.append('#EXT-X-MAP:URI="init.mp4"')
        for seg_name in sorted(k for k in segments if k.startswith("seg_")):
            lines.append("#EXTINF:2.0,")
            lines.append(seg_name)
        lines.append("#EXT-X-ENDLIST")
        return web.Response(text="\n".join(lines) + "\n", content_type="application/vnd.apple.mpegurl")

    async def handle_segment(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        request_log.append(f"SEG {name}")
        if name not in segments:
            return web.Response(status=404)
        return web.Response(body=segments[name], content_type="video/mp2t")

    app = web.Application()
    app.router.add_route("GET", "/video.mp4", handle_mp4)
    app.router.add_route("HEAD", "/video.mp4", handle_mp4)
    app.router.add_get("/master.m3u8", handle_master_m3u8)
    app.router.add_get("/media.m3u8", handle_media_m3u8)
    app.router.add_get("/{name}", handle_segment)
    return app, request_log


def test_parse_range_header():
    assert parse_range_header("bytes=0-9", 100) == (0, 9)
    assert parse_range_header("bytes=50-", 100) == (50, 99)
    assert parse_range_header("bytes=-20", 100) == (80, 99)
    assert parse_range_header("bytes=100-110", 100) is None
    assert parse_range_header("bytes=20-10", 100) is None
    assert parse_range_header("items=0-5", 100) is None


@pytest.mark.asyncio
async def test_range_streaming_and_prefetch(tmp_path: Path):
    # 3.5 MiB sample MP4 (4 chunks at 1 MiB chunk size)
    mp4_payload = _make_sample_bytes(3 * 1024 * 1024 + 512 * 1024)
    upstream_app, _ = _build_mock_upstream(mp4_payload, {})

    async with TestServer(upstream_app) as upstream_srv:
        app = create_app(download_dir=tmp_path)
        async with TestClient(TestServer(app)) as client:
            upstream_url = str(upstream_srv.make_url("/video.mp4"))

            # Resolve direct MP4 URL
            r = await client.post("/api/resolve", json={"url": upstream_url})
            assert r.status == 200
            resolved = await r.json()
            assert resolved["formats"][0]["stream_type"] == "mp4"
            assert resolved["formats"][0]["filesize"] == len(mp4_payload)

            # Start accelerated session
            r = await client.post(
                "/api/sessions",
                json={"url": upstream_url, "stream_type": "mp4", "concurrency": 4, "lookahead_mb": 4},
            )
            assert r.status == 200
            sess = await r.json()
            stream_path = sess["stream_path"]
            session_id = sess["session_id"]

            # HEAD request
            r = await client.head(stream_path)
            assert r.status == 200
            assert int(r.headers["Content-Length"]) == len(mp4_payload)
            assert r.headers["Accept-Ranges"] == "bytes"

            # Read first 256 KiB via Range request (triggers lookahead prefetch)
            r = await client.get(stream_path, headers={"Range": "bytes=0-262143"})
            assert r.status == 206
            assert r.headers["Content-Range"] == f"bytes 0-262143/{len(mp4_payload)}"
            assert await r.read() == mp4_payload[:262144]

            # Allow background prefetch workers to cache remaining chunks
            await asyncio.sleep(0.15)
            stats_r = await client.get(f"/api/sessions/{session_id}/stats")
            stats = await stats_r.json()
            assert stats["cached_chunks"] >= 2

            # Seek to chunk 2 and verify exact payload
            seek_start = 2 * 1024 * 1024 + 123
            seek_end = seek_start + 50000
            r = await client.get(
                stream_path, headers={"Range": f"bytes={seek_start}-{seek_end}"}
            )
            assert r.status == 206
            assert await r.read() == mp4_payload[seek_start : seek_end + 1]

            # Subsequent read of cached chunk records cache hit
            stats_r2 = await client.get(f"/api/sessions/{session_id}/stats")
            stats2 = await stats_r2.json()
            assert stats2["cache_hits"] >= 1


@pytest.mark.asyncio
async def test_hls_playlist_rewrite_and_prefetch(tmp_path: Path):
    segments = {
        "init.mp4": b"INIT_HDR",
        "seg_000.ts": b"SEG0" * 1024,
        "seg_001.ts": b"SEG1" * 1024,
        "seg_002.ts": b"SEG2" * 1024,
    }
    upstream_app, _ = _build_mock_upstream(b"", segments)

    async with TestServer(upstream_app) as upstream_srv:
        app = create_app(download_dir=tmp_path)
        async with TestClient(TestServer(app)) as client:
            master_url = str(upstream_srv.make_url("/master.m3u8"))

            r = await client.post("/api/sessions", json={"url": master_url, "stream_type": "hls"})
            assert r.status == 200
            sess = await r.json()
            hls_path = sess["stream_path"]
            session_id = sess["session_id"]

            # Fetch rewritten master playlist
            r = await client.get(hls_path)
            assert r.status == 200
            master_text = await r.text()
            assert f"/api/stream/{session_id}/hls?u=" in master_text

            # Extract rewritten media playlist line and fetch it
            media_proxy_line = [ln for ln in master_text.splitlines() if ln.startswith("/api/stream/")][0]
            r = await client.get(media_proxy_line)
            assert r.status == 200
            media_text = await r.text()
            assert f'#EXT-X-MAP:URI="/api/stream/{session_id}/hls?u=' in media_text

            # Wait briefly for parallel segment prefetching
            await asyncio.sleep(0.15)
            stats_r = await client.get(f"/api/sessions/{session_id}/stats")
            stats = await stats_r.json()
            assert stats["cached_chunks"] >= 3

            # Fetch seg_001 via proxy and verify exact bytes + cache hit
            seg_lines = [ln for ln in media_text.splitlines() if ln.startswith("/api/stream/")]
            r = await client.get(seg_lines[1])
            assert r.status == 200
            assert await r.read() == segments["seg_001.ts"]

            stats_r2 = await client.get(f"/api/sessions/{session_id}/stats")
            stats2 = await stats_r2.json()
            assert stats2["cache_hits"] >= 1


@pytest.mark.asyncio
async def test_parallel_mp4_download_and_validation(tmp_path: Path):
    mp4_payload = _make_sample_bytes(4 * 1024 * 1024 + 137)
    upstream_app, _ = _build_mock_upstream(mp4_payload, {})

    async with TestServer(upstream_app) as upstream_srv:
        app = create_app(download_dir=tmp_path)
        async with TestClient(TestServer(app)) as client:
            # Invalid URL rejected
            bad = await client.post("/api/resolve", json={"url": "ftp://example.com/v.mp4"})
            assert bad.status == 400

            # Start parallel MP4 download
            upstream_url = str(upstream_srv.make_url("/video.mp4"))
            r = await client.post(
                "/api/downloads",
                json={
                    "title": "VK Test Video",
                    "url": upstream_url,
                    "stream_type": "mp4",
                    "concurrency": 4,
                },
            )
            assert r.status == 201
            job_id = (await r.json())["job"]["job_id"]

            # Poll until completed
            job_data = None
            for _ in range(40):
                lst = await (await client.get("/api/downloads")).json()
                job_data = next(j for j in lst["jobs"] if j["job_id"] == job_id)
                if job_data["status"] in ("completed", "failed"):
                    break
                await asyncio.sleep(0.05)

            assert job_data is not None
            assert job_data["status"] == "completed"
            out_file = Path(job_data["output_path"])
            assert out_file.exists()
            assert out_file.read_bytes() == mp4_payload


@pytest.mark.asyncio
async def test_hls_download_and_health_and_ui_serving(tmp_path: Path):
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        seg0 = tmp_path / "gen0.ts"
        seg1 = tmp_path / "gen1.ts"
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=0.5",
                "-c:a",
                "aac",
                "-f",
                "mpegts",
                str(seg0),
            ],
            check=True,
        )
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:duration=0.5",
                "-c:a",
                "aac",
                "-f",
                "mpegts",
                str(seg1),
            ],
            check=True,
        )
        segments = {
            "seg_000.ts": seg0.read_bytes(),
            "seg_001.ts": seg1.read_bytes(),
        }
    else:
        segments = {
            "init.mp4": b"INIT",
            "seg_000.ts": b"AAAA" * 256,
            "seg_001.ts": b"BBBB" * 256,
        }
    upstream_app, _ = _build_mock_upstream(b"", segments)

    async with TestServer(upstream_app) as upstream_srv:
        app = create_app(download_dir=tmp_path)
        async with TestClient(TestServer(app)) as client:
            health = await client.get("/api/health")
            assert health.status == 200
            h_json = await health.json()
            assert h_json["ok"] is True

            index = await client.get("/")
            assert index.status == 200
            html = await index.text()
            assert "VeloStream" in html
            assert 'id="paste-url-btn"' in html
            assert 'id="seek-back-btn"' in html
            assert 'id="seek-fwd-btn"' in html
            assert 'id="seek-slider"' in html

            master_url = str(upstream_srv.make_url("/master.m3u8"))
            r = await client.post(
                "/api/downloads",
                json={
                    "title": "VK HLS Video",
                    "url": master_url,
                    "stream_type": "hls",
                    "concurrency": 3,
                },
            )
            assert r.status == 201
            job_id = (await r.json())["job"]["job_id"]

            job_data = None
            for _ in range(100):
                lst = await (await client.get("/api/downloads")).json()
                job_data = next(j for j in lst["jobs"] if j["job_id"] == job_id)
                if job_data["status"] in ("completed", "failed"):
                    break
                await asyncio.sleep(0.05)

            assert job_data is not None
            assert job_data["status"] == "completed", job_data.get("error")
            out_file = Path(job_data["output_path"])
            assert out_file.exists()
            assert out_file.stat().st_size > 0


def test_strip_ansi_and_format_selection():
    assert strip_ansi("\x1b[0;31mERROR:\x1b[0m failed") == "ERROR: failed"

    raw_formats = [
        {"format_id": "dash_sep-7", "url": "https://cdn.example/a.m4a", "ext": "m4a", "vcodec": "none", "acodec": "mp4a"},
        {"format_id": "hls_fmp4-12_0-Audio", "url": "https://cdn.example/aud.m3u8", "ext": "mp4", "vcodec": None, "acodec": None, "protocol": "m3u8_native"},
        {"format_id": "dash_sep-6", "url": "https://cdn.example/vonly.mp4", "ext": "mp4", "height": 1080, "vcodec": "avc1", "acodec": "none"},
        {"format_id": "hls-2726", "url": "https://cdn.example/v.m3u8", "ext": "mp4", "height": 1080, "vcodec": None, "acodec": None, "protocol": "m3u8_native"},
        {"format_id": "url720", "url": "https://cdn.example/720.mp4", "ext": "mp4", "height": 720, "vcodec": None, "acodec": None, "protocol": "https"},
        {"format_id": "url1080", "url": "https://cdn.example/1080.mp4", "ext": "mp4", "height": 1080, "vcodec": None, "acodec": None, "protocol": "https"},
    ]
    opts = select_playable_formats(raw_formats, {"User-Agent": "Test"})
    ids = [o.format_id for o in opts]
    assert ids == ["url1080", "hls-2726", "url720"]
    assert opts[0].stream_type == "mp4"
    assert opts[1].stream_type == "hls"


def test_subtitle_formatting_and_whisper_json_parsing(tmp_path: Path):
    assert clean_cue_text("  Hello   world  ") == "Hello world"
    assert clean_cue_text("[BLANK_AUDIO]") == ""
    assert format_vtt_timestamp(65.432) == "00:01:05.432"
    assert format_srt_timestamp(65.432) == "00:01:05,432"

    sample_json = tmp_path / "chunk.json"
    sample_json.write_text(
        json.dumps(
            {
                "transcription": [
                    {"offsets": {"from": 0, "to": 1800}, "text": " First line. "},
                    {"offsets": {"from": 1800, "to": 3200}, "text": "[MUSIC]"},
                    {"offsets": {"from": 3200, "to": 5100}, "text": "Second line."},
                ]
            }
        ),
        encoding="utf-8",
    )
    cues = parse_whisper_json(sample_json, window_offset_sec=16.0)
    assert cues == [
        (16.0, 17.8, "First line."),
        (19.2, 21.1, "Second line."),
    ]


@pytest.mark.asyncio
async def test_tts_dub_synthesis_and_subtitle_endpoints(tmp_path: Path):
    # Verify offline macOS TTS synthesis produces a playable audio file
    dub_path, mime = await synthesize_speech(
        "Hello from the translated stream.",
        "say:Samantha",
        tmp_path,
        "test_dub",
    )
    assert dub_path.exists()
    assert dub_path.stat().st_size > 1000
    assert mime in ("audio/mp4", "audio/aiff")

    # Verify translation session endpoints (cues, dub audio, VTT/SRT export, state update)
    mp4_payload = _make_sample_bytes(256 * 1024)
    upstream_app, _ = _build_mock_upstream(mp4_payload, {})

    async with TestServer(upstream_app) as upstream_srv:
        app = create_app(download_dir=tmp_path)
        async with TestClient(TestServer(app)) as client:
            upstream_url = str(upstream_srv.make_url("/video.mp4"))
            sess_r = await client.post(
                "/api/sessions",
                json={"url": upstream_url, "stream_type": "mp4"},
            )
            assert sess_r.status == 200
            session_id = (await sess_r.json())["session_id"]

            tr_r = await client.post(
                "/api/translate",
                json={
                    "session_id": session_id,
                    "source_lang": "ru",
                    "voice_id": "say:Samantha",
                    "dubbing_enabled": True,
                },
            )
            assert tr_r.status == 201
            tid = (await tr_r.json())["translation_id"]

            # Inject a translated cue into the session and stop background worker so test is deterministic
            tr_sess = app[TRANSLATIONS_KEY][tid]
            if tr_sess._worker_task:
                tr_sess._worker_task.cancel()
            cue = TranslatedCue(cue_id=1, start=1.5, end=4.0, text="Test translated cue.")
            tr_sess.cues = [cue]
            tr_sess._cue_by_id = {1: cue}
            tr_sess.status = "translating"

            cues_r = await client.get(f"/api/translate/{tid}/cues?after=0")
            assert cues_r.status == 200
            cues_json = await cues_r.json()
            assert len(cues_json["cues"]) == 1
            assert cues_json["cues"][0]["text"] == "Test translated cue."

            dub_r = await client.get(f"/api/translate/{tid}/dub/1")
            assert dub_r.status == 200
            assert len(await dub_r.read()) > 1000

            vtt_r = await client.get(f"/api/translate/{tid}/subtitles.vtt")
            assert vtt_r.status == 200
            vtt_text = await vtt_r.text()
            assert "WEBVTT" in vtt_text
            assert "00:00:01.500 --> 00:00:04.000" in vtt_text

            srt_r = await client.get(f"/api/translate/{tid}/subtitles.srt")
            assert srt_r.status == 200
            assert "00:00:01,500 --> 00:00:04,000" in await srt_r.text()

            state_r = await client.post(
                f"/api/translate/{tid}/state",
                json={"seek_sec": 42.0, "voice_id": "say:Daniel"},
            )
            assert state_r.status == 200
            assert tr_sess.voice_id == "say:Daniel"

            del_r = await client.delete(f"/api/translate/{tid}")
            assert del_r.status == 200


def test_platform_utils_and_desktop_server_controller():
    static_dir = resource_path("static")
    assert (static_dir / "index.html").exists()
    assert find_ffmpeg() is not None

    srv = _ServerController()
    port = srv.start()
    try:
        assert port > 0
        _wait_for_health(port)
    finally:
        srv.stop()


