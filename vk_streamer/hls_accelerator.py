"""Parallel HLS (.m3u8) playlist proxy and segment prefetcher."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import aiohttp
from aiohttp import web

from vk_streamer.range_accelerator import ThroughputTracker


DEFAULT_HLS_CONCURRENCY = 8
DEFAULT_HLS_LOOKAHEAD = 10
DEFAULT_HLS_CACHE_ITEMS = 96
SEGMENT_RETRIES = 3

URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


class HlsStreamSession:
    """Rewrites HLS playlists through the local proxy and pre-fetches upcoming segments in parallel."""

    def __init__(
        self,
        session_id: str,
        url: str,
        client: aiohttp.ClientSession,
        headers: dict[str, str] | None = None,
        concurrency: int = DEFAULT_HLS_CONCURRENCY,
        lookahead_segments: int = DEFAULT_HLS_LOOKAHEAD,
        max_cache_items: int = DEFAULT_HLS_CACHE_ITEMS,
        audio_url: str | None = None,
        audio_headers: dict[str, str] | None = None,
        width: int | None = None,
        height: int | None = None,
        bandwidth: int | None = None,
    ) -> None:
        self.session_id = session_id
        self.url = url
        self.audio_url = audio_url
        self._client = client
        self._headers = dict(headers or {})
        self._audio_headers = dict(audio_headers or headers or {})
        self.width = width
        self.height = height
        self.bandwidth = bandwidth
        self.concurrency = max(1, min(16, concurrency))
        self.lookahead_segments = max(2, min(40, lookahead_segments))
        min_cache = self.lookahead_segments * (2 if audio_url else 1) + 24
        self.max_cache_items = max(min_cache, max_cache_items)

        self._semaphore = asyncio.Semaphore(self.concurrency)
        # url -> (bytes, content_type)
        self._cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[tuple[bytes, str]]] = {}
        self._prefetch_tasks: set[asyncio.Task[Any]] = set()
        # Ordered segment URLs per media playlist, plus reverse index segment_url -> (playlist_url, idx)
        self._segment_index: dict[str, tuple[list[str], int]] = {}
        self._url_headers: dict[str, dict[str, str]] = {}

        # Telemetry
        self.bytes_fetched = 0
        self.bytes_served = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.active_workers = 0
        self._throughput = ThroughputTracker()
        self._closed = False

    def _headers_for(self, target_url: str) -> dict[str, str]:
        if target_url in self._url_headers:
            return self._url_headers[target_url]
        if self.audio_url and target_url == self.audio_url:
            return self._audio_headers
        return self._headers

    def _build_master_playlist(self) -> str:
        assert self.audio_url is not None
        bw = self.bandwidth or 4_000_000
        res_attr = f",RESOLUTION={self.width}x{self.height}" if (self.width and self.height) else ""
        audio_proxy = self._proxy_url(self.audio_url)
        video_proxy = self._proxy_url(self.url)
        return (
            "#EXTM3U\n"
            "#EXT-X-VERSION:4\n"
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Default",DEFAULT=YES,AUTOSELECT=YES,URI="{audio_proxy}"\n'
            f'#EXT-X-STREAM-INF:BANDWIDTH={bw}{res_attr},AUDIO="audio"\n'
            f"{video_proxy}\n"
        )

    def _proxy_url(self, target_url: str) -> str:
        return f"/api/stream/{self.session_id}/hls?u={quote(target_url, safe='')}"

    def _rewrite_playlist(self, text: str, base_url: str, *, track_headers: dict[str, str] | None = None) -> str:
        """Rewrite all playlist/segment/map/key URIs to route through our local proxy."""
        lines = text.splitlines()
        out: list[str] = []
        segments: list[str] = []
        hdrs = track_headers if track_headers is not None else self._headers

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                out.append(raw_line)
                continue

            if line.startswith("#"):
                # Rewrite URI="..." attributes inside tags like #EXT-X-KEY, #EXT-X-MAP, #EXT-X-MEDIA
                if 'URI="' in line:
                    def _replace_uri(match: re.Match[str]) -> str:
                        abs_uri = urljoin(base_url, match.group(1))
                        self._url_headers[abs_uri] = hdrs
                        return f'URI="{self._proxy_url(abs_uri)}"'

                    out.append(URI_ATTR_RE.sub(_replace_uri, line))
                else:
                    out.append(raw_line)
                continue

            abs_uri = urljoin(base_url, line)
            self._url_headers[abs_uri] = hdrs
            # Only track non-playlist media segments for lookahead prefetching
            if ".m3u8" not in urlparse(abs_uri).path.lower():
                segments.append(abs_uri)
            out.append(self._proxy_url(abs_uri))

        for idx, seg_url in enumerate(segments):
            self._segment_index[seg_url] = (segments, idx)

        if segments:
            self._schedule_prefetch_from(segments, -1)

        return "\n".join(out) + "\n"

    def _put_cache(self, url: str, value: tuple[bytes, str]) -> None:
        if url in self._cache:
            self._cache.move_to_end(url)
            return
        self._cache[url] = value
        while len(self._cache) > self.max_cache_items:
            self._cache.popitem(last=False)

    async def _fetch_binary(self, target_url: str) -> tuple[bytes, str]:
        last_err: Exception | None = None
        for attempt in range(SEGMENT_RETRIES):
            if self._closed:
                raise asyncio.CancelledError()
            try:
                async with self._semaphore:
                    self.active_workers += 1
                    try:
                        async with self._client.get(
                            target_url, headers=self._headers_for(target_url), allow_redirects=True
                        ) as resp:
                            if resp.status >= 400:
                                raise web.HTTPBadGateway(
                                    text=f"Upstream returned {resp.status} for {target_url}"
                                )
                            data = await resp.read()
                            ct = resp.headers.get("Content-Type", "application/octet-stream")
                            self.bytes_fetched += len(data)
                            self._throughput.record(len(data))
                            self._put_cache(target_url, (data, ct))
                            return data, ct
                    finally:
                        self.active_workers = max(0, self.active_workers - 1)
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                last_err = err
                if attempt < SEGMENT_RETRIES - 1:
                    await asyncio.sleep(0.25 * (2**attempt))

        raise web.HTTPBadGateway(text=f"Failed to fetch segment: {last_err}")

    async def get_segment(self, target_url: str, *, is_prefetch: bool = False) -> tuple[bytes, str]:
        if target_url in self._cache:
            self._cache.move_to_end(target_url)
            if not is_prefetch:
                self.cache_hits += 1
            return self._cache[target_url]

        if not is_prefetch:
            self.cache_misses += 1

        task = self._inflight.get(target_url)
        if task is None:
            task = asyncio.create_task(self._fetch_binary(target_url))
            self._inflight[target_url] = task
            task.add_done_callback(lambda _t, u=target_url: self._inflight.pop(u, None))

        return await asyncio.shield(task)

    def _schedule_prefetch_from(self, segments: list[str], current_idx: int) -> None:
        if self._closed:
            return
        end_idx = min(len(segments), current_idx + 1 + self.lookahead_segments)
        for i in range(current_idx + 1, end_idx):
            seg_url = segments[i]
            if seg_url in self._cache or seg_url in self._inflight:
                continue
            task = asyncio.create_task(self.get_segment(seg_url, is_prefetch=True))
            self._prefetch_tasks.add(task)
            task.add_done_callback(self._on_prefetch_done)

    def _on_prefetch_done(self, task: asyncio.Task[Any]) -> None:
        self._prefetch_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def handle_request(self, request: web.Request) -> web.Response:
        query_url = request.query.get("u")
        if self.audio_url and not query_url:
            body = self._build_master_playlist().encode("utf-8")
            self.bytes_served += len(body)
            return web.Response(
                body=body,
                content_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store"},
            )

        target_url = query_url or self.url
        parsed = urlparse(target_url)
        is_playlist = (
            target_url == self.url
            or (self.audio_url is not None and target_url == self.audio_url)
            or parsed.path.lower().endswith(".m3u8")
        )
        track_headers = self._headers_for(target_url)

        if not is_playlist:
            # Check if cached first or if content type looks like playlist
            if target_url in self._segment_index:
                segments, idx = self._segment_index[target_url]
                self._schedule_prefetch_from(segments, idx)
            data, ct = await self.get_segment(target_url, is_prefetch=False)
            if "mpegurl" in ct.lower() or data.lstrip().startswith(b"#EXTM3U"):
                rewritten = self._rewrite_playlist(
                    data.decode("utf-8", errors="replace"), target_url, track_headers=track_headers
                )
                return web.Response(
                    text=rewritten,
                    content_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store"},
                )
            self.bytes_served += len(data)
            return web.Response(
                body=data,
                headers={
                    "Content-Type": ct,
                    "Cache-Control": "no-store",
                },
            )

        # Fetch playlist live (do not stale-cache playlists in case of live/refreshing URLs)
        async with self._client.get(target_url, headers=track_headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                raise web.HTTPBadGateway(text=f"Upstream returned {resp.status} for playlist")
            raw = await resp.read()
            final_url = str(resp.url)
            self.bytes_fetched += len(raw)

        text = raw.decode("utf-8", errors="replace")
        if text.lstrip().startswith("#EXTM3U"):
            rewritten = self._rewrite_playlist(text, final_url, track_headers=track_headers)
            body = rewritten.encode("utf-8")
            self.bytes_served += len(body)
            return web.Response(
                body=body,
                content_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store"},
            )

        ct = resp.headers.get("Content-Type", "application/octet-stream")
        self.bytes_served += len(raw)
        return web.Response(body=raw, headers={"Content-Type": ct, "Cache-Control": "no-store"})

    def stats(self) -> dict[str, Any]:
        cached_bytes = sum(len(v[0]) for v in self._cache.values())
        return {
            "session_id": self.session_id,
            "mode": "hls-prefetch",
            "hostname": urlparse(self.url).hostname or "",
            "total_size": None,
            "supports_ranges": False,
            "concurrency": self.concurrency,
            "lookahead_segments": self.lookahead_segments,
            "cached_chunks": len(self._cache),
            "cached_mb": round(cached_bytes / (1024 * 1024), 1),
            "active_workers": self.active_workers,
            "bytes_fetched": self.bytes_fetched,
            "bytes_served": self.bytes_served,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "throughput_bps": round(self._throughput.bps()),
        }

    async def close(self) -> None:
        self._closed = True
        for task in list(self._prefetch_tasks):
            task.cancel()
        for task in list(self._inflight.values()):
            task.cancel()
        self._cache.clear()
