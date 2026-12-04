"""Rolling audio transcription/translation (Russian -> English) and TTS dubbing engine."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any

import aiohttp
import edge_tts

from vk_streamer.platform_utils import find_ffmpeg, find_whisper_cli, subprocess_env


MODELS_DIR = Path.home() / ".cache" / "vk-streamer" / "models"
MODEL_SPECS: dict[str, dict[str, Any]] = {
    "small-q5_1": {
        "filename": "ggml-small-q5_1.bin",
        "url": "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin",
        "label": "Whisper Small Q5 (181 MB · Recommended)",
        "min_bytes": 180_000_000,
    },
    "base-q5_1": {
        "filename": "ggml-base-q5_1.bin",
        "url": "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base-q5_1.bin",
        "label": "Whisper Base Q5 (57 MB · Fastest)",
        "min_bytes": 55_000_000,
    },
}

VOICE_OPTIONS: list[dict[str, str]] = [
    {"id": "edge:en-US-AndrewMultilingualNeural", "label": "Andrew (Neural US Male)"},
    {"id": "edge:en-US-AriaNeural", "label": "Aria (Neural US Female)"},
    {"id": "edge:en-GB-RyanNeural", "label": "Ryan (Neural UK Male)"},
    {"id": "edge:en-IN-PrabhatNeural", "label": "Prabhat (Neural IN Male)"},
    {"id": "say:Samantha", "label": "Samantha (Offline macOS US Female)"},
    {"id": "say:Daniel", "label": "Daniel (Offline macOS UK Male)"},
    {"id": "say:Rishi", "label": "Rishi (Offline macOS IN Male)"},
    {"id": "say:Karen", "label": "Karen (Offline macOS AU Female)"},
]

NOISE_MARKERS = {
    "[BLANK_AUDIO]",
    "[MUSIC]",
    "(music)",
    "[APPLAUSE]",
    "[LAUGHTER]",
    "[SILENCE]",
    "[NOISE]",
}


def clean_cue_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return ""
    if cleaned.upper() in NOISE_MARKERS or cleaned in NOISE_MARKERS:
        return ""
    return cleaned


def format_vtt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def format_srt_timestamp(seconds: float) -> str:
    return format_vtt_timestamp(seconds).replace(".", ",")


@dataclass
class TranslatedCue:
    cue_id: int
    start: float
    end: float
    text: str
    dub_path: Path | None = None
    dub_mime: str = "audio/mpeg"

    def to_dict(self, session_id: str) -> dict[str, Any]:
        return {
            "cue_id": self.cue_id,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "text": self.text,
            "dub_ready": self.dub_path is not None and self.dub_path.exists(),
            "dub_url": f"/api/translate/{session_id}/dub/{self.cue_id}",
        }


def parse_whisper_json(json_path: Path, window_offset_sec: float) -> list[tuple[float, float, str]]:
    """Parse whisper-cli JSON output into (start_sec, end_sec, text) tuples."""
    data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    entries = data.get("transcription") or []
    results: list[tuple[float, float, str]] = []
    for item in entries:
        text = clean_cue_text(str(item.get("text") or ""))
        if not text:
            continue
        offsets = item.get("offsets") or {}
        start_ms = int(offsets.get("from") or 0)
        end_ms = int(offsets.get("to") or start_ms + 1500)
        start = window_offset_sec + (start_ms / 1000.0)
        end = window_offset_sec + (max(end_ms, start_ms + 400) / 1000.0)
        results.append((start, end, text))
    return results


async def synthesize_speech(
    text: str,
    voice_id: str,
    output_dir: Path,
    stem: str,
) -> tuple[Path, str]:
    """Synthesize English speech using edge-tts (neural) with macOS say fallback."""
    output_dir.mkdir(parents=True, exist_ok=True)
    provider, _, voice_name = voice_id.partition(":")
    if not voice_name:
        provider, voice_name = "say", "Samantha"

    if provider == "edge":
        mp3_path = output_dir / f"{stem}.mp3"
        try:
            communicate = edge_tts.Communicate(text, voice_name)
            await asyncio.wait_for(communicate.save(str(mp3_path)), timeout=15)
            if mp3_path.exists() and mp3_path.stat().st_size > 0:
                return mp3_path, "audio/mpeg"
        except Exception:
            mp3_path.unlink(missing_ok=True)
            # Fall back to offline macOS voice if Edge TTS fails or is offline
            voice_name = "Samantha"

    say_bin = shutil.which("say") if sys.platform == "darwin" else None
    afconvert_bin = shutil.which("afconvert") if sys.platform == "darwin" else None

    if say_bin:
        aiff_path = output_dir / f"{stem}.aiff"
        m4a_path = output_dir / f"{stem}.m4a"
        proc = await asyncio.create_subprocess_exec(
            say_bin,
            "-v",
            voice_name,
            "-r",
            "195",
            "-o",
            str(aiff_path),
            text,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not aiff_path.exists():
            proc2 = await asyncio.create_subprocess_exec(
                say_bin,
                "-r",
                "195",
                "-o",
                str(aiff_path),
                text,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc2.communicate()
            if proc2.returncode != 0 or not aiff_path.exists():
                raise RuntimeError(f"macOS say failed: {stderr.decode('utf-8', errors='replace')}")

        if afconvert_bin:
            conv = await asyncio.create_subprocess_exec(
                afconvert_bin,
                "-f",
                "m4af",
                "-d",
                "aac",
                str(aiff_path),
                str(m4a_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await conv.communicate()
            aiff_path.unlink(missing_ok=True)
            if conv.returncode == 0 and m4a_path.exists():
                return m4a_path, "audio/mp4"

        return aiff_path, "audio/aiff"

    if sys.platform == "win32":
        wav_path = output_dir / f"{stem}.wav"
        ps_bin = shutil.which("powershell") or "powershell.exe"
        safe_text = text.replace("'", "''")
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.SetOutputToWaveFile('{str(wav_path).replace(chr(39), chr(39)*2)}'); "
            f"$s.Speak('{safe_text}'); "
            "$s.Dispose()"
        )
        proc = await asyncio.create_subprocess_exec(
            ps_bin,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            ps_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        if proc.returncode == 0 and wav_path.exists() and wav_path.stat().st_size > 100:
            return wav_path, "audio/wav"

    raise RuntimeError("No TTS engine available (edge-tts failed and no OS speech synthesizer found).")


class TranslationSession:
    """Translates Russian audio windows on the fly into English captions + dubbed audio."""

    def __init__(
        self,
        translation_id: str,
        stream_url: str,
        client: aiohttp.ClientSession,
        source_lang: str = "ru",
        model_key: str = "small-q5_1",
        voice_id: str = "edge:en-US-AndrewMultilingualNeural",
        dubbing_enabled: bool = True,
        window_seconds: int = 16,
        total_duration: float | None = None,
    ) -> None:
        self.translation_id = translation_id
        self.stream_url = stream_url
        self._client = client
        self.source_lang = source_lang or "ru"
        self.model_key = model_key if model_key in MODEL_SPECS else "small-q5_1"
        self.voice_id = voice_id
        self.dubbing_enabled = dubbing_enabled
        self.window_seconds = max(8, min(30, window_seconds))
        self.total_duration = total_duration

        self._tmpdir = Path(tempfile.mkdtemp(prefix="vk_tr_"))
        self._dub_dir = self._tmpdir / "dubs"
        self._dub_dir.mkdir(parents=True, exist_ok=True)

        self.cues: list[TranslatedCue] = []
        self._cue_by_id: dict[int, TranslatedCue] = {}
        self._next_cue_id = 1
        self._translated_windows: set[int] = set()
        self._current_window = 0
        self._seek_window: int | None = None
        self._max_windows_ahead = 8  # Don't run wildly far ahead without playhead updates, or allow continuous
        self.playhead_sec: float = 0.0

        self.status: str = "starting"  # starting | downloading_model | translating | idle | completed | failed | stopped
        self.error: str | None = None
        self.windows_done = 0
        self.translated_up_to: float = 0.0

        self._dub_semaphore = asyncio.Semaphore(3)
        self._dub_tasks: dict[int, asyncio.Task[tuple[Path, str]]] = {}
        self._warm_tasks: set[asyncio.Task[Any]] = set()
        self._wake_event = asyncio.Event()
        self._closed = False
        self._worker_task: asyncio.Task[Any] | None = None

    def start(self) -> None:
        if self._worker_task is None:
            self._worker_task = asyncio.create_task(self._run_loop())

    def update_settings(
        self,
        *,
        voice_id: str | None = None,
        dubbing_enabled: bool | None = None,
        playhead_sec: float | None = None,
        seek_sec: float | None = None,
    ) -> None:
        if voice_id and voice_id != self.voice_id:
            self.voice_id = voice_id
            # Invalidate previously synthesized clips so new voice is used going forward
            for cue in self.cues:
                cue.dub_path = None
            self._dub_tasks.clear()
        if dubbing_enabled is not None:
            self.dubbing_enabled = dubbing_enabled
        if playhead_sec is not None:
            self.playhead_sec = max(0.0, float(playhead_sec))
            self._wake_event.set()
        if seek_sec is not None:
            target_sec = max(0.0, float(seek_sec))
            self.playhead_sec = target_sec
            self._seek_window = int(target_sec // self.window_seconds)
            self._wake_event.set()

    async def _ensure_model(self) -> Path:
        spec = MODEL_SPECS[self.model_key]
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        model_path = MODELS_DIR / spec["filename"]
        min_bytes = int(spec.get("min_bytes", 1_000_000))
        if model_path.exists() and model_path.stat().st_size >= min_bytes:
            return model_path

        self.status = "downloading_model"
        part_path = model_path.with_suffix(".bin.part")
        async with self._client.get(spec["url"], allow_redirects=True) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"Failed to download Whisper model (HTTP {resp.status})")
            with part_path.open("wb") as fh:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    if self._closed:
                        raise asyncio.CancelledError()
                    fh.write(chunk)
        part_path.rename(model_path)
        return model_path

    async def _extract_audio_window(self, start_sec: float, wav_path: Path) -> bool:
        ffmpeg_bin = find_ffmpeg()
        if not ffmpeg_bin:
            raise RuntimeError("ffmpeg is required for live audio extraction.")

        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            str(self.window_seconds),
            "-i",
            self.stream_url,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(wav_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=subprocess_env(),
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err_txt = stderr.decode("utf-8", errors="replace").strip()
            if "Invalid argument" in err_txt or not wav_path.exists():
                return False
            raise RuntimeError(f"ffmpeg audio extraction failed: {err_txt[-300:]}")
        # WAV header is 44 bytes; check we actually have >= 0.3s of audio
        return wav_path.exists() and wav_path.stat().st_size > 10_000

    async def _transcribe_and_translate(
        self, model_path: Path, wav_path: Path, window_start_sec: float
    ) -> list[tuple[float, float, str]]:
        whisper_bin = find_whisper_cli()
        if not whisper_bin:
            raise RuntimeError("whisper-cli (whisper.cpp) is not installed.")

        out_prefix = wav_path.with_suffix("")
        proc = await asyncio.create_subprocess_exec(
            whisper_bin,
            "-m",
            str(model_path),
            "-l",
            self.source_lang,
            "-tr",
            "-sns",
            "-np",
            "-oj",
            "-of",
            str(out_prefix),
            "-f",
            str(wav_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=subprocess_env(),
        )
        _, stderr = await proc.communicate()
        json_path = Path(f"{out_prefix}.json")
        if proc.returncode != 0 or not json_path.exists():
            raise RuntimeError(
                f"whisper-cli failed: {stderr.decode('utf-8', errors='replace')[-300:]}"
            )
        return parse_whisper_json(json_path, window_start_sec)

    async def get_or_create_dub(self, cue_id: int) -> tuple[Path, str]:
        cue = self._cue_by_id.get(cue_id)
        if not cue:
            raise KeyError(f"Cue {cue_id} not found")
        if cue.dub_path and cue.dub_path.exists():
            return cue.dub_path, cue.dub_mime

        task = self._dub_tasks.get(cue_id)
        if task is None:
            async def _synth() -> tuple[Path, str]:
                async with self._dub_semaphore:
                    path, mime = await synthesize_speech(
                        cue.text,
                        self.voice_id,
                        self._dub_dir,
                        f"cue_{cue.cue_id}_{abs(hash(self.voice_id)) % 10000}",
                    )
                    cue.dub_path = path
                    cue.dub_mime = mime
                    return path, mime

            task = asyncio.create_task(_synth())
            self._dub_tasks[cue_id] = task
            task.add_done_callback(lambda _t, cid=cue_id: self._dub_tasks.pop(cid, None))

        return await asyncio.shield(task)

    def _next_window_to_process(self) -> int | None:
        if self._seek_window is not None:
            target = self._seek_window
            self._seek_window = None
            self._current_window = target

        # Find next untranslated window starting from _current_window
        idx = self._current_window
        while idx in self._translated_windows:
            idx += 1

        if self.total_duration and idx * self.window_seconds >= self.total_duration:
            return None

        # Keep rolling buffer up to ~2 minutes (8 windows) ahead of playhead
        play_window = int(self.playhead_sec // self.window_seconds)
        if idx > play_window + self._max_windows_ahead:
            return None
        return idx

    async def _run_loop(self) -> None:
        try:
            model_path = await self._ensure_model()
            while not self._closed:
                win_idx = self._next_window_to_process()
                if win_idx is None:
                    if self.total_duration and self._current_window * self.window_seconds >= self.total_duration:
                        self.status = "completed"
                        break
                    self.status = "idle"
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                self.status = "translating"
                start_sec = float(win_idx * self.window_seconds)
                wav_path = self._tmpdir / f"win_{win_idx:05d}.wav"

                has_audio = await self._extract_audio_window(start_sec, wav_path)
                if not has_audio:
                    self._translated_windows.add(win_idx)
                    self.status = "completed"
                    break

                raw_cues = await self._transcribe_and_translate(model_path, wav_path, start_sec)
                wav_path.unlink(missing_ok=True)
                wav_path.with_suffix(".json").unlink(missing_ok=True)

                new_cues: list[TranslatedCue] = []
                for start, end, text in raw_cues:
                    cue = TranslatedCue(
                        cue_id=self._next_cue_id,
                        start=start,
                        end=end,
                        text=text,
                    )
                    self._next_cue_id += 1
                    self.cues.append(cue)
                    self._cue_by_id[cue.cue_id] = cue
                    new_cues.append(cue)

                # Keep cues sorted by timestamp
                self.cues.sort(key=lambda c: c.start)
                self._translated_windows.add(win_idx)
                self._current_window = win_idx + 1
                self.windows_done += 1
                self.translated_up_to = max(self.translated_up_to, start_sec + self.window_seconds)

                if self.dubbing_enabled and new_cues:
                    # Pre-synthesize TTS clips for immediate playback without blocking next window
                    for cue in new_cues:
                        t = asyncio.create_task(self._warm_dub(cue.cue_id))
                        self._warm_tasks.add(t)
                        t.add_done_callback(self._warm_tasks.discard)

        except asyncio.CancelledError:
            self.status = "stopped"
        except Exception as err:
            self.status = "failed"
            self.error = str(err)

    async def _warm_dub(self, cue_id: int) -> None:
        try:
            await self.get_or_create_dub(cue_id)
        except Exception:
            pass

    def cues_payload(self, after_id: int = 0) -> dict[str, Any]:
        cues = [
            c.to_dict(self.translation_id)
            for c in self.cues
            if c.cue_id > after_id
        ]
        return {
            "translation_id": self.translation_id,
            "status": self.status,
            "error": self.error,
            "source_lang": self.source_lang,
            "model": self.model_key,
            "voice_id": self.voice_id,
            "dubbing_enabled": self.dubbing_enabled,
            "windows_done": self.windows_done,
            "translated_up_to": round(self.translated_up_to, 1),
            "cues": cues,
        }

    def export_vtt(self) -> str:
        lines = ["WEBVTT", ""]
        for cue in sorted(self.cues, key=lambda c: c.start):
            lines.append(f"{format_vtt_timestamp(cue.start)} --> {format_vtt_timestamp(cue.end)}")
            lines.append(cue.text)
            lines.append("")
        return "\n".join(lines)

    def export_srt(self) -> str:
        lines: list[str] = []
        for idx, cue in enumerate(sorted(self.cues, key=lambda c: c.start), start=1):
            lines.append(str(idx))
            lines.append(f"{format_srt_timestamp(cue.start)} --> {format_srt_timestamp(cue.end)}")
            lines.append(cue.text)
            lines.append("")
        return "\n".join(lines)

    async def close(self) -> None:
        self._closed = True
        self._wake_event.set()
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
        for task in list(self._warm_tasks):
            task.cancel()
        for task in list(self._dub_tasks.values()):
            task.cancel()
        shutil.rmtree(self._tmpdir, ignore_errors=True)
