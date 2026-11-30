"""
Shared audio pipeline.

One upstream connection to OP25's PCM feed and one ffmpeg encoder serve every
listener (browser tabs and the recorder). The pipeline is:

    OP25 /feed (s16le 8 kHz mono) ──► ffmpeg stdin ──► MP3 ──► fan-out queues

Robustness rules:
  * If the upstream feed errors or delivers no bytes for STALL_TIMEOUT seconds,
    it is dropped and reconnected with exponential backoff.
  * While upstream is silent or reconnecting, digital silence is fed to ffmpeg
    in real time, so listeners keep receiving a valid MP3 stream instead of
    starving (which is what makes Safari give up on the <audio> element).
  * If ffmpeg dies or stops producing output, it is restarted; listener
    connections stay open across the restart.
  * The pipeline starts with the first subscriber and stops IDLE_GRACE seconds
    after the last one leaves.
"""

import asyncio
import logging
import time
from collections import deque
from typing import Optional

import httpx

log = logging.getLogger("squelch.audio")

SAMPLE_RATE      = 8000
BYTES_PER_SEC    = SAMPLE_RATE * 2          # s16le mono
SILENCE_AFTER    = 0.3                      # start filling after this much quiet (s)
FILL_TICK        = 0.1                      # silence filler cadence (s)
ENCODER_TIMEOUT  = 10.0                     # ffmpeg must emit something this often (s)
QUEUE_CHUNKS     = 64                       # per-listener buffer (~4 KB chunks)
MAX_BACKOFF      = 30.0
BURST_BYTES      = 12 * 1024                # recent audio sent on connect (~3s @ 32 kbps)


class AudioHub:
    def __init__(self, feed_url: str, stall_timeout: float = 15.0, idle_grace: float = 10.0):
        self.feed_url      = feed_url
        self.stall_timeout = stall_timeout
        self.idle_grace    = idle_grace

        self._subs: set[asyncio.Queue] = set()
        # Recent MP3 output, handed to each new listener so the browser has
        # enough to start playing at once instead of buffering for seconds.
        self._burst: deque[bytes] = deque()
        self._burst_len = 0
        self._task: Optional[asyncio.Task] = None
        self._stop_handle: Optional[asyncio.TimerHandle] = None

        # Observable state (exposed via /api/services)
        self.upstream_state     = "idle"   # idle | connecting | live | reconnecting
        self.upstream_restarts  = 0
        self.encoder_restarts   = 0
        self.last_upstream_byte: Optional[float] = None
        self.last_error: Optional[str] = None

    # ── Subscription ─────────────────────────────────────────────────────────

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_CHUNKS)
        if self._burst:
            q.put_nowait(b"".join(self._burst))
        self._subs.add(q)
        if self._stop_handle:
            self._stop_handle.cancel()
            self._stop_handle = None
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="audio-hub")
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
        if not self._subs and self._task and not self._stop_handle:
            loop = asyncio.get_running_loop()
            self._stop_handle = loop.call_later(self.idle_grace, self._stop_if_idle)

    def _stop_if_idle(self) -> None:
        self._stop_handle = None
        if not self._subs and self._task:
            self._task.cancel()
            self._task = None

    async def shutdown(self) -> None:
        if self._stop_handle:
            self._stop_handle.cancel()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    @property
    def listeners(self) -> int:
        return len(self._subs)

    def status(self) -> dict:
        age = None
        if self.last_upstream_byte is not None:
            age = round(time.monotonic() - self.last_upstream_byte, 1)
        return {
            "running": self._task is not None and not self._task.done(),
            "listeners": self.listeners,
            "upstream": self.upstream_state,
            "upstream_restarts": self.upstream_restarts,
            "encoder_restarts": self.encoder_restarts,
            "seconds_since_upstream_audio": age,
            "last_error": self.last_error,
        }

    def _broadcast(self, chunk: bytes) -> None:
        self._burst.append(chunk)
        self._burst_len += len(chunk)
        while self._burst_len - len(self._burst[0]) >= BURST_BYTES:
            self._burst_len -= len(self._burst.popleft())
        for q in self._subs:
            if q.full():
                # Slow listener: drop its oldest chunk rather than stall everyone.
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(chunk)

    # ── Pipeline ─────────────────────────────────────────────────────────────

    async def _run(self) -> None:
        backoff = 1.0
        try:
            while True:
                started = time.monotonic()
                try:
                    await self._run_encoder()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.last_error = f"encoder: {e}"
                    log.warning("audio encoder failed: %s", e)
                self.encoder_restarts += 1
                if time.monotonic() - started > 30:
                    backoff = 1.0
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)
        finally:
            self.upstream_state = "idle"
            self._burst.clear()
            self._burst_len = 0

    async def _run_encoder(self) -> None:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
            "-f", "mp3", "-ar", "22050", "-b:a", "32k",
            "-flush_packets", "1",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        writer = _PcmWriter(proc.stdin)
        feeder = asyncio.create_task(self._feed_upstream(writer))
        filler = asyncio.create_task(self._fill_silence(writer))
        try:
            while True:
                chunk = await asyncio.wait_for(proc.stdout.read(4096), ENCODER_TIMEOUT)
                if not chunk:
                    raise RuntimeError(f"ffmpeg exited ({proc.returncode})")
                self._broadcast(chunk)
        except asyncio.TimeoutError:
            raise RuntimeError("ffmpeg produced no output")
        finally:
            feeder.cancel()
            filler.cancel()
            for t in (feeder, filler):
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()

    async def _feed_upstream(self, writer: "_PcmWriter") -> None:
        backoff = 1.0
        timeout = httpx.Timeout(5.0, read=self.stall_timeout)
        async with httpx.AsyncClient(timeout=timeout) as client:
            while True:
                self.upstream_state = "connecting" if self.upstream_restarts == 0 else "reconnecting"
                try:
                    async with client.stream("GET", self.feed_url) as r:
                        r.raise_for_status()
                        async for chunk in r.aiter_raw():
                            if not chunk:
                                continue
                            if self.upstream_state != "live":
                                self.upstream_state = "live"
                                backoff = 1.0
                            self.last_upstream_byte = time.monotonic()
                            await writer.write_pcm(chunk)
                    self.last_error = "upstream: feed ended"
                except httpx.ReadTimeout:
                    self.last_error = f"upstream: no audio for {self.stall_timeout:.0f}s"
                except (httpx.HTTPError, OSError) as e:
                    self.last_error = f"upstream: {type(e).__name__}: {e}"
                writer.drop_partial()
                self.upstream_restarts += 1
                self.upstream_state = "reconnecting"
                log.info("audio upstream lost (%s); retrying in %.0fs", self.last_error, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)

    async def _fill_silence(self, writer: "_PcmWriter") -> None:
        """Keep ffmpeg fed with real-time silence whenever upstream is quiet."""
        last_tick = time.monotonic()
        while True:
            await asyncio.sleep(FILL_TICK)
            now = time.monotonic()
            elapsed, last_tick = now - last_tick, now
            quiet_since = writer.last_write or 0.0
            if now - quiet_since >= SILENCE_AFTER:
                n = int(min(elapsed, 1.0) * BYTES_PER_SEC) & ~1
                await writer.write_silence(n)


class _PcmWriter:
    """Serialises upstream PCM and filler silence into ffmpeg, sample-aligned."""

    def __init__(self, stdin: asyncio.StreamWriter):
        self._stdin = stdin
        self._carry = b""
        self.last_write: Optional[float] = None

    async def write_pcm(self, data: bytes) -> None:
        data = self._carry + data
        cut = len(data) & ~1
        self._carry = data[cut:]
        if cut:
            self.last_write = time.monotonic()
            await self._write(data[:cut])

    async def write_silence(self, n: int) -> None:
        if n > 0:
            await self._write(b"\x00" * n)

    def drop_partial(self) -> None:
        self._carry = b""

    async def _write(self, data: bytes) -> None:
        self._stdin.write(data)
        await self._stdin.drain()
