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
        self._res: Optional[_Resources] = None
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
            # The file is created here, before the start is acknowledged: a
            # storage error is reported to the caller instead of leaving a
            # task that died while the status still says "recording".
            path, fh = await asyncio.to_thread(_reserve, self.dir, datetime.now())
            self.file = path.name
            self.started = time.time()
            self.bytes_written = 0
            self.last_stop_reason = None
            res = _Resources(self.hub, fh, self.hub.subscribe())
            self._res = res
            self.task = asyncio.create_task(self._run(path, res))
            return path.name

    async def stop(self, reason: str = "stopped") -> Optional[str]:
        async with self._lock:
            task, saved, res = self.task, self.file, self._res
            self.task = self.file = self.started = self._res = None
            if saved:
                self.last_stop_reason = reason
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if res is not None:
            # A task cancelled before it ever ran never reached its own
            # cleanup: drop its listener and close its file here.
            await asyncio.to_thread(res.close_file)
            res.unsubscribe()
        if saved:
            await asyncio.to_thread(self.prune)
        if res is not None and res.error:
            # The last write or the close failed: the file is missing its
            # end (or empty). Say so instead of reporting a good recording.
            self.last_stop_reason = res.error
            raise RecordingError(res.error)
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

    async def _run(self, path: Path, res: "_Resources") -> None:
        reason = None
        f, queue = res.file, res.queue
        buf: list[bytes] = []
        size = 0
        try:
            last_flush = time.monotonic()
            deadline = time.monotonic() + self.max_seconds
            first = True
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
                    pending, buf, size, last_flush = buf, [], 0, now
                    await asyncio.to_thread(_write_all, f, pending)
                    self.bytes_written += sum(map(len, pending))
                    if self.disk_free(self.dir) < self.min_free:
                        reason = "disk nearly full"
                        break
        except asyncio.CancelledError:
            raise
        except Exception as e:      # a write or flush failed: stop, and say why
            reason = f"could not write the recording ({e})"
            res.error = res.error or reason
            buf = []
        finally:
            res.unsubscribe()
            try:
                if buf:
                    await asyncio.shield(asyncio.to_thread(_write_all, f, buf))
                    self.bytes_written += size
            except Exception as e:
                reason = reason or f"could not write the end of the recording ({e})"
                res.error = res.error or reason
            finally:
                await asyncio.shield(asyncio.to_thread(res.close_file))
        if reason:
            # Ended on its own (time, space or a storage error): clear the
            # state like a stop, so the status is right and a new start works.
            async with self._lock:
                if self.task is asyncio.current_task():
                    self.task = self.file = self.started = self._res = None
                    self.last_stop_reason = reason
            await asyncio.to_thread(self.prune)


class RecordingError(RuntimeError):
    """The recording stopped, but its file is incomplete."""


def _reserve(directory: Path, when: datetime):
    """Create a new, empty recording file and return (path, open file).
    Exclusive creation: two starts within the same second get two files
    rather than the second truncating the first."""
    stem = f"squelch_{when.strftime('%Y%m%d_%H%M%S')}"
    for n in range(1, 1000):
        path = directory / (f"{stem}.mp3" if n == 1 else f"{stem}_{n}.mp3")
        try:
            return path, open(path, "xb")
        except FileExistsError:
            continue
    raise OSError("Could not pick a name for the recording")


class _Resources:
    """What one recording holds: its open file and its listener on the hub.
    Released exactly once, by whichever of the task and stop() gets there
    first (a task cancelled before it ever ran never reaches its finally)."""

    def __init__(self, hub, file, queue):
        self.hub, self.file, self.queue = hub, file, queue
        self._closed = self._unsubscribed = False
        self.error: Optional[str] = None      # a write or the close failed

    def unsubscribe(self) -> None:
        if not self._unsubscribed:
            self._unsubscribed = True
            self.hub.unsubscribe(self.queue)

    def close_file(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self.file.close()
            except OSError as e:
                # close() flushes what's buffered: a failure here loses the end.
                self.error = self.error or f"could not finish writing the recording ({e})"


def _write_all(f, chunks: list[bytes]) -> None:
    f.write(b"".join(chunks))
    f.flush()
