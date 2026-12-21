"""
Call transcripts, made on this box by Whisper (faster-whisper). Nothing leaves
the machine.

Every call the call log saves with audio is queued; one worker transcribes
them newest first, then works back through older calls with no transcript.
Results go in call_transcripts (store.py) and the full-text index behind the
Calls tab's search.

Kept gentle on a small box that also decodes radio:
  * one call at a time, in one thread, at low CPU priority (nice 10), with a
    few threads for Whisper (SQUELCH_WHISPER_THREADS, default 2);
  * the model loads when there is work and unloads after
    SQUELCH_WHISPER_IDLE_MIN minutes with none, so it holds no memory all day;
  * it waits rather than loads while free memory is under
    SQUELCH_WHISPER_MIN_FREE_MB.

Radio audio is vocoded 8 kHz speech with tones and squelch tails, on which
Whisper likes to invent words ("Thank you for watching"). So: VAD filter on,
no conditioning on earlier text, segments that are probably not speech are
dropped, and the prompt carries the talkgroup's name and your own words
(SQUELCH_WHISPER_PROMPT: street names, unit names, 10-codes).

Settings (squelch.env):
  SQUELCH_TRANSCRIBE=1              install faster-whisper (update.sh) and allow it
  SQUELCH_WHISPER_MODEL=small.en    tiny.en, base.en, small.en, medium.en, ...
  SQUELCH_WHISPER_THREADS=2
  SQUELCH_WHISPER_IDLE_MIN=10
  SQUELCH_WHISPER_MIN_FREE_MB=1200
  SQUELCH_WHISPER_PROMPT=           extra words to expect
The on/off switch itself is in the UI (Calls settings); it starts off.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("squelch.transcribe")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


ALLOWED      = os.getenv("SQUELCH_TRANSCRIBE", "0") == "1"
MODEL        = os.getenv("SQUELCH_WHISPER_MODEL", "small.en").strip() or "small.en"
THREADS      = max(1, int(_env_num("SQUELCH_WHISPER_THREADS", 2)))
IDLE_SECONDS = max(60.0, _env_num("SQUELCH_WHISPER_IDLE_MIN", 10) * 60)
MIN_FREE     = int(_env_num("SQUELCH_WHISPER_MIN_FREE_MB", 1200) * 1024 * 1024)
EXTRA_PROMPT = os.getenv("SQUELCH_WHISPER_PROMPT", "").strip()[:500]
SETTING      = "transcribe"          # settings key: "1" = on
NICE         = 10
RESCAN_EVERY = 300.0                 # look for calls nobody queued (backfill, learn mode clips)
MEM_WAIT     = 60.0                  # recheck free memory this often while short
LOAD_RETRY   = 600.0                # after a failed model load, try again this much later
MIN_SECONDS  = 1.0                   # shorter calls are marked empty without loading anything

# Drop segments Whisper is unsure are speech, and its usual phantom lines.
NO_SPEECH_MAX = 0.6
LOGPROB_MIN   = -1.0
# Lines Whisper makes up from silence: always dropped...
PHANTOMS = {
    "thank you for watching", "thanks for watching", "thank you so much for watching",
    "please subscribe", "subscribe", "like and subscribe", "music",
}
# ...and short ones a dispatcher might really say, dropped only when Whisper
# itself doubts there was speech.
MAYBE_PHANTOMS = {"you", "thank you", "thanks", "thank you very much", "so", "uh", "um", "hmm", "bye"}
MAYBE_NO_SPEECH = 0.2


def model_dir() -> Path:
    from .paths import DATA_DIR
    return DATA_DIR / "whisper-models"


def installed() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def free_memory() -> Optional[int]:
    """MemAvailable in bytes, or None where /proc/meminfo isn't there."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _norm(text: str) -> str:
    return re.sub(r"[^a-z' ]+", "", text.lower()).strip()


def clean_segments(segments) -> list[list]:
    """[[start, end, text], ...] without the segments that are likely not speech."""
    out = []
    for s in segments:
        text = (getattr(s, "text", "") or "").strip()
        if not text:
            continue
        no_speech = getattr(s, "no_speech_prob", 0.0) or 0.0
        logprob = getattr(s, "avg_logprob", 0.0) or 0.0
        if no_speech > NO_SPEECH_MAX and logprob < LOGPROB_MIN:
            continue
        norm = _norm(text)
        if norm in PHANTOMS or (norm in MAYBE_PHANTOMS and no_speech > MAYBE_NO_SPEECH):
            continue
        out.append([round(float(s.start), 2), round(float(s.end), 2), text])
    return out


def prompt_for(call: dict, unit_tag: str = "") -> str:
    """Words to expect: the talkgroup's name, the unit's name, your own list."""
    parts = [p for p in (call.get("tag") or "", unit_tag, EXTRA_PROMPT) if p]
    return ". ".join(parts)[:600]


class WhisperEngine:
    """faster-whisper, loaded on first use and dropped when idle. Every method
    runs on the transcriber's own thread."""

    def __init__(self, model: str = MODEL, threads: int = THREADS):
        self.model_name = model
        self.threads = threads
        self._model = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def load(self) -> None:
        if self._model is None:
            from faster_whisper import WhisperModel
            d = model_dir()
            d.mkdir(parents=True, exist_ok=True)
            opts = dict(device="cpu", compute_type="int8", cpu_threads=self.threads, download_root=str(d))
            try:
                # Already downloaded (update.sh does it): no network needed,
                # so this works on a go box with no internet.
                self._model = WhisperModel(self.model_name, local_files_only=True, **opts)
            except Exception:
                self._model = WhisperModel(self.model_name, **opts)

    def unload(self) -> None:
        self._model = None
        gc.collect()

    def transcribe(self, path: Path, prompt: str) -> list[list]:
        self.load()
        segments, _info = self._model.transcribe(
            str(path), language="en" if self.model_name.endswith(".en") else None,
            beam_size=5, vad_filter=True, condition_on_previous_text=False,
            initial_prompt=prompt or None)
        return clean_segments(segments)


class Transcriber:
    def __init__(self, store, path_of: Callable[[dict], Optional[Path]], *,
                 engine=None, allowed: Optional[bool] = None, clock=time.monotonic,
                 free_mem: Callable[[], Optional[int]] = free_memory, min_free: int = MIN_FREE,
                 idle_seconds: float = IDLE_SECONDS, is_installed: Callable[[], bool] = installed,
                 on_done=None):
        self.store = store
        self.path_of = path_of
        self.engine = engine if engine is not None else WhisperEngine()
        self.allowed = ALLOWED if allowed is None else allowed
        self.clock = clock
        self.free_mem = free_mem
        self.min_free = min_free
        self.idle_seconds = idle_seconds
        self.is_installed = is_installed
        self.on_done = on_done               # async (call_id, status, text): tell the browsers
        self._queue: list[int] = []          # call ids, newest last
        self._wake: Optional[asyncio.Event] = None      # made by run(), on its own loop
        self._pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self.current: Optional[int] = None
        self.last_error = ""
        self.waiting_for_memory = False
        self.done_count = 0
        self.last_took = 0.0                 # seconds for the last call
        self.last_ratio = 0.0                # audio seconds per second of work
        self._last_work = clock()
        self.load_error = ""
        self._load_retry_at = 0.0

    # ── switch ────────────────────────────────────────────────────────────────
    @property
    def enabled(self) -> bool:
        return self.allowed and self.store.get_setting(SETTING) == "1"

    def set_enabled(self, on: bool) -> None:
        self.store.set_setting(SETTING, "1" if on else "0")
        self._load_retry_at = 0.0
        self.poke()

    def poke(self) -> None:
        if self._wake is not None:
            self._wake.set()

    # ── queue ─────────────────────────────────────────────────────────────────
    def on_call(self, row: dict) -> None:
        """Call log hook: a call just ended."""
        if row.get("file") and row.get("id") and self.enabled:
            self._queue.append(int(row["id"]))
            del self._queue[:-200]           # a backlog this big is picked up by rescans
            self.poke()

    def _next(self) -> Optional[dict]:
        while self._queue:
            call = self.store.get_call(self._queue.pop())
            if (call and call.get("file") and not call.get("dup_of")
                    and self.store.get_transcript(call["id"]) is None):
                return call
        rows = self.store.calls_to_transcribe(limit=1)
        return rows[0] if rows else None

    # ── work ──────────────────────────────────────────────────────────────────
    async def run(self) -> None:
        self._wake = asyncio.Event()
        try:
            while True:
                did = await self.step()
                if not did:
                    try:
                        timeout = MEM_WAIT if self.waiting_for_memory else RESCAN_EVERY
                        if self._load_retry_at > self.clock():
                            timeout = min(timeout, self._load_retry_at - self.clock() + 1)
                        if self.engine.loaded:
                            timeout = min(timeout, self.idle_seconds)
                        await asyncio.wait_for(self._wake.wait(), timeout)
                    except asyncio.TimeoutError:
                        pass
                    self._wake.clear()
        finally:
            self._wake = None
            if self.engine.loaded:
                try:
                    await self._in_thread(self.engine.unload)
                except BaseException:
                    pass
            if self._pool is not None:
                self._pool.shutdown(wait=False)
                self._pool = None

    async def _in_thread(self, fn, *args):
        """Whisper work runs on one dedicated, low-priority thread."""
        if self._pool is None:
            self._pool = concurrent.futures.ThreadPoolExecutor(
                1, thread_name_prefix="whisper", initializer=_lower_priority)
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    async def step(self) -> bool:
        """Transcribe one call if there is one to do. True if it did work."""
        if not self.enabled or not self.is_installed():
            await self._maybe_unload(force=True)
            return False
        call = await asyncio.to_thread(self._next)
        if call is None:
            await self._maybe_unload()
            return False
        if (call.get("duration") or 0) < MIN_SECONDS:
            await asyncio.to_thread(self.store.save_transcript, call["id"], "empty",
                                    model=self.engine.model_name)
            return True
        path = self.path_of(call)
        if not path or not path.exists():
            await asyncio.to_thread(self.store.save_transcript, call["id"], "error",
                                    detail="audio file missing", model=self.engine.model_name)
            return True
        if not self.engine.loaded:
            free = self.free_mem()
            if free is not None and free < self.min_free:
                if not self.waiting_for_memory:
                    log.info("transcripts: waiting, only %d MB free", free // 2**20)
                self.waiting_for_memory = True
                return False
        self.waiting_for_memory = False
        if not self.engine.loaded:
            # A model that won't load (no network for the first download, a
            # bad model name) must not turn every call into an error: wait.
            if self.clock() < self._load_retry_at:
                return False
            try:
                await self._in_thread(self.engine.load)
            except Exception as e:
                self.load_error = f"could not load Whisper model {self.engine.model_name}: {e}"
                log.warning("transcripts: %s", self.load_error)
                self._load_retry_at = self.clock() + LOAD_RETRY
                return False
            self.load_error = ""
        unit = ""
        if call.get("src"):
            unit = (await asyncio.to_thread(self.store.unit_tags)).get(call["src"], "")
        self.current = call["id"]
        start = self.clock()
        try:
            segs = await self._in_thread(self.engine.transcribe, path, prompt_for(call, unit))
        except Exception as e:      # a bad file must not stop the queue
            self.last_error = f"call {call['id']}: {e}"
            log.warning("transcripts: %s", self.last_error)
            await asyncio.to_thread(self.store.save_transcript, call["id"], "error",
                                    detail=str(e), model=self.engine.model_name)
            return True
        finally:
            self.current = None
        took = self.clock() - start
        self._last_work = self.clock()
        text = " ".join(s[2] for s in segs).strip()
        status = "done" if text else "empty"
        await asyncio.to_thread(self.store.save_transcript, call["id"], status,
                                text, segs, "", self.engine.model_name, took)
        if self.on_done:
            try:
                await self.on_done(call["id"], status, text)
            except Exception:
                pass
        self.done_count += 1
        self.last_took = round(took, 2)
        if took > 0:
            self.last_ratio = round((call.get("duration") or 0) / took, 1)
        return True

    async def _maybe_unload(self, force: bool = False) -> None:
        if self.engine.loaded and (force or self.clock() - self._last_work >= self.idle_seconds):
            await self._in_thread(self.engine.unload)
            log.info("transcripts: model unloaded")

    def status(self) -> dict:
        counts = self.store.transcript_counts()
        return {
            "allowed": self.allowed, "installed": self.is_installed(), "enabled": self.enabled,
            "model": self.engine.model_name, "loaded": self.engine.loaded,
            "busy": self.current is not None, "current": self.current,
            "waiting_for_memory": self.waiting_for_memory,
            "done": counts.get("done", 0), "empty": counts.get("empty", 0),
            "errors": counts.get("error", 0), "waiting": counts.get("waiting", 0),
            "last_took": self.last_took, "speed": self.last_ratio,
            "last_error": self.load_error or self.last_error, "search": "fts" if self.store.has_fts() else "like",
        }


def _lower_priority() -> None:
    """Whisper's thread runs at nice 10, so OP25 always comes first."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), NICE)
    except (AttributeError, OSError):
        pass


def download(model: str = MODEL) -> str:
    """Fetch the model into the data folder without loading it (update.sh)."""
    from faster_whisper.utils import download_model
    d = model_dir()
    d.mkdir(parents=True, exist_ok=True)
    return download_model(model, cache_dir=str(d))


def _main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m server.transcribe",
                                 description="Whisper for Squelch's call transcripts.")
    ap.add_argument("--download", action="store_true", help="fetch the model (SQUELCH_WHISPER_MODEL)")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--threads", type=int, default=THREADS)
    ap.add_argument("files", nargs="*", type=Path, help="audio files to transcribe and time")
    a = ap.parse_args(argv)
    if a.download:
        print(f"Whisper model {a.model}: {download(a.model)}")
    if a.files:
        _lower_priority()
        eng = WhisperEngine(a.model, a.threads)
        t = time.monotonic()
        eng.load()
        print(f"loaded {a.model} in {time.monotonic() - t:.1f}s, free memory now "
              f"{(free_memory() or 0) // 2**20} MB")
        for f in a.files:
            t = time.monotonic()
            segs = eng.transcribe(f, EXTRA_PROMPT)
            took = time.monotonic() - t
            print(f"{f.name}: {took:.1f}s  {' '.join(s[2] for s in segs) or '(no speech)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
