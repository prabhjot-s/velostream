"""Local HTTP server for accelerated VK video streaming, downloading, and live translation."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import shutil
import uuid
import webbrowser

import aiohttp
from aiohttp import web

from vk_streamer.downloader import DownloadManager
from vk_streamer.hls_accelerator import HlsStreamSession
from vk_streamer.platform_utils import find_ffmpeg, find_whisper_cli, resource_path
from vk_streamer.range_accelerator import DEFAULT_CHUNK_SIZE, RangeStreamSession
from vk_streamer.resolver import MediaResolveError, resolve_media_url, validate_http_url
from vk_streamer.translator import MODEL_SPECS, VOICE_OPTIONS, TranslationSession


STATIC_DIR = resource_path("static")
MAX_ACTIVE_SESSIONS = 12

SESSIONS_KEY = web.AppKey("sessions", dict)
AUDIO_SESSIONS_KEY = web.AppKey("audio_sessions", dict)
TRANSLATIONS_KEY = web.AppKey("translations", dict)
CLIENT_KEY = web.AppKey("client", aiohttp.ClientSession)
DOWNLOADS_KEY = web.AppKey("downloads", DownloadManager)
OWNS_CLIENT_KEY = web.AppKey("owns_client", bool)
DOWNLOAD_DIR_KEY = web.AppKey("download_dir_override", object)


def create_app(
    download_dir: Path | None = None,
    client_session: aiohttp.ClientSession | None = None,
) -> web.Application:
    app = web.Application()
    app[SESSIONS_KEY] = {}
    app[AUDIO_SESSIONS_KEY] = {}
    app[TRANSLATIONS_KEY] = {}
    app[OWNS_CLIENT_KEY] = client_session is None
    app[DOWNLOAD_DIR_KEY] = download_dir

    async def on_startup(application: web.Application) -> None:
        if client_session is None:
            connector = aiohttp.TCPConnector(limit=64, limit_per_host=24, ttl_dns_cache=300)
            timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=30)
            application[CLIENT_KEY] = aiohttp.ClientSession(connector=connector, timeout=timeout)
        else:
            application[CLIENT_KEY] = client_session
        application[DOWNLOADS_KEY] = DownloadManager(
            application[CLIENT_KEY],
            download_dir=application[DOWNLOAD_DIR_KEY],  # type: ignore[arg-type]
        )

    async def on_cleanup(application: web.Application) -> None:
        for tr in list(application[TRANSLATIONS_KEY].values()):
            await tr.close()
        application[TRANSLATIONS_KEY].clear()
        for session in list(application[AUDIO_SESSIONS_KEY].values()):
            await session.close()
        application[AUDIO_SESSIONS_KEY].clear()
        for session in list(application[SESSIONS_KEY].values()):
            await session.close()
        application[SESSIONS_KEY].clear()
        await application[DOWNLOADS_KEY].close()
        if application[OWNS_CLIENT_KEY]:
            await application[CLIENT_KEY].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def handle_index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def handle_health(request: web.Request) -> web.Response:
        downloads = request.app[DOWNLOADS_KEY]
        return web.json_response(
            {
                "ok": True,
                "ffmpeg_available": find_ffmpeg() is not None,
                "whisper_available": find_whisper_cli() is not None,
                "say_available": shutil.which("say") is not None,
                "download_dir": str(downloads.download_dir),
                "models": [
                    {"id": k, "label": v["label"]} for k, v in MODEL_SPECS.items()
                ],
                "voices": VOICE_OPTIONS,
            }
        )

    async def handle_resolve(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)

        url = str(payload.get("url") or "").strip()
        if not url:
            return web.json_response({"error": "Please provide a video URL."}, status=400)

        try:
            resolved = await resolve_media_url(url, request.app[CLIENT_KEY])
        except MediaResolveError as err:
            return web.json_response({"error": str(err)}, status=400)

        return web.json_response(resolved.to_dict())

    async def handle_create_session(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)

        raw_url = str(payload.get("url") or "").strip()
        try:
            url = validate_http_url(raw_url)
        except MediaResolveError as err:
            return web.json_response({"error": str(err)}, status=400)

        raw_audio_url = str(payload.get("audio_url") or "").strip()
        audio_url: str | None = None
        if raw_audio_url:
            try:
                audio_url = validate_http_url(raw_audio_url)
            except MediaResolveError as err:
                return web.json_response({"error": f"Invalid audio URL: {err}"}, status=400)

        stream_type = str(payload.get("stream_type") or "mp4").lower()
        headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        audio_headers = (
            payload.get("audio_headers") if isinstance(payload.get("audio_headers"), dict) else None
        )
        concurrency = int(payload.get("concurrency") or 8)
        lookahead_mb = int(payload.get("lookahead_mb") or 32)
        lookahead_segments = int(payload.get("lookahead_segments") or 10)
        width = payload.get("width")
        height = payload.get("height")
        tbr = payload.get("tbr")

        sessions = request.app[SESSIONS_KEY]
        audio_sessions = request.app[AUDIO_SESSIONS_KEY]
        while len(sessions) >= MAX_ACTIVE_SESSIONS:
            oldest_id = next(iter(sessions))
            old_session = sessions.pop(oldest_id)
            await old_session.close()
            old_audio = audio_sessions.pop(oldest_id, None)
            if old_audio:
                await old_audio.close()

        session_id = uuid.uuid4().hex[:12]
        client = request.app[CLIENT_KEY]
        audio_stream_path: str | None = None

        if stream_type == "hls":
            session: RangeStreamSession | HlsStreamSession = HlsStreamSession(
                session_id=session_id,
                url=url,
                client=client,
                headers=headers,
                concurrency=concurrency,
                lookahead_segments=lookahead_segments,
                audio_url=audio_url,
                audio_headers=audio_headers,
                width=int(width) if isinstance(width, (int, float)) else None,
                height=int(height) if isinstance(height, (int, float)) else None,
                bandwidth=int(float(tbr) * 1000) if isinstance(tbr, (int, float)) and tbr > 0 else None,
            )
            stream_path = f"/api/stream/{session_id}/hls"
        else:
            lookahead_chunks = max(4, (lookahead_mb * 1024 * 1024) // DEFAULT_CHUNK_SIZE)
            session = RangeStreamSession(
                session_id=session_id,
                url=url,
                client=client,
                headers=headers,
                concurrency=concurrency,
                lookahead_chunks=lookahead_chunks,
            )
            audio_session: RangeStreamSession | None = None
            if audio_url:
                audio_session = RangeStreamSession(
                    session_id=f"{session_id}-audio",
                    url=audio_url,
                    client=client,
                    headers=audio_headers or headers,
                    concurrency=max(2, concurrency // 2),
                    lookahead_chunks=max(4, lookahead_chunks // 2),
                )
            try:
                if audio_session:
                    await asyncio.gather(session.probe(), audio_session.probe())
                else:
                    await session.probe()
            except Exception as err:
                await session.close()
                if audio_session:
                    await audio_session.close()
                return web.json_response(
                    {"error": f"Unable to probe upstream stream: {err}"}, status=502
                )
            if audio_session:
                audio_sessions[session_id] = audio_session
                audio_stream_path = f"/api/stream/{session_id}/audio"
            stream_path = f"/api/stream/{session_id}/media"

        sessions[session_id] = session
        base_url = f"{request.scheme}://{request.host}"
        resp_payload = {
            "session_id": session_id,
            "stream_type": stream_type,
            "stream_path": stream_path,
            "stream_url": f"{base_url}{stream_path}",
            "stats": session.stats(),
        }
        if audio_stream_path:
            resp_payload["audio_stream_path"] = audio_stream_path
            resp_payload["audio_stream_url"] = f"{base_url}{audio_stream_path}"
        return web.json_response(resp_payload)

    async def handle_session_stats(request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        session = request.app[SESSIONS_KEY].get(session_id)
        if not session:
            return web.json_response({"error": "Session not found."}, status=404)
        stats = session.stats()
        audio_session = request.app[AUDIO_SESSIONS_KEY].get(session_id)
        if audio_session:
            a_stats = audio_session.stats()
            stats["cached_chunks"] += a_stats["cached_chunks"]
            stats["cached_mb"] = round(stats["cached_mb"] + a_stats["cached_mb"], 1)
            stats["active_workers"] += a_stats["active_workers"]
            stats["bytes_fetched"] += a_stats["bytes_fetched"]
            stats["bytes_served"] += a_stats["bytes_served"]
            stats["cache_hits"] += a_stats["cache_hits"]
            stats["cache_misses"] += a_stats["cache_misses"]
            stats["throughput_bps"] += a_stats["throughput_bps"]
            stats["mode"] = "mp4-range-paired"
        return web.json_response(stats)

    async def handle_delete_session(request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        session = request.app[SESSIONS_KEY].pop(session_id, None)
        audio_session = request.app[AUDIO_SESSIONS_KEY].pop(session_id, None)
        if audio_session:
            await audio_session.close()
        if not session:
            return web.json_response({"error": "Session not found."}, status=404)
        await session.close()
        return web.json_response({"ok": True})

    async def handle_stream_media(request: web.Request) -> web.StreamResponse:
        session_id = request.match_info["session_id"]
        session = request.app[SESSIONS_KEY].get(session_id)
        if not isinstance(session, RangeStreamSession):
            raise web.HTTPNotFound(text="Stream session not found.")
        return await session.handle_request(request)

    async def handle_stream_audio(request: web.Request) -> web.StreamResponse:
        session_id = request.match_info["session_id"]
        audio_session = request.app[AUDIO_SESSIONS_KEY].get(session_id)
        if not isinstance(audio_session, RangeStreamSession):
            raise web.HTTPNotFound(text="Audio stream session not found.")
        return await audio_session.handle_request(request)

    async def handle_stream_hls(request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        session = request.app[SESSIONS_KEY].get(session_id)
        if not isinstance(session, HlsStreamSession):
            raise web.HTTPNotFound(text="HLS session not found.")
        return await session.handle_request(request)

    async def handle_start_translation(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)

        session_id = str(payload.get("session_id") or "").strip()
        session = request.app[SESSIONS_KEY].get(session_id)
        if not session:
            return web.json_response(
                {"error": "Start streaming a video first before enabling live translation."},
                status=400,
            )

        if session_id in request.app[AUDIO_SESSIONS_KEY]:
            stream_path = f"/api/stream/{session_id}/audio"
        elif isinstance(session, HlsStreamSession):
            stream_path = f"/api/stream/{session_id}/hls"
        else:
            stream_path = f"/api/stream/{session_id}/media"
        local_stream_url = f"{request.scheme}://{request.host}{stream_path}"

        translations = request.app[TRANSLATIONS_KEY]
        # Clean up previous translation sessions to keep CPU/GPU focused on active playback
        for old_id in list(translations.keys()):
            old_tr = translations.pop(old_id)
            await old_tr.close()

        tid = uuid.uuid4().hex[:12]
        tr = TranslationSession(
            translation_id=tid,
            stream_url=local_stream_url,
            client=request.app[CLIENT_KEY],
            source_lang=str(payload.get("source_lang") or "ru"),
            model_key=str(payload.get("model") or "small-q5_1"),
            voice_id=str(payload.get("voice_id") or "edge:en-US-AndrewMultilingualNeural"),
            dubbing_enabled=bool(payload.get("dubbing_enabled", True)),
            total_duration=payload.get("duration"),
        )
        start_time = payload.get("start_time")
        if isinstance(start_time, (int, float)) and start_time > 0:
            tr.update_settings(seek_sec=float(start_time))
        tr.start()
        translations[tid] = tr
        return web.json_response(tr.cues_payload(after_id=0), status=201)

    async def handle_get_translation_cues(request: web.Request) -> web.Response:
        tid = request.match_info["tid"]
        tr = request.app[TRANSLATIONS_KEY].get(tid)
        if not tr:
            return web.json_response({"error": "Translation session not found."}, status=404)
        after_raw = request.query.get("after", "0")
        after_id = int(after_raw) if after_raw.isdigit() else 0
        return web.json_response(tr.cues_payload(after_id=after_id))

    async def handle_update_translation_state(request: web.Request) -> web.Response:
        tid = request.match_info["tid"]
        tr = request.app[TRANSLATIONS_KEY].get(tid)
        if not tr:
            return web.json_response({"error": "Translation session not found."}, status=404)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)

        tr.update_settings(
            voice_id=payload.get("voice_id"),
            dubbing_enabled=payload.get("dubbing_enabled"),
            playhead_sec=payload.get("playhead_sec"),
            seek_sec=payload.get("seek_sec"),
        )
        return web.json_response({"ok": True})

    async def handle_get_dub_audio(request: web.Request) -> web.Response:
        tid = request.match_info["tid"]
        cue_raw = request.match_info["cue_id"]
        tr = request.app[TRANSLATIONS_KEY].get(tid)
        if not tr or not cue_raw.isdigit():
            raise web.HTTPNotFound(text="Dub cue not found.")
        try:
            dub_path, mime = await tr.get_or_create_dub(int(cue_raw))
        except KeyError as err:
            raise web.HTTPNotFound(text="Dub cue not found.") from err
        except Exception as err:
            return web.json_response({"error": str(err)}, status=500)

        return web.Response(
            body=dub_path.read_bytes(),
            headers={
                "Content-Type": mime,
                "Cache-Control": "public, max-age=3600",
            },
        )

    async def handle_export_subtitles(request: web.Request) -> web.Response:
        tid = request.match_info["tid"]
        fmt = request.match_info["fmt"].lower()
        tr = request.app[TRANSLATIONS_KEY].get(tid)
        if not tr:
            raise web.HTTPNotFound(text="Translation session not found.")
        if fmt == "srt":
            return web.Response(
                text=tr.export_srt(),
                content_type="application/x-subrip",
                headers={"Content-Disposition": 'attachment; filename="subtitles_en.srt"'},
            )
        return web.Response(
            text=tr.export_vtt(),
            content_type="text/vtt",
            headers={"Content-Disposition": 'attachment; filename="subtitles_en.vtt"'},
        )

    async def handle_delete_translation(request: web.Request) -> web.Response:
        tid = request.match_info["tid"]
        tr = request.app[TRANSLATIONS_KEY].pop(tid, None)
        if not tr:
            return web.json_response({"error": "Translation session not found."}, status=404)
        await tr.close()
        return web.json_response({"ok": True})

    async def handle_start_download(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)

        raw_url = str(payload.get("url") or "").strip()
        try:
            url = validate_http_url(raw_url)
        except MediaResolveError as err:
            return web.json_response({"error": str(err)}, status=400)

        raw_audio_url = str(payload.get("audio_url") or "").strip()
        audio_url: str | None = None
        if raw_audio_url:
            try:
                audio_url = validate_http_url(raw_audio_url)
            except MediaResolveError as err:
                return web.json_response({"error": f"Invalid audio URL: {err}"}, status=400)

        title = str(payload.get("title") or "video").strip()
        stream_type = str(payload.get("stream_type") or "mp4").lower()
        audio_stream_type = str(payload.get("audio_stream_type") or stream_type).lower()
        headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        audio_headers = (
            payload.get("audio_headers") if isinstance(payload.get("audio_headers"), dict) else None
        )
        concurrency = int(payload.get("concurrency") or 8)
        ext = str(payload.get("ext") or "mp4").lower()

        downloads = request.app[DOWNLOADS_KEY]
        job = downloads.start_download(
            title=title,
            url=url,
            stream_type=stream_type,
            headers=headers,
            concurrency=concurrency,
            audio_url=audio_url,
            audio_stream_type=audio_stream_type,
            audio_headers=audio_headers,
            ext=ext,
        )
        return web.json_response({"job": job.to_dict()}, status=201)

    async def handle_list_downloads(request: web.Request) -> web.Response:
        downloads = request.app[DOWNLOADS_KEY]
        return web.json_response(
            {
                "download_dir": str(downloads.download_dir),
                "jobs": downloads.list_jobs(),
            }
        )

    async def handle_cancel_download(request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        downloads = request.app[DOWNLOADS_KEY]
        ok = await downloads.cancel_job(job_id)
        if not ok:
            return web.json_response({"error": "Download job not found."}, status=404)
        return web.json_response({"ok": True})

    app.router.add_get("/", handle_index)
    app.router.add_static("/static", STATIC_DIR)
    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/resolve", handle_resolve)
    app.router.add_post("/api/sessions", handle_create_session)
    app.router.add_get("/api/sessions/{session_id}/stats", handle_session_stats)
    app.router.add_delete("/api/sessions/{session_id}", handle_delete_session)
    app.router.add_route("GET", "/api/stream/{session_id}/media", handle_stream_media)
    app.router.add_route("HEAD", "/api/stream/{session_id}/media", handle_stream_media)
    app.router.add_route("GET", "/api/stream/{session_id}/audio", handle_stream_audio)
    app.router.add_route("HEAD", "/api/stream/{session_id}/audio", handle_stream_audio)
    app.router.add_get("/api/stream/{session_id}/hls", handle_stream_hls)

    app.router.add_post("/api/translate", handle_start_translation)
    app.router.add_get("/api/translate/{tid}/cues", handle_get_translation_cues)
    app.router.add_post("/api/translate/{tid}/state", handle_update_translation_state)
    app.router.add_get("/api/translate/{tid}/dub/{cue_id}", handle_get_dub_audio)
    app.router.add_get("/api/translate/{tid}/subtitles.{fmt:(?:vtt|srt)}", handle_export_subtitles)
    app.router.add_delete("/api/translate/{tid}", handle_delete_translation)

    app.router.add_post("/api/downloads", handle_start_download)
    app.router.add_get("/api/downloads", handle_list_downloads)
    app.router.add_post("/api/downloads/{job_id}/cancel", handle_cancel_download)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(
        description="VeloStream — Multi-connection video streamer, parallel downloader & live EN translator"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on (default: 8765)")
    parser.add_argument(
        "--download-dir",
        type=Path,
        default=None,
        help="Directory for downloaded videos (default: ~/Downloads/vk-streamer)",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Open the UI in the default browser on startup",
    )
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}"
    print(f"VeloStream listening on {url}")
    if args.open_browser:
        webbrowser.open(url)

    app = create_app(download_dir=args.download_dir)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
