"""
Shared audio pipeline.

One upstream audio source and one ffmpeg encoder serve every listener
(browser tabs and the recorder). The pipeline is:

    OP25 UDP audio (s16le 8 kHz mono) ──► ffmpeg stdin ──► MP3 ──► fan-out queues

Upstream sources (SQUELCH_AUDIO_SOURCE):
  udp://HOST:PORT  (default udp://127.0.0.1:23456) what boatbod multi_rx sends
                   when a channel's "destination" is udp://HOST:PORT: one
                   datagram per 20 ms voice frame (320 bytes = 160 samples of
                   s16le 8 kHz mono), plus 2-byte control flags (0 = drain at
                   end of call, 1 = drop) which are not audio and are skipped.
                   OP25 only sends during calls, so silence between calls is
                   normal ("listening"), not a fault.
  http://.../feed  a raw PCM HTTP stream (older setups, or a relay).

Robustness rules:
  * UDP: if the socket can't be bound (e.g. something else owns the port) or
    errors, it is reopened with exponential backoff. If audio stops for
    STALL_TIMEOUT seconds mid-call the state drops back to "listening" and the
    socket is reopened once; a hung OP25 itself is the watchdog's job.
  * HTTP: if the feed errors or delivers no bytes for STALL_TIMEOUT seconds,
    it is dropped and reconnected with exponential backoff.
  * While upstream is silent or reconnecting, digital silence is fed to ffmpeg
    in real time, so listeners keep receiving a valid MP3 stream instead of
    starving (which is what makes Safari give up on the <audio> element).
  * If ffmpeg dies or stops producing output, it is restarted; listener
    connections stay open across the restart.
  * The pipeline starts with the first subscriber and stops IDLE_GRACE seconds
    after the last one leaves.

Muting (server-side, so it lines up with the audio and covers recordings):
  * mute_gate(call_start) is asked, per voice frame, whether the call that
    started at call_start (monotonic) is muted. It answers True / False, or
    None while it has no status newer than call_start.
  * The first frames of a new call are held back (up to MUTE_DECIDE_MAX s)
    until the gate can answer, then released as audio or as silence. While
    they are held the silence filler stays off, so no latency is added.
  * on_call_start() is called when a new call's first frame arrives, so the
    status poller can refresh right away instead of on its next tick.

Clips (DMR calls from SDRTrunk, see sdrtrunk.py):
  * play_clip(pcm, info) queues a finished call (s16le 8 kHz mono). It is
    played in real time once OP25 has been quiet for CLIP_IDLE seconds, and
    cut off if a P25 call starts: live P25 always wins. A clip still waiting
    after CLIP_MAX_AGE seconds is dropped (it is in the Calls tab anyway).
  * Clips don't touch last_upstream_byte, so the call log never records them
    as P25 calls. on_clip(info) / on_clip(None) mark start and end.
"""

import asyncio
import logging
import time
from collections import deque
from typing import Callable, Optional
from urllib.parse import urlparse

import httpx

from .op25_config import AUDIO_PORT as OP25_AUDIO_PORT

log = logging.getLogger("squelch.audio")

SAMPLE_RATE      = 8000
BYTES_PER_SEC    = SAMPLE_RATE * 2          # s16le mono
SILENCE_AFTER    = 0.3                      # start filling after this much quiet (s)
FILL_TICK        = 0.1                      # silence filler cadence (s)
ENCODER_TIMEOUT  = 10.0                     # ffmpeg must emit something this often (s)
QUEUE_CHUNKS     = 64                       # per-listener buffer (~4 KB chunks)
MAX_BACKOFF      = 30.0
BURST_BYTES      = 12 * 1024                # recent audio sent on connect (~3s @ 32 kbps)
UDP_QUEUE        = 500                      # datagrams buffered between socket and ffmpeg (~10s)
LIVE_HOLD        = 2.0                      # "live" this long after the last UDP frame (s)
DEFAULT_SOURCE   = f"udp://127.0.0.1:{OP25_AUDIO_PORT}"   # SQUELCH_OP25_AUDIO_PORT
MUTE_DECIDE_MAX  = 1.5                      # hold a new call's audio this long for a mute decision (s)
CLIP_IDLE        = 2.5                      # OP25 quiet this long before a clip plays (s)
CLIP_MAX_AGE     = 90.0                     # drop clips that waited longer than this (s)
CLIP_QUEUE       = 20                       # clips waiting at most
FRAME_BYTES      = 320                      # 20 ms of s16le 8 kHz mono


def parse_source(source: str) -> tuple[str, str, int]:
    """("udp", host, port) or ("http", url, 0)."""
    u = urlparse(source)
    if u.scheme == "udp":
        if not u.port:
            raise ValueError(f"audio source {source!r} needs a port")
        return "udp", u.hostname or "127.0.0.1", u.port
    if u.scheme in ("http", "https"):
        return "http", source, 0
    raise ValueError(f"audio source {source!r} must be udp://host:port or http(s)://...")


class AudioHub:
    def __init__(self, source: str = DEFAULT_SOURCE, stall_timeout: float = 15.0, idle_grace: float = 10.0,
                 mute_gate: Optional[Callable[[float], Optional[bool]]] = None,
                 on_call_start: Optional[Callable[[], None]] = None,
                 on_clip: Optional[Callable[[Optional[dict]], None]] = None):
        self.source        = source
        self.on_clip       = on_clip
        self.clip_now: Optional[dict] = None   # the clip playing right now
        self.clips_played  = 0
        self.clips_dropped = 0
        self._clips: deque = deque()
        self._skip_clip    = False
        self.mute_gate     = mute_gate
        self.on_call_start = on_call_start
        self.muted_now     = False         # the current call is being replaced by silence
        self.kind, self.feed_url, self.udp_port = parse_source(source)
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
        self.upstream_state     = "idle"   # idle | connecting | listening | live | reconnecting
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

    def skip_clip(self) -> bool:
        """Stop the clip that is playing now. False if none is."""
        if self.clip_now is None:
            return False
        self._skip_clip = True
        return True

    def drop_clips(self, keep: Callable[[dict], bool]) -> int:
        """Forget waiting clips whose info fails keep(info) (e.g. after a hold)."""
        before = len(self._clips)
        self._clips = deque(c for c in self._clips if keep(c[2]))
        return before - len(self._clips)

    def _next_clip(self) -> int:
        """Index of the waiting clip to play next: best priority, then oldest."""
        best, best_p = 0, None
        for i, (_, _, info) in enumerate(self._clips):
            try:
                p = int(info.get("priority") or 3)
            except (TypeError, ValueError):
                p = 3
            if best_p is None or p < best_p:
                best, best_p = i, p
        return best

    def play_clip(self, pcm: bytes, info: Optional[dict] = None) -> bool:
        """Queue a finished call for the shared stream. False if nothing is running."""
        if not self._subs or not pcm:
            return False
        if len(self._clips) >= CLIP_QUEUE:
            self._clips.popleft()
            self.clips_dropped += 1
        self._clips.append((time.monotonic(), pcm, dict(info or {})))
        return True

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
            "source": self.source,
            "upstream": self.upstream_state,
            "upstream_restarts": self.upstream_restarts,
            "encoder_restarts": self.encoder_restarts,
            "seconds_since_upstream_audio": age,
            "last_error": self.last_error,
            "muted": self.muted_now,
            "clip": self.clip_now,
            "clips_waiting": len(self._clips),
            "clips_played": self.clips_played,
            "clips_dropped": self.clips_dropped,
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
        feed = self._feed_udp if self.kind == "udp" else self._feed_upstream
        feeder = asyncio.create_task(feed(writer))
        filler = asyncio.create_task(self._fill_silence(writer))
        clips = asyncio.create_task(self._play_clips(writer))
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
            clips.cancel()
            for t in (feeder, filler, clips):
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
                            await writer.write_pcm(self._gate_chunk(chunk))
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

    async def _feed_udp(self, writer: "_PcmWriter") -> None:
        loop = asyncio.get_running_loop()
        backoff = 1.0
        call = _CallGate(self)
        while True:
            self.upstream_state = "connecting" if self.upstream_restarts == 0 else "reconnecting"
            queue: asyncio.Queue = asyncio.Queue(maxsize=UDP_QUEUE)
            transport = None
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    lambda: _UdpAudio(queue), local_addr=(self.feed_url, self.udp_port))
                self.upstream_state = "listening"
                self.last_error = None
                backoff = 1.0
                while True:
                    try:
                        data = await asyncio.wait_for(queue.get(), LIVE_HOLD)
                    except asyncio.TimeoutError:
                        await call.flush(writer)     # undecided call went quiet
                        if self.upstream_state == "live":
                            self.upstream_state = "listening"
                        if (self.last_upstream_byte is not None and
                                time.monotonic() - self.last_upstream_byte >= self.stall_timeout
                                and writer.mid_call):
                            # Audio stopped mid-call with no end-of-call flag:
                            # reopen the socket once in case it went bad.
                            writer.mid_call = False
                            raise OSError(f"no audio for {self.stall_timeout:.0f}s mid-call")
                        continue
                    if isinstance(data, Exception):
                        raise data
                    if len(data) == 2:
                        # OP25 control flag (0 = drain / end of call, 1 = drop)
                        await call.flush(writer)
                        call.end()
                        writer.drop_partial()
                        writer.mid_call = False
                        continue
                    self.upstream_state = "live"
                    self.last_upstream_byte = time.monotonic()
                    if not writer.mid_call:
                        call.begin(self.last_upstream_byte)
                        if self.on_call_start:
                            try:
                                self.on_call_start()
                            except Exception:
                                pass
                    writer.mid_call = True
                    await call.frame(writer, data)
            except OSError as e:
                self.last_error = f"upstream: udp {self.feed_url}:{self.udp_port}: {e}"
            finally:
                if transport is not None:
                    transport.close()
            writer.drop_partial()
            self.upstream_restarts += 1
            self.upstream_state = "reconnecting"
            log.info("audio upstream lost (%s); retrying in %.0fs", self.last_error, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)

    def _p25_quiet_for(self, now: float) -> float:
        if self.last_upstream_byte is None:
            return float("inf")
        return now - self.last_upstream_byte

    async def _play_clips(self, writer: "_PcmWriter") -> None:
        """Play queued clips between P25 calls (see the module docstring)."""
        while True:
            if not self._clips:
                await asyncio.sleep(0.2)
                continue
            now = time.monotonic()
            if now - self._clips[0][0] > CLIP_MAX_AGE:
                self._clips.popleft()
                self.clips_dropped += 1
                continue
            if writer.mid_call or self._p25_quiet_for(now) < CLIP_IDLE:
                await asyncio.sleep(0.2)
                continue
            i = self._next_clip()
            _, pcm, info = self._clips[i]
            del self._clips[i]
            await self._play_one(writer, pcm, info)

    async def _play_one(self, writer: "_PcmWriter", pcm: bytes, info: dict) -> None:
        self.clip_now = info
        self._skip_clip = False
        self._clip_event(info)
        start = time.monotonic()
        heard = self.last_upstream_byte
        try:
            for n, i in enumerate(range(0, len(pcm), FRAME_BYTES)):
                if writer.mid_call or self.last_upstream_byte != heard:
                    break                       # P25 is on the air: it wins
                if self._skip_clip:
                    break                       # skipped from Monitor
                await writer.write_pcm(pcm[i:i + FRAME_BYTES])
                # Real time, so listeners hear it at the right speed.
                delay = start + (n + 1) * 0.02 - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            self.clips_played += 1
        finally:
            writer.drop_partial()
            self.clip_now = None
            self._clip_event(None)

    def _clip_event(self, info: Optional[dict]) -> None:
        if self.on_clip:
            try:
                self.on_clip(info)
            except Exception:
                pass

    def _gate_chunk(self, chunk: bytes) -> bytes:
        """HTTP feeds carry no call boundaries: decide on the latest status."""
        muted = bool(self.mute_gate and self.mute_gate(0.0))
        self.muted_now = muted
        return bytes(len(chunk)) if muted else chunk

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


class _CallGate:
    """Per-call mute decision for the UDP feed (see the module docstring)."""

    def __init__(self, hub: "AudioHub"):
        self.hub = hub
        self.started = 0.0
        self.decided: Optional[bool] = None
        self.pending: list[bytes] = []

    def begin(self, now: float) -> None:
        self.started = now
        self.decided = None if self.hub.mute_gate else False
        self.pending = []
        # A new call starts unmuted until it is decided: the previous call's
        # mute must not leak into the call log or recorder for this one.
        self.hub.muted_now = False

    def end(self) -> None:
        """End of call (OP25's flag, or the feed going quiet)."""
        self.decided = None if self.hub.mute_gate else False
        self.hub.muted_now = False

    def _ask(self) -> Optional[bool]:
        try:
            return self.hub.mute_gate(self.started) if self.hub.mute_gate else False
        except Exception:
            return False

    async def frame(self, writer: "_PcmWriter", data: bytes) -> None:
        answer = self._ask()
        if answer is not None:
            self.decided = answer           # also picks up a mute toggled mid-call
        elif self.decided is None:
            if time.monotonic() - self.started < MUTE_DECIDE_MAX:
                self.pending.append(data)
                writer.last_write = time.monotonic()   # keep the silence filler off
                return
            self.decided = False            # no status in time: play it
        await self.flush(writer)
        self.hub.muted_now = self.decided is True
        await writer.write_pcm(bytes(len(data)) if self.decided else data)

    async def flush(self, writer: "_PcmWriter") -> None:
        if not self.pending:
            return
        muted = self.decided if self.decided is not None else bool(self._ask())
        pending, self.pending = self.pending, []
        self.hub.muted_now = muted is True
        for d in pending:
            await writer.write_pcm(bytes(len(d)) if muted else d)


class _PcmWriter:
    """Serialises upstream PCM and filler silence into ffmpeg, sample-aligned."""

    def __init__(self, stdin: asyncio.StreamWriter):
        self._stdin = stdin
        self._carry = b""
        self.last_write: Optional[float] = None
        self.mid_call = False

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


class _UdpAudio(asyncio.DatagramProtocol):
    """Hands OP25's datagrams to the feeder; drops the oldest if it falls behind."""

    def __init__(self, queue: asyncio.Queue):
        self.queue = queue

    def _put(self, item) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(item)

    def datagram_received(self, data: bytes, addr) -> None:
        if data:
            self._put(data)

    def error_received(self, exc: Exception) -> None:
        self._put(exc if isinstance(exc, OSError) else OSError(str(exc)))
