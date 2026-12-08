"""Multi-connection video downloader for progressive MP4 and HLS (.m3u8) streams."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any
from urllib.parse import urljoin, urlparse
import uuid

import aiohttp

from vk_streamer.platform_utils import find_ffmpeg, subprocess_env
from vk_streamer.range_accelerator import ThroughputTracker


DEFAULT_DOWNLOAD_CHUNK_SIZE = 2 * 1024 * 1024  # 2 MiB
MAX_RETRIES = 4
URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")


def sanitize_filename(name: str, ext: str = "mp4") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .")
    if not cleaned:
        cleaned = "vk_video"
    cleaned = cleaned[:120]
    if not cleaned.lower().endswith(f".{ext.lower()}"):
        cleaned = f"{cleaned}.{ext}"
    return cleaned


def unique_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


@dataclass
class DownloadJob:
    job_id: str
    title: str
    url: str
    stream_type: str
    output_path: Path
    concurrency: int
    audio_url: str | None = None
    audio_stream_type: str | None = None
    status: str = "queued"  # queued | downloading | muxing | completed | failed | cancelled
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    segments_done: int = 0
    segments_total: int | None = None
    error: str | None = None
    created_at: float = 0.0
    finished_at: float | None = None

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = time.time()
        self._throughput = ThroughputTracker(window_seconds=4.0)
        self._task: asyncio.Task[Any] | None = None

    def record_bytes(self, n: int) -> None:
        self.downloaded_bytes += n
        self._throughput.record(n)

    def to_dict(self) -> dict[str, Any]:
        speed_bps = round(self._throughput.bps()) if self.status == "downloading" else 0
        progress_pct: float | None = None
        eta_seconds: float | None = None

        if self.total_bytes and self.total_bytes > 0:
            progress_pct = min(100.0, round((self.downloaded_bytes / self.total_bytes) * 100, 1))
            if speed_bps > 0 and self.status == "downloading":
                remaining = max(0, self.total_bytes - self.downloaded_bytes)
                eta_seconds = round(remaining / speed_bps, 1)
        elif self.segments_total and self.segments_total > 0:
            progress_pct = min(100.0, round((self.segments_done / self.segments_total) * 100, 1))

        if self.status == "completed":
            progress_pct = 100.0
            eta_seconds = 0.0

        return {
            "job_id": self.job_id,
            "title": self.title,
            "stream_type": self.stream_type,
            "filename": self.output_path.name,
            "output_path": str(self.output_path),
            "concurrency": self.concurrency,
            "status": self.status,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "segments_done": self.segments_done,
            "segments_total": self.segments_total,
            "progress_pct": progress_pct,
            "speed_bps": speed_bps,
            "eta_seconds": eta_seconds,
            "error": self.error,
        }


class DownloadManager:
    """Orchestrates parallel MP4 and HLS file downloads to disk."""

    def __init__(self, client: aiohttp.ClientSession, download_dir: Path | None = None) -> None:
        self._client = client
        self.download_dir = download_dir or (Path.home() / "Downloads" / "vk-streamer")
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, DownloadJob] = {}

    def list_jobs(self) -> list[dict[str, Any]]:
        return [
            job.to_dict()
            for job in sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)
        ]

    def start_download(
        self,
        title: str,
        url: str,
        stream_type: str,
        headers: dict[str, str] | None = None,
        concurrency: int = 8,
        audio_url: str | None = None,
        audio_stream_type: str | None = None,
        audio_headers: dict[str, str] | None = None,
        ext: str = "mp4",
    ) -> DownloadJob:
        resolved_ext = ext.lower().lstrip(".")
        if resolved_ext not in ("mp4", "webm", "mkv", "mov", "m4v") or stream_type == "hls":
            resolved_ext = "mp4"
        safe_name = sanitize_filename(title, ext=resolved_ext)
        output_path = unique_path(self.download_dir, safe_name)
        job_id = uuid.uuid4().hex[:10]
        job = DownloadJob(
            job_id=job_id,
            title=title,
            url=url,
            stream_type=stream_type,
            output_path=output_path,
            concurrency=max(1, min(16, concurrency)),
            audio_url=audio_url,
            audio_stream_type=audio_stream_type,
        )
        self.jobs[job_id] = job
        job._task = asyncio.create_task(
            self._run_job(job, dict(headers or {}), dict(audio_headers or headers or {}))
        )
        return job

    async def cancel_job(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job:
            return False
        if job._task and not job._task.done():
            job.status = "cancelled"
            job._task.cancel()
        return True

    async def _run_job(
        self, job: DownloadJob, headers: dict[str, str], audio_headers: dict[str, str]
    ) -> None:
        job.status = "downloading"
        try:
            if job.audio_url:
                await self._download_and_mux_pair(job, headers, audio_headers)
            elif job.stream_type == "hls":
                await self._download_hls(job, headers)
            else:
                await self._download_mp4(job, headers)
            if job.status != "cancelled":
                job.status = "completed"
                job.finished_at = time.time()
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.finished_at = time.time()
        except Exception as err:
            job.status = "failed"
            job.error = str(err)
            job.finished_at = time.time()

    async def _download_mp4(self, job: DownloadJob, headers: dict[str, str]) -> None:
        semaphore = asyncio.Semaphore(job.concurrency)
        await self._download_mp4_to_path(
            job, job.url, headers, job.output_path, semaphore=semaphore
        )

    async def _download_mp4_to_path(
        self,
        job: DownloadJob,
        url: str,
        headers: dict[str, str],
        dest_path: Path,
        *,
        semaphore: asyncio.Semaphore,
    ) -> None:
        total_size: int | None = None
        supports_ranges = False

        probe_headers = {**headers, "Range": "bytes=0-0"}
        async with self._client.get(url, headers=probe_headers, allow_redirects=True) as resp:
            if resp.status == 206:
                supports_ranges = True
                cr = resp.headers.get("Content-Range", "")
                if "/" in cr:
                    total_part = cr.rsplit("/", 1)[-1].strip()
                    if total_part.isdigit():
                        total_size = int(total_part)
            elif resp.status == 200:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_size = int(cl)
            elif resp.status >= 400:
                raise RuntimeError(f"Upstream returned HTTP {resp.status}")

        if total_size is not None:
            job.total_bytes = (job.total_bytes or 0) + total_size
        part_path = dest_path.with_suffix(dest_path.suffix + ".part")

        if not supports_ranges or not total_size or total_size <= DEFAULT_DOWNLOAD_CHUNK_SIZE:
            # Single-connection fallback
            async with self._client.get(url, headers=headers, allow_redirects=True) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Upstream returned HTTP {resp.status}")
                with part_path.open("wb") as f:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        f.write(chunk)
                        job.record_bytes(len(chunk))
            part_path.rename(dest_path)
            return

        # Pre-allocate .part file and download byte ranges concurrently
        chunk_size = DEFAULT_DOWNLOAD_CHUNK_SIZE
        ranges = [
            (start, min(start + chunk_size - 1, total_size - 1))
            for start in range(0, total_size, chunk_size)
        ]

        with part_path.open("wb") as f:
            f.truncate(total_size)

        file_lock = asyncio.Lock()

        try:
            with part_path.open("r+b") as fh:
                async def _fetch_range(start: int, end: int) -> None:
                    req_headers = {**headers, "Range": f"bytes={start}-{end}"}
                    last_err: Exception | None = None
                    for attempt in range(MAX_RETRIES):
                        try:
                            async with semaphore:
                                async with self._client.get(
                                    url, headers=req_headers, allow_redirects=True
                                ) as resp:
                                    if resp.status not in (200, 206):
                                        raise RuntimeError(f"HTTP {resp.status} for range {start}-{end}")
                                    data = await resp.read()
                                    if resp.status == 200 and len(data) > (end - start + 1):
                                        data = data[start : end + 1]
                                    async with file_lock:
                                        fh.seek(start)
                                        fh.write(data)
                                    job.record_bytes(len(data))
                                    return
                        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as err:
                            last_err = err
                            if attempt < MAX_RETRIES - 1:
                                await asyncio.sleep(0.3 * (2**attempt))
                    raise RuntimeError(f"Failed range {start}-{end}: {last_err}")

                await asyncio.gather(*(_fetch_range(s, e) for s, e in ranges))

            part_path.rename(dest_path)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

    async def _fetch_text(self, url: str, headers: dict[str, str]) -> tuple[str, str]:
        async with self._client.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status} fetching playlist {url}")
            text = (await resp.read()).decode("utf-8", errors="replace")
            return text, str(resp.url)

    async def _resolve_hls_media_playlist(
        self, url: str, headers: dict[str, str]
    ) -> tuple[str, str]:
        text, final_url = await self._fetch_text(url, headers)
        if "#EXT-X-STREAM-INF" not in text:
            return text, final_url

        # Pick highest-bandwidth variant stream
        lines = text.splitlines()
        best_bw = -1
        best_uri: str | None = None
        for idx, raw in enumerate(lines):
            line = raw.strip()
            if line.startswith("#EXT-X-STREAM-INF"):
                m = BANDWIDTH_RE.search(line)
                bw = int(m.group(1)) if m else 0
                if idx + 1 < len(lines):
                    next_line = lines[idx + 1].strip()
                    if next_line and not next_line.startswith("#") and bw >= best_bw:
                        best_bw = bw
                        best_uri = urljoin(final_url, next_line)

        if not best_uri:
            raise RuntimeError("No media variant playlist found in HLS master playlist.")
        return await self._fetch_text(best_uri, headers)

    async def _download_hls_to_raw(
        self,
        job: DownloadJob,
        url: str,
        headers: dict[str, str],
        tmp_path: Path,
        prefix: str,
        *,
        semaphore: asyncio.Semaphore,
    ) -> tuple[Path, bool, str]:
        playlist_text, base_url = await self._resolve_hls_media_playlist(url, headers)

        init_url: str | None = None
        segment_urls: list[str] = []
        for raw in playlist_text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-MAP"):
                m = URI_ATTR_RE.search(line)
                if m:
                    init_url = urljoin(base_url, m.group(1))
                continue
            if line.startswith("#"):
                continue
            segment_urls.append(urljoin(base_url, line))

        if not segment_urls:
            raise RuntimeError("HLS playlist contained no downloadable segments.")

        job.segments_total = (job.segments_total or 0) + len(segment_urls)

        async def _fetch_file(seg_url: str, dest: Path, count_segment: bool) -> None:
            last_err: Exception | None = None
            for attempt in range(MAX_RETRIES):
                try:
                    async with semaphore:
                        async with self._client.get(
                            seg_url, headers=headers, allow_redirects=True
                        ) as resp:
                            if resp.status >= 400:
                                raise RuntimeError(f"HTTP {resp.status} for {seg_url}")
                            data = await resp.read()
                            dest.write_bytes(data)
                            job.record_bytes(len(data))
                            if count_segment:
                                job.segments_done += 1
                            return
                except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as err:
                    last_err = err
                    if attempt < MAX_RETRIES - 1:
                        await asyncio.sleep(0.3 * (2**attempt))
            raise RuntimeError(f"Failed segment {seg_url}: {last_err}")

        tasks: list[asyncio.Task[Any]] = []
        init_file: Path | None = None
        if init_url:
            init_file = tmp_path / f"{prefix}_init.mp4"
            tasks.append(asyncio.create_task(_fetch_file(init_url, init_file, False)))

        seg_files: list[Path] = []
        for idx, seg_url in enumerate(segment_urls):
            ext = Path(urlparse(seg_url).path).suffix or ".ts"
            seg_file = tmp_path / f"{prefix}_seg_{idx:05d}{ext}"
            seg_files.append(seg_file)
            tasks.append(asyncio.create_task(_fetch_file(seg_url, seg_file, True)))

        await asyncio.gather(*tasks)

        raw_joined = tmp_path / f"{prefix}_joined.bin"
        with raw_joined.open("wb") as out_f:
            if init_file and init_file.exists():
                out_f.write(init_file.read_bytes())
            for seg_file in seg_files:
                out_f.write(seg_file.read_bytes())

        return raw_joined, (init_file is not None), seg_files[0].suffix.lower()

    async def _run_ffmpeg_mux(self, inputs: list[Path], output_path: Path) -> None:
        ffmpeg_bin = find_ffmpeg()
        if not ffmpeg_bin:
            raise RuntimeError("ffmpeg is required to mux downloaded streams.")

        cmd: list[str] = [ffmpeg_bin, "-y"]
        for inp in inputs:
            cmd.extend(["-i", str(inp)])
        cmd.extend(["-c", "copy"])
        if output_path.suffix.lower() in (".mp4", ".m4v", ".mov"):
            cmd.extend(["-movflags", "+faststart"])
        part_out = output_path.with_name(f".{output_path.stem}.mux{output_path.suffix}")
        cmd.append(str(part_out))

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=subprocess_env(),
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            part_out.unlink(missing_ok=True)
            raise RuntimeError(
                f"ffmpeg mux failed: {stderr.decode('utf-8', errors='replace')[-400:]}"
            )
        part_out.rename(output_path)

    async def _download_hls(self, job: DownloadJob, headers: dict[str, str]) -> None:
        semaphore = asyncio.Semaphore(job.concurrency)
        with tempfile.TemporaryDirectory(prefix="vk_hls_") as tmpdir:
            tmp_path = Path(tmpdir)
            raw_joined, has_init, first_ext = await self._download_hls_to_raw(
                job, job.url, headers, tmp_path, "media", semaphore=semaphore
            )
            job.status = "muxing"
            if find_ffmpeg():
                await self._run_ffmpeg_mux([raw_joined], job.output_path)
            else:
                if not has_init and first_ext == ".ts":
                    job.output_path = job.output_path.with_suffix(".ts")
                shutil.move(str(raw_joined), str(job.output_path))

    async def _download_and_mux_pair(
        self, job: DownloadJob, headers: dict[str, str], audio_headers: dict[str, str]
    ) -> None:
        assert job.audio_url is not None
        if not find_ffmpeg():
            raise RuntimeError("ffmpeg is required to mux separate video and audio streams.")

        semaphore = asyncio.Semaphore(job.concurrency)
        audio_type = (job.audio_stream_type or job.stream_type).lower()

        with tempfile.TemporaryDirectory(prefix="velostream_pair_") as tmpdir:
            tmp_path = Path(tmpdir)

            async def _fetch_track(
                url: str, stype: str, hdrs: dict[str, str], prefix: str
            ) -> Path:
                if stype == "hls":
                    raw_path, _, _ = await self._download_hls_to_raw(
                        job, url, hdrs, tmp_path, prefix, semaphore=semaphore
                    )
                    return raw_path
                track_path = tmp_path / f"{prefix}.bin"
                await self._download_mp4_to_path(
                    job, url, hdrs, track_path, semaphore=semaphore
                )
                return track_path

            video_path, audio_path = await asyncio.gather(
                _fetch_track(job.url, job.stream_type, headers, "video"),
                _fetch_track(job.audio_url, audio_type, audio_headers, "audio"),
            )

            job.status = "muxing"
            await self._run_ffmpeg_mux([video_path, audio_path], job.output_path)

    async def close(self) -> None:
        for job in self.jobs.values():
            if job._task and not job._task.done():
                job._task.cancel()
