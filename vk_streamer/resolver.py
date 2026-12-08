"""Media URL resolver using yt-dlp (for YouTube, VK, and supported pages) and direct HTTP probing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
import threading
from typing import Any
from urllib.parse import urlparse

import aiohttp
import yt_dlp
from yt_dlp.extractor.vk import VKBaseIE
from yt_dlp.utils import ExtractorError, clean_html, urlencode_postdata


DIRECT_VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv")
DIRECT_HLS_EXTS = (".m3u8",)
SKIP_DIRECT_PROBE_HOSTS = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "vk.com",
    "vkvideo.ru",
    "vk.ru",
)
SKIP_FORMATS_EXTS = {"mhtml", "jpg", "jpeg", "png", "webp", "vtt", "srt", "ttml"}
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")

_VK_PATCH_LOCK = threading.Lock()
_VK_PATCHED = False
_VK_HOST_CTX = threading.local()


def _install_vk_fallback_patch() -> None:
    """Allow yt-dlp's VK extractor to fall back from vk.com to vkvideo.ru on connection resets."""
    global _VK_PATCHED
    with _VK_PATCH_LOCK:
        if _VK_PATCHED:
            return

        def _download_payload_with_fallback(
            self: VKBaseIE, path: str, video_id: str, data: dict[str, Any], fatal: bool = True
        ) -> Any:
            preferred_host = getattr(_VK_HOST_CTX, "preferred_host", None)
            hosts = ["vkvideo.ru", "vk.com"] if preferred_host == "vkvideo.ru" else ["vk.com", "vkvideo.ru"]
            last_err: Exception | None = None

            for idx, host in enumerate(hosts):
                endpoint = f"https://{host}/{path}.php"
                req_data = dict(data)
                req_data["al"] = 1
                try:
                    code, payload = self._download_json(
                        endpoint,
                        video_id,
                        data=urlencode_postdata(req_data),
                        fatal=fatal if idx == len(hosts) - 1 else True,
                        headers={
                            "Referer": endpoint,
                            "X-Requested-With": "XMLHttpRequest",
                        },
                    )["payload"]
                except ExtractorError as err:
                    last_err = err
                    msg = str(err)
                    # Retry with alternate VK host on network transport resets/timeouts
                    is_transport_err = any(
                        token in msg
                        for token in (
                            "Connection reset by peer",
                            "TransportError",
                            "Errno 54",
                            "timed out",
                            "RemoteDisconnected",
                            "EOF occurred",
                        )
                    )
                    if idx < len(hosts) - 1 and is_transport_err:
                        continue
                    raise

                if code == "3":
                    self.raise_login_required()
                elif code == "8":
                    raise ExtractorError(clean_html(payload[0][1:-1]), expected=True)
                return payload

            if last_err is not None:
                raise last_err
            return None

        VKBaseIE._download_payload = _download_payload_with_fallback  # type: ignore[method-assign]
        _VK_PATCHED = True


class MediaResolveError(Exception):
    """Raised when a URL cannot be resolved or is unsupported."""


@dataclass
class FormatOption:
    format_id: str
    label: str
    url: str
    stream_type: str  # "mp4" or "hls"
    ext: str
    width: int | None = None
    height: int | None = None
    filesize: int | None = None
    tbr: float | None = None
    has_audio: bool = True
    has_video: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    audio_url: str | None = None
    audio_stream_type: str | None = None  # "mp4" or "hls"
    audio_ext: str | None = None
    audio_headers: dict[str, str] = field(default_factory=dict)
    vcodec: str | None = None
    acodec: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_id": self.format_id,
            "label": self.label,
            "url": self.url,
            "stream_type": self.stream_type,
            "ext": self.ext,
            "width": self.width,
            "height": self.height,
            "filesize": self.filesize,
            "tbr": self.tbr,
            "has_audio": self.has_audio,
            "has_video": self.has_video,
            "headers": self.headers,
            "audio_url": self.audio_url,
            "audio_stream_type": self.audio_stream_type,
            "audio_ext": self.audio_ext,
            "audio_headers": self.audio_headers,
            "vcodec": self.vcodec,
            "acodec": self.acodec,
        }


@dataclass
class ResolvedMedia:
    title: str
    source_url: str
    duration: float | None
    thumbnail: str | None
    uploader: str | None
    formats: list[FormatOption]
    recommended_format_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "source_url": self.source_url,
            "duration": self.duration,
            "thumbnail": self.thumbnail,
            "uploader": self.uploader,
            "formats": [f.to_dict() for f in self.formats],
            "recommended_format_id": self.recommended_format_id,
        }


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise MediaResolveError("Please enter a valid http:// or https:// video URL.")
    return cleaned


def _classify_stream_type(url: str, protocol: str | None = None, ext: str | None = None) -> str:
    proto = (protocol or "").lower()
    path = urlparse(url).path.lower()
    if "m3u8" in proto or path.endswith(".m3u8") or (ext or "").lower() == "m3u8":
        return "hls"
    return "mp4"


def _codec_family(vcodec: str | None) -> str:
    if not vcodec or vcodec == "none":
        return ""
    lower = vcodec.lower()
    if lower.startswith(("avc", "h264")):
        return "h264"
    if lower.startswith(("vp9", "vp09")):
        return "vp9"
    if lower.startswith(("av01", "av1")):
        return "av1"
    if lower.startswith(("hev1", "hvc1", "hevc")):
        return "hevc"
    return lower.split(".")[0]


def _codec_display(vcodec: str | None) -> str:
    fam = _codec_family(vcodec)
    return {
        "h264": "H.264",
        "vp9": "VP9",
        "av1": "AV1",
        "hevc": "HEVC",
    }.get(fam, fam.upper())


def _is_universal_vcodec(vcodec: str | None) -> bool:
    fam = _codec_family(vcodec)
    return fam in ("", "h264")


def _format_label(
    fmt: dict[str, Any],
    stream_type: str,
    *,
    codec_tag: str | None = None,
    size_override: int | None = None,
) -> str:
    height = fmt.get("height")
    res = f"{height}p" if height else (fmt.get("format_note") or fmt.get("format_id") or "stream")
    ext = fmt.get("ext") or ("m3u8" if stream_type == "hls" else "mp4")
    kind = "HLS" if stream_type == "hls" else ext.upper()
    detail = f"{kind}/{codec_tag}" if codec_tag else f"{kind}/{ext}"
    fps = fmt.get("fps")
    fps_str = f" {int(fps)}fps" if fps and fps > 30 else ""
    size = size_override if size_override is not None else (fmt.get("filesize") or fmt.get("filesize_approx"))
    size_str = f" · {size / (1024 * 1024):.1f} MB" if size else ""
    return f"{res}{fps_str} ({detail}){size_str}"


def _merged_headers(base_headers: dict[str, str], fmt: dict[str, Any]) -> dict[str, str]:
    headers = dict(base_headers)
    if isinstance(fmt.get("http_headers"), dict):
        headers.update({str(k): str(v) for k, v in fmt["http_headers"].items()})
    return headers


def _audio_rank(
    fmt: dict[str, Any], stream_type: str, target_video_ext: str
) -> tuple[int, int, int, int, int, float]:
    lang_pref_raw = fmt.get("language_preference")
    lang_pref = int(lang_pref_raw) if isinstance(lang_pref_raw, (int, float)) else 0
    note = str(fmt.get("format_note") or "").lower()
    if ("original" in note or "default" in note) and "dubbed" not in note:
        is_original = 1
    elif "dubbed" in note:
        is_original = -1
    else:
        is_original = 0

    ext = str(fmt.get("ext") or "").lower()
    if stream_type == "mp4":
        if target_video_ext == "webm":
            container_match = 1 if ext == "webm" else 0
        else:
            container_match = 1 if ext in ("m4a", "mp4") else 0
    else:
        container_match = 1

    fmt_id = str(fmt.get("format_id") or "").lower()
    is_non_drc = 0 if "-drc" in fmt_id else 1
    is_high_note = 2 if "high" in note else (1 if "medium" in note else 0)
    tbr = float(fmt.get("tbr") or 0.0)
    return (is_original, lang_pref, container_match, is_non_drc, is_high_note, tbr)


def _pick_best_audio(
    audio_candidates: list[dict[str, Any]],
    stream_type: str,
    target_video_ext: str,
) -> dict[str, Any] | None:
    matching = [f for f in audio_candidates if f["_stream_type"] == stream_type]
    if not matching:
        return None
    return max(matching, key=lambda f: _audio_rank(f, stream_type, target_video_ext))


def select_playable_formats(raw_formats: list[dict[str, Any]], base_headers: dict[str, str]) -> list[FormatOption]:
    """Filter and sort yt-dlp format dicts into browser-playable MP4/HLS FormatOptions.

    Supports both muxed streams (VK, direct links) and split video+audio streams (YouTube DASH/HLS).
    """
    muxed_options: list[FormatOption] = []
    muxed_keys: set[tuple[int | None, str]] = set()
    audio_candidates: list[dict[str, Any]] = []
    video_only_candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for fmt in raw_formats:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("has_drm"):
            continue
        fmt_url = fmt.get("url")
        if not fmt_url or not str(fmt_url).startswith(("http://", "https://")):
            continue

        ext = str(fmt.get("ext") or "").lower()
        proto = str(fmt.get("protocol") or "").lower()
        if ext in SKIP_FORMATS_EXTS or proto == "mhtml":
            continue

        format_id = str(fmt.get("format_id") or "")
        vcodec = fmt.get("vcodec")  # None means unknown/muxed; "none" means audio-only
        acodec = fmt.get("acodec")  # None means unknown/muxed; "none" means video-only
        stream_type = _classify_stream_type(fmt_url, fmt.get("protocol"), fmt.get("ext"))

        is_audio_only = (
            vcodec == "none"
            and (acodec not in (None, "none") or stream_type == "hls" or "audio" in format_id.lower())
        ) or (vcodec is None and acodec is None and "audio" in format_id.lower())

        if is_audio_only:
            enriched = dict(fmt)
            enriched["_stream_type"] = stream_type
            audio_candidates.append(enriched)
            continue

        if vcodec == "none":
            continue

        if acodec == "none":
            enriched = dict(fmt)
            enriched["_stream_type"] = stream_type
            video_only_candidates.append(enriched)
            continue

        if fmt_url in seen_urls:
            continue
        seen_urls.add(fmt_url)

        resolved_id = format_id or str(len(muxed_options))
        fmt_headers = _merged_headers(base_headers, fmt)
        height = fmt.get("height")
        muxed_keys.add((height, stream_type))
        muxed_options.append(
            FormatOption(
                format_id=resolved_id,
                label=_format_label(fmt, stream_type),
                url=fmt_url,
                stream_type=stream_type,
                ext=str(fmt.get("ext") or ("m3u8" if stream_type == "hls" else "mp4")),
                width=fmt.get("width"),
                height=height,
                filesize=fmt.get("filesize") or fmt.get("filesize_approx"),
                tbr=fmt.get("tbr"),
                has_audio=True,
                has_video=True,
                headers=fmt_headers,
                vcodec=str(vcodec) if vcodec else None,
                acodec=str(acodec) if acodec else None,
            )
        )

    # Pair split video-only formats with the best matching audio track when no muxed option
    # exists at the same (height, stream_type) — e.g. YouTube 480p/720p/1080p/1440p/4K.
    best_split_by_key: dict[tuple[int | None, str, str], tuple[tuple[float, float], FormatOption]] = {}
    for fmt in video_only_candidates:
        stream_type = fmt["_stream_type"]
        height = fmt.get("height")
        if (height, stream_type) in muxed_keys:
            continue

        fmt_url = fmt["url"]
        if fmt_url in seen_urls:
            continue

        video_ext = str(fmt.get("ext") or ("m3u8" if stream_type == "hls" else "mp4")).lower()
        audio_fmt = _pick_best_audio(audio_candidates, stream_type, video_ext)
        if audio_fmt is None:
            continue

        seen_urls.add(fmt_url)
        vcodec = str(fmt.get("vcodec") or "")
        codec_fam = _codec_family(vcodec)
        codec_tag = _codec_display(vcodec) or None
        audio_ext = str(audio_fmt.get("ext") or ("m3u8" if stream_type == "hls" else "m4a")).lower()

        v_size = fmt.get("filesize") or fmt.get("filesize_approx")
        a_size = audio_fmt.get("filesize") or audio_fmt.get("filesize_approx")
        combined_size = (v_size + a_size) if (v_size and a_size) else v_size

        out_ext = "webm" if (stream_type == "mp4" and video_ext == "webm" and audio_ext == "webm") else (
            "m3u8" if stream_type == "hls" else "mp4"
        )

        option = FormatOption(
            format_id=str(fmt.get("format_id") or len(muxed_options) + len(best_split_by_key)),
            label=_format_label(fmt, stream_type, codec_tag=codec_tag, size_override=combined_size),
            url=fmt_url,
            stream_type=stream_type,
            ext=out_ext,
            width=fmt.get("width"),
            height=height,
            filesize=combined_size,
            tbr=fmt.get("tbr"),
            has_audio=True,
            has_video=True,
            headers=_merged_headers(base_headers, fmt),
            audio_url=audio_fmt["url"],
            audio_stream_type=audio_fmt["_stream_type"],
            audio_ext=audio_ext,
            audio_headers=_merged_headers(base_headers, audio_fmt),
            vcodec=vcodec or None,
            acodec=str(audio_fmt.get("acodec")) if audio_fmt.get("acodec") else None,
        )

        dedup_key = (height, stream_type, codec_fam)
        score = (float(fmt.get("fps") or 0.0), float(fmt.get("tbr") or 0.0))
        prev = best_split_by_key.get(dedup_key)
        if prev is None or score > prev[0]:
            best_split_by_key[dedup_key] = (score, option)

    options = muxed_options + [item[1] for item in best_split_by_key.values()]

    # Prefer highest resolution; within equal height prefer muxed over split, universal codecs (H.264),
    # muxed MP4 over muxed HLS, split HLS (single virtual master URL) over split MP4, then bitrate.
    options.sort(
        key=lambda o: (
            o.height or 0,
            1 if not o.audio_url else 0,
            1 if _is_universal_vcodec(o.vcodec) else 0,
            (1 if o.stream_type == "mp4" else 0) if not o.audio_url else (1 if o.stream_type == "hls" else 0),
            o.tbr or 0.0,
        ),
        reverse=True,
    )
    return options


def _extract_with_ytdlp_sync(url: str) -> dict[str, Any]:
    _install_vk_fallback_patch()
    hostname = (urlparse(url).hostname or "").lower()
    _VK_HOST_CTX.preferred_host = "vkvideo.ru" if "vkvideo.ru" in hostname or "vk.ru" in hostname else "vk.com"

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "extract_flat": False,
        "socket_timeout": 20,
        "color": "no_color",
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                raise MediaResolveError("Could not extract media metadata from URL.")
            return info
    finally:
        _VK_HOST_CTX.preferred_host = None


async def _probe_direct_url(url: str, client: aiohttp.ClientSession) -> ResolvedMedia | None:
    parsed = urlparse(url)
    path = parsed.path.lower()
    host = (parsed.hostname or "").lower()

    is_hls_ext = path.endswith(DIRECT_HLS_EXTS)
    is_video_ext = path.endswith(DIRECT_VIDEO_EXTS)

    if not (is_hls_ext or is_video_ext) and any(
        host == h or host.endswith(f".{h}") for h in SKIP_DIRECT_PROBE_HOSTS
    ):
        return None

    content_type = ""
    content_length: int | None = None

    if is_hls_ext or is_video_ext:
        try:
            async with client.head(url, allow_redirects=True) as resp:
                if resp.status < 400:
                    content_type = resp.headers.get("Content-Type", "").lower()
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        content_length = int(cl)
        except aiohttp.ClientError:
            pass
    else:
        try:
            async with client.head(url, allow_redirects=True) as resp:
                if resp.status < 400:
                    content_type = resp.headers.get("Content-Type", "").lower()
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        content_length = int(cl)
        except aiohttp.ClientError:
            return None

        if not (
            content_type.startswith("video/")
            or "mpegurl" in content_type
            or "application/x-mpegurl" in content_type
        ):
            return None

    stream_type = "hls" if (is_hls_ext or "mpegurl" in content_type) else "mp4"
    ext = "m3u8" if stream_type == "hls" else (path.rsplit(".", 1)[-1] if "." in path else "mp4")
    filename = parsed.path.rsplit("/", 1)[-1] or "Direct Video Stream"

    option = FormatOption(
        format_id="direct",
        label=f"Direct {'HLS' if stream_type == 'hls' else 'MP4'} stream"
        + (f" · {content_length / (1024 * 1024):.1f} MB" if content_length else ""),
        url=url,
        stream_type=stream_type,
        ext=ext,
        filesize=content_length,
        has_audio=True,
        has_video=True,
    )
    return ResolvedMedia(
        title=filename,
        source_url=url,
        duration=None,
        thumbnail=None,
        uploader=parsed.hostname,
        formats=[option],
        recommended_format_id="direct",
    )


async def resolve_media_url(url: str, client: aiohttp.ClientSession) -> ResolvedMedia:
    """Resolve a VK video page or direct media URL into playable/downloadable formats."""
    cleaned = validate_http_url(url)

    direct = await _probe_direct_url(cleaned, client)
    if direct is not None:
        return direct

    try:
        info = await asyncio.to_thread(_extract_with_ytdlp_sync, cleaned)
    except yt_dlp.utils.DownloadError as err:
        msg = strip_ansi(str(err))
        if "DRM" in msg.upper():
            raise MediaResolveError("DRM-protected streams are not supported.") from err
        raise MediaResolveError(f"Failed to resolve video URL: {msg}") from err
    except MediaResolveError:
        raise
    except Exception as err:
        raise MediaResolveError(f"Unexpected error resolving URL: {strip_ansi(str(err))}") from err

    if info.get("has_drm"):
        raise MediaResolveError("DRM-protected streams are not supported.")

    raw_formats = info.get("formats") or []
    if not raw_formats and info.get("url"):
        raw_formats = [info]

    base_headers: dict[str, str] = {}
    if isinstance(info.get("http_headers"), dict):
        base_headers = {str(k): str(v) for k, v in info["http_headers"].items()}

    options = select_playable_formats(raw_formats, base_headers)
    if not options:
        raise MediaResolveError(
            "No compatible non-DRM playable formats were found for this URL."
        )

    recommended = next(
        (o for o in options if _is_universal_vcodec(o.vcodec)),
        options[0],
    )

    return ResolvedMedia(
        title=str(info.get("title") or "Video Stream"),
        source_url=cleaned,
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        uploader=info.get("uploader") or info.get("channel"),
        formats=options,
        recommended_format_id=recommended.format_id,
    )
