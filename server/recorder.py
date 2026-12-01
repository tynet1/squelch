"""
Recording the shared P25 stream to MP3.

One recording at a time, fed from the AudioHub like any other listener.

Limits (so a forgotten or remotely started recording can't fill the disk):
  SQUELCH_REC_MAX_MINUTES   stop after this long             (default 120)
  SQUELCH_REC_KEEP_MB       delete the oldest recordings once
                            they add up to more than this    (default 2000)
  SQUELCH_REC_MIN_FREE_MB   don't start, or stop, when the
                            disk has less free than this     (default 500)
  SQUELCH_REC_SKIP_SILENCE  1 = only write while a call is on the air, so a
                            night of quiet isn't hours of silence (default 1)

Writes happen in a worker thread, batched, so a slow SD card never stalls
the event loop (which also serves the live audio and the UI).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


MAX_SECONDS   = _env_num("SQUELCH_REC_MAX_MINUTES", 120) * 60
KEEP_BYTES    = int(_env_num("SQUELCH_REC_KEEP_MB", 2000) * 1024 * 1024)
MIN_FREE      = int(_env_num("SQUELCH_REC_MIN_FREE_MB", 500) * 1024 * 1024)
SKIP_SILENCE  = os.getenv("SQUELCH_REC_SKIP_SILENCE", "1") != "0"
TAIL_SECONDS  = 2.0       # keep writing this long after a call ends (ffmpeg/MP3 latency)
FLUSH_BYTES   = 64 * 1024
FLUSH_SECONDS = 2.0


class Recorder:
    def __init__(self, directory: Path, hub, *, max_seconds: float = MAX_SECONDS,
                 keep_bytes: int = KEEP_BYTES, min_free: int = MIN_FREE,
                 skip_silence: bool = SKIP_SILENCE,
                 disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free):
        self.dir = directory
        self.hub = hub
        self.max_seconds = max_seconds
        self.keep_bytes = keep_bytes
        self.min_free = min_free
        self.skip_silence = skip_silence
        self.disk_free = disk_free

        self.task: Optional[asyncio.Task] = None
        self.file: Optional[str] = None
        self.started: Optional[float] = None
        self.last_stop_reason: Optional[str] = None
        self.bytes_written = 0
        self._lock = asyncio.Lock()

    # ── public ────────────────────────────────────────────────────────────────

    @property
    def active(self) -> bool:
        return self.task is not None

    def status(self) -> dict:
        return {
            "recording": self.file is not None,
            "recording_file": self.file,
            "recording_duration": int(time.time() - self.started) if self.started else 0,
            "recording_max_seconds": int(self.max_seconds),
            "recording_stopped": self.last_stop_reason,
        }

    async def start(self) -> str:
        async with self._lock:
            if self.task is not None:
                raise RuntimeError("Already recording")
            self.dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self.prune)
            if self.disk_free(self.dir) < self.min_free:
                raise OSError("Not enough free disk space to record")
            filename = f"squelch_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp3"
            self.file = filename
            self.started = time.time()
            self.bytes_written = 0
            self.last_stop_reason = None
            self.task = asyncio.create_task(self._run(self.dir / filename, self.hub.subscribe()))
            return filename

    async def stop(self, reason: str = "stopped") -> Optional[str]:
        async with self._lock:
            task, saved = self.task, self.file
            self.task = self.file = self.started = None
            if saved:
                self.last_stop_reason = reason
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if saved:
            await asyncio.to_thread(self.prune)
        return saved

    def recordings(self) -> list[Path]:
        try:
            return sorted(self.dir.glob("*.mp3"), key=lambda f: f.stat().st_mtime, reverse=True)
        except OSError:
            return []

    def prune(self) -> list[str]:
        """Delete the oldest finished recordings beyond keep_bytes."""
        removed, total = [], 0
        for f in self.recordings():                     # newest first
            if f.name == self.file:
                continue
            try:
                size = f.stat().st_size
            except OSError:
                continue
            total += size
            if total > self.keep_bytes:
                try:
                    f.unlink()
                    removed.append(f.name)
                except OSError:
                    pass
        return removed

    # ── internals ─────────────────────────────────────────────────────────────

    def _on_air(self) -> bool:
        """A call is on the air now, or ended moments ago."""
        if getattr(self.hub, "muted_now", False) is True:
            return False
        last = getattr(self.hub, "last_upstream_byte", None)
        return last is not None and time.monotonic() - last < TAIL_SECONDS

    async def _run(self, path: Path, queue: asyncio.Queue) -> None:
        reason = None
        f = await asyncio.to_thread(open, path, "wb")
        buf: list[bytes] = []
        size = 0
        last_flush = time.monotonic()
        deadline = time.monotonic() + self.max_seconds
        first = True
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reason = f"reached the {int(self.max_seconds // 60)} minute limit"
                    break
                try:
                    chunk = await asyncio.wait_for(queue.get(), min(remaining, FLUSH_SECONDS))
                except asyncio.TimeoutError:
                    chunk = None
                if chunk is not None and (first or not self.skip_silence or self._on_air()):
                    buf.append(chunk)
                    size += len(chunk)
                first = False
                now = time.monotonic()
                if buf and (size >= FLUSH_BYTES or now - last_flush >= FLUSH_SECONDS):
                    await asyncio.to_thread(_write_all, f, buf)
                    self.bytes_written += size
                    buf, size, last_flush = [], 0, now
                    if self.disk_free(self.dir) < self.min_free:
                        reason = "disk nearly full"
                        break
        finally:
            self.hub.unsubscribe(queue)
            try:
                if buf:
                    await asyncio.shield(asyncio.to_thread(_write_all, f, buf))
                    self.bytes_written += size
            finally:
                await asyncio.shield(asyncio.to_thread(f.close))
        if reason:
            # Ran out of time or space on its own: clear the state like a stop.
            async with self._lock:
                if self.task is asyncio.current_task():
                    self.task = self.file = self.started = None
                    self.last_stop_reason = reason
            await asyncio.to_thread(self.prune)


def _write_all(f, chunks: list[bytes]) -> None:
    f.write(b"".join(chunks))
    f.flush()
