"""Parallel HTTP Range prefetching accelerator for progressive video streams."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp
from aiohttp import web


DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_CONCURRENCY = 8
DEFAULT_LOOKAHEAD_CHUNKS = 32  # 32 MiB ahead
DEFAULT_MAX_CACHE_CHUNKS = 128  # 128 MiB in-memory LRU cache
CHUNK_RETRIES = 3


def parse_range_header(header: str | None, total_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header (bytes=start-end) into an inclusive (start, end) tuple."""
    if not header or total_size <= 0:
        return None
    header = header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    start_str = start_str.strip()
    end_str = end_str.strip()

    if not start_str and not end_str:
        return None

    if not start_str:
        # Suffix byte range: bytes=-500
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, total_size - suffix_len)
        end = total_size - 1
        return start, end

    start = int(start_str)
    if start >= total_size or start < 0:
        return None

    if not end_str:
        end = total_size - 1
    else:
        end = min(int(end_str), total_size - 1)
        if end < start:
            return None
    return start, end


class ThroughputTracker:
    """Sliding-window throughput estimator in bytes per second."""

    def __init__(self, window_seconds: float = 4.0) -> None:
        self._window = window_seconds
        self._samples: list[tuple[float, int]] = []

    def record(self, num_bytes: int) -> None:
        if num_bytes <= 0:
            return
        now = time.monotonic()
        self._samples.append((now, num_bytes))
        self._prune(now)

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.pop(0)

    def bps(self) -> float:
        now = time.monotonic()
        self._prune(now)
        if not self._samples:
            return 0.0
        total = sum(n for _, n in self._samples)
        elapsed = max(now - self._samples[0][0], 0.25)
        return total / elapsed


class RangeStreamSession:
    """Accelerates progressive HTTP video playback using parallel Range requests and lookahead caching."""

    def __init__(
        self,
        session_id: str,
        url: str,
        client: aiohttp.ClientSession,
        headers: dict[str, str] | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        lookahead_chunks: int = DEFAULT_LOOKAHEAD_CHUNKS,
        max_cache_chunks: int = DEFAULT_MAX_CACHE_CHUNKS,
    ) -> None:
        self.session_id = session_id
        self.url = url
        self._client = client
        self._headers = dict(headers or {})
        self.concurrency = max(1, min(16, concurrency))
        self.chunk_size = chunk_size
        self.lookahead_chunks = max(4, min(128, lookahead_chunks))
        self.max_cache_chunks = max(self.lookahead_chunks + 8, max_cache_chunks)

        self._semaphore = asyncio.Semaphore(self.concurrency)
        self._cache: OrderedDict[int, bytes] = OrderedDict()
        self._inflight: dict[int, asyncio.Task[bytes]] = {}
        self._prefetch_tasks: set[asyncio.Task[Any]] = set()
        self._probe_lock = asyncio.Lock()

        self.probed = False
        self.total_size: int | None = None
        self.content_type: str = "video/mp4"
        self.supports_ranges: bool = False
        self.last_cursor_chunk: int = 0

        # Telemetry
        self.bytes_fetched = 0
        self.bytes_served = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.active_workers = 0
        self._throughput = ThroughputTracker()
        self._closed = False

    async def probe(self) -> None:
        """Discover content length, MIME type, and HTTP Range support."""
        if self.probed:
            return
        async with self._probe_lock:
            if self.probed:
                return

            # Try HEAD first
            try:
                async with self._client.head(
                    self.url, headers=self._headers, allow_redirects=True
                ) as resp:
                    if resp.status < 400:
                        ct = resp.headers.get("Content-Type")
                        if ct:
                            self.content_type = ct.split(";")[0].strip()
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            self.total_size = int(cl)
                        ar = resp.headers.get("Accept-Ranges", "").lower()
                        if "bytes" in ar:
                            self.supports_ranges = True
            except aiohttp.ClientError:
                pass

            # Verify Range support and total size with a 1-byte range probe if needed
            if not self.supports_ranges or self.total_size is None:
                probe_headers = {**self._headers, "Range": "bytes=0-0"}
                async with self._client.get(
                    self.url, headers=probe_headers, allow_redirects=True
                ) as resp:
                    if resp.status == 206:
                        self.supports_ranges = True
                        cr = resp.headers.get("Content-Range", "")
                        if "/" in cr:
                            total_part = cr.rsplit("/", 1)[-1].strip()
                            if total_part.isdigit():
                                self.total_size = int(total_part)
                        ct = resp.headers.get("Content-Type")
                        if ct:
                            self.content_type = ct.split(";")[0].strip()
                    elif resp.status == 200:
                        ct = resp.headers.get("Content-Type")
                        if ct:
                            self.content_type = ct.split(";")[0].strip()
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            self.total_size = int(cl)

            self.probed = True

    @property
    def num_chunks(self) -> int:
        if not self.total_size:
            return 0
        return (self.total_size + self.chunk_size - 1) // self.chunk_size

    def _put_cache(self, chunk_idx: int, data: bytes) -> None:
        if chunk_idx in self._cache:
            self._cache.move_to_end(chunk_idx)
            return
        self._cache[chunk_idx] = data
        while len(self._cache) > self.max_cache_chunks:
            # Prefer evicting chunks furthest behind current cursor, else oldest
            oldest_key = next(iter(self._cache))
            if oldest_key >= self.last_cursor_chunk and len(self._cache) > 1:
                # Find any chunk strictly behind cursor
                behind = [k for k in self._cache if k < self.last_cursor_chunk]
                if behind:
                    self._cache.pop(behind[0], None)
                    continue
            self._cache.popitem(last=False)

    async def _fetch_chunk_from_upstream(self, chunk_idx: int) -> bytes:
        assert self.total_size is not None
        start = chunk_idx * self.chunk_size
        end = min(start + self.chunk_size - 1, self.total_size - 1)
        req_headers = {**self._headers, "Range": f"bytes={start}-{end}"}

        last_err: Exception | None = None
        for attempt in range(CHUNK_RETRIES):
            if self._closed:
                raise asyncio.CancelledError()
            try:
                async with self._semaphore:
                    self.active_workers += 1
                    try:
                        async with self._client.get(
                            self.url, headers=req_headers, allow_redirects=True
                        ) as resp:
                            if resp.status not in (200, 206):
                                raise web.HTTPBadGateway(
                                    text=f"Upstream returned status {resp.status} for chunk {chunk_idx}"
                                )
                            data = await resp.read()
                            # If server ignored Range and returned 200 for a small file
                            if resp.status == 200 and len(data) > (end - start + 1):
                                data = data[start : end + 1]
                            self.bytes_fetched += len(data)
                            self._throughput.record(len(data))
                            self._put_cache(chunk_idx, data)
                            return data
                    finally:
                        self.active_workers = max(0, self.active_workers - 1)
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                last_err = err
                if attempt < CHUNK_RETRIES - 1:
                    await asyncio.sleep(0.25 * (2**attempt))

        raise web.HTTPBadGateway(text=f"Failed to fetch chunk {chunk_idx}: {last_err}")

    async def get_chunk(self, chunk_idx: int, *, is_prefetch: bool = False) -> bytes:
        if chunk_idx in self._cache:
            self._cache.move_to_end(chunk_idx)
            if not is_prefetch:
                self.cache_hits += 1
            return self._cache[chunk_idx]

        if not is_prefetch:
            self.cache_misses += 1

        task = self._inflight.get(chunk_idx)
        if task is None:
            task = asyncio.create_task(self._fetch_chunk_from_upstream(chunk_idx))
            self._inflight[chunk_idx] = task
            task.add_done_callback(lambda _t, idx=chunk_idx: self._inflight.pop(idx, None))

        return await asyncio.shield(task)

    def schedule_prefetch(self, start_chunk: int) -> None:
        """Schedule parallel background prefetching ahead of start_chunk."""
        if self._closed or not self.supports_ranges or not self.total_size:
            return
        self.last_cursor_chunk = start_chunk
        max_chunk = min(self.num_chunks, start_chunk + self.lookahead_chunks + 1)
        for idx in range(start_chunk + 1, max_chunk):
            if idx in self._cache or idx in self._inflight:
                continue
            task = asyncio.create_task(self.get_chunk(idx, is_prefetch=True))
            self._prefetch_tasks.add(task)
            task.add_done_callback(self._on_prefetch_done)

    def _on_prefetch_done(self, task: asyncio.Task[Any]) -> None:
        self._prefetch_tasks.discard(task)
        if not task.cancelled():
            # Consume exception to prevent unhandled task exception warnings
            task.exception()

    async def handle_request(self, request: web.Request) -> web.StreamResponse:
        """Serve HTTP GET/HEAD with accelerated byte-range streaming."""
        await self.probe()

        if not self.supports_ranges or self.total_size is None:
            return await self._handle_passthrough(request)

        range_header = request.headers.get("Range")
        if range_header:
            parsed = parse_range_header(range_header, self.total_size)
            if parsed is None:
                return web.Response(
                    status=416,
                    headers={
                        "Content-Range": f"bytes */{self.total_size}",
                        "Accept-Ranges": "bytes",
                    },
                )
            start, end = parsed
            status = 206
        else:
            start = 0
            end = self.total_size - 1
            status = 200

        length = end - start + 1
        headers = {
            "Content-Type": self.content_type,
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{self.total_size}"

        if request.method == "HEAD":
            return web.Response(status=status, headers=headers)

        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)

        start_chunk = start // self.chunk_size
        end_chunk = end // self.chunk_size
        self.schedule_prefetch(start_chunk)

        pos = start
        try:
            for chunk_idx in range(start_chunk, end_chunk + 1):
                if self._closed:
                    break
                # Keep lookahead sliding forward during sequential playback
                if chunk_idx > start_chunk and (chunk_idx - start_chunk) % 2 == 0:
                    self.schedule_prefetch(chunk_idx)

                chunk_data = await self.get_chunk(chunk_idx, is_prefetch=False)
                chunk_origin = chunk_idx * self.chunk_size
                slice_start = max(0, pos - chunk_origin)
                slice_end = min(len(chunk_data), end - chunk_origin + 1)
                if slice_start < slice_end:
                    view = memoryview(chunk_data)[slice_start:slice_end]
                    await response.write(view)
                    written = slice_end - slice_start
                    self.bytes_served += written
                    pos += written
        except (ConnectionResetError, asyncio.CancelledError):
            pass

        try:
            await response.write_eof()
        except ConnectionResetError:
            pass
        return response

    async def _handle_passthrough(self, request: web.Request) -> web.StreamResponse:
        """Fallback passthrough if upstream does not support HTTP Range requests."""
        if request.method == "HEAD":
            headers = {"Content-Type": self.content_type}
            if self.total_size is not None:
                headers["Content-Length"] = str(self.total_size)
            return web.Response(status=200, headers=headers)

        async with self._client.get(self.url, headers=self._headers, allow_redirects=True) as upstream:
            resp_headers = {
                "Content-Type": upstream.headers.get("Content-Type", self.content_type),
                "Cache-Control": "no-store",
            }
            if "Content-Length" in upstream.headers:
                resp_headers["Content-Length"] = upstream.headers["Content-Length"]
            response = web.StreamResponse(status=upstream.status, headers=resp_headers)
            await response.prepare(request)
            async for chunk in upstream.content.iter_chunked(256 * 1024):
                self.bytes_fetched += len(chunk)
                self._throughput.record(len(chunk))
                await response.write(chunk)
                self.bytes_served += len(chunk)
            await response.write_eof()
            return response

    def stats(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "mode": "mp4-range",
            "hostname": urlparse(self.url).hostname or "",
            "total_size": self.total_size,
            "supports_ranges": self.supports_ranges,
            "concurrency": self.concurrency,
            "chunk_size": self.chunk_size,
            "lookahead_mb": round((self.lookahead_chunks * self.chunk_size) / (1024 * 1024), 1),
            "cached_chunks": len(self._cache),
            "cached_mb": round((len(self._cache) * self.chunk_size) / (1024 * 1024), 1),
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
