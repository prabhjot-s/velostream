"""Media URL resolver using yt-dlp (for VK and supported pages) and direct HTTP probing."""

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


def _format_label(fmt: dict[str, Any], stream_type: str) -> str:
    height = fmt.get("height")
    res = f"{height}p" if height else (fmt.get("format_note") or fmt.get("format_id") or "stream")
    ext = fmt.get("ext") or ("m3u8" if stream_type == "hls" else "mp4")
    kind = "HLS" if stream_type == "hls" else "MP4"
    fps = fmt.get("fps")
    fps_str = f" {int(fps)}fps" if fps and fps > 30 else ""
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    size_str = f" · {size / (1024 * 1024):.1f} MB" if size else ""
    return f"{res}{fps_str} ({kind}/{ext}){size_str}"


def select_playable_formats(raw_formats: list[dict[str, Any]], base_headers: dict[str, str]) -> list[FormatOption]:
    """Filter and sort yt-dlp format dicts into browser-playable MP4/HLS FormatOptions."""
    options: list[FormatOption] = []
    seen_urls: set[str] = set()

    for fmt in raw_formats:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("has_drm"):
            continue
        fmt_url = fmt.get("url")
        if not fmt_url or not str(fmt_url).startswith(("http://", "https://")) or fmt_url in seen_urls:
            continue

        format_id = str(fmt.get("format_id") or len(options))
        vcodec = fmt.get("vcodec")  # None means unknown/muxed; "none" means audio-only
        acodec = fmt.get("acodec")  # None means unknown/muxed; "none" means video-only

        if vcodec == "none":
            continue
        if vcodec is None and acodec is None and "audio" in format_id.lower():
            continue

        has_video = True
        has_audio = acodec != "none"

        # Skip video-only streams (e.g. dash_sep-* or hls_fmp4-* with acodec="none")
        if not has_audio:
            continue

        stream_type = _classify_stream_type(fmt_url, fmt.get("protocol"), fmt.get("ext"))
        seen_urls.add(fmt_url)

        fmt_headers = dict(base_headers)
        if isinstance(fmt.get("http_headers"), dict):
            fmt_headers.update({str(k): str(v) for k, v in fmt["http_headers"].items()})

        options.append(
            FormatOption(
                format_id=format_id,
                label=_format_label(fmt, stream_type),
                url=fmt_url,
                stream_type=stream_type,
                ext=str(fmt.get("ext") or ("m3u8" if stream_type == "hls" else "mp4")),
                width=fmt.get("width"),
                height=fmt.get("height"),
                filesize=fmt.get("filesize") or fmt.get("filesize_approx"),
                tbr=fmt.get("tbr"),
                has_audio=has_audio,
                has_video=has_video,
                headers=fmt_headers,
            )
        )

    # Prefer highest resolution, with progressive MP4 (range-accelerated) over HLS at equal height
    options.sort(
        key=lambda o: (
            o.height or 0,
            1 if o.stream_type == "mp4" else 0,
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

    is_hls_ext = path.endswith(DIRECT_HLS_EXTS)
    is_video_ext = path.endswith(DIRECT_VIDEO_EXTS)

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

    return ResolvedMedia(
        title=str(info.get("title") or "VK Video"),
        source_url=cleaned,
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        uploader=info.get("uploader") or info.get("channel"),
        formats=options,
        recommended_format_id=options[0].format_id,
    )
