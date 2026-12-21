"""
Call log with per-call audio.

Listens to the shared audio hub all the time (like a browser that never
closes) and cuts the MP3 stream into one file per call:

  * A call starts when OP25 sends voice, and ends TAIL seconds after the last
    voice frame (MP3 encoding lags a little behind the PCM).
  * Its talkgroup, name, source unit and frequency come from the OP25 status
    poller, using only status taken after the call started. A talkgroup
    change with no gap in between closes one call and opens the next.
  * Muted calls are logged but their audio (silence) is not kept.

Files: $SQUELCH_RECORDINGS_DIR/calls/YYYY-MM-DD/HHMMSS_tg<TGID>_<id>.mp3

Settings (squelch.env):
  SQUELCH_CALL_LOG=0             turn the call log off entirely
  SQUELCH_CALLS_KEEP_DAYS=30     forget calls older than this (starred calls stay)
  SQUELCH_CALLS_KEEP_MB=2000     drop the oldest call audio past this total
  SQUELCH_INCIDENTS_KEEP_DAYS=90 forget incidents older than this (0 = never)
  SQUELCH_ARCHIVE_DIR            move older call audio here (a second disk, a
                                 NAS share); unset = no archive
  SQUELCH_ARCHIVE_DAYS=7         ...once a call is this old (must be less than
                                 the keep-days limit, or calls are deleted first)
  SQUELCH_COPY_KEEP_DAYS=7       Central: drop the audio of the worse copy of a
                                 call heard by two boxes after this long
These are only the defaults: Settings > Calls changes all of them but the
archive folder and the copy days, and the
choice made there wins. "Save call audio" can be switched off there too;
calls are then logged without audio. Starred calls and the calls of a
saved incident are never pruned.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("squelch.calls")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


ENABLED    = os.getenv("SQUELCH_CALL_LOG", "1") != "0"
KEEP_DAYS  = _env_num("SQUELCH_CALLS_KEEP_DAYS", 30)
KEEP_BYTES = int(_env_num("SQUELCH_CALLS_KEEP_MB", 2000) * 1024 * 1024)
INCIDENTS_KEEP_DAYS = _env_num("SQUELCH_INCIDENTS_KEEP_DAYS", 90)
MIN_FREE   = int(_env_num("SQUELCH_REC_MIN_FREE_MB", 500) * 1024 * 1024)
TAIL       = 2.0           # seconds after the last voice frame before a call is over
MAX_CALL   = 600.0         # split a call (e.g. a stuck mic) after this long
MIN_CALL   = 0.5           # ignore blips shorter than this with no talkgroup
TICK       = 0.5
PRUNE_EVERY = 600.0
AUDIO_SETTING = "call_audio"
KEEP_DAYS_SETTING = "calls_keep_days"
KEEP_MB_SETTING = "calls_keep_mb"
INC_DAYS_SETTING = "incidents_keep_days"
ARCHIVE_DIR = Path(os.getenv("SQUELCH_ARCHIVE_DIR", "").strip()) if os.getenv("SQUELCH_ARCHIVE_DIR", "").strip() else None
ARCHIVE_DAYS = _env_num("SQUELCH_ARCHIVE_DAYS", 7)
AUDIO_LOST_SETTING = "calls_audio_lost"   # calls logged without audio because the disk was full
ARCHIVE_DAYS_SETTING = "calls_archive_days"
COPY_KEEP_DAYS = _env_num("SQUELCH_COPY_KEEP_DAYS", 7)
ARCHIVE_BATCH = 500        # calls moved per prune pass
ARCHIVE = "archive:"       # calls.file prefix for audio in the archive folder


class _Call:
    def __init__(self, start_mono: float):
        self.start_mono = start_mono
        self.started = time.time() - (time.monotonic() - start_mono)
        self.info: Optional[dict] = None
        self.chunks: list[bytes] = []
        self.size = 0
        self.muted = False
        self.emergency = False    # the P25 emergency bit was seen during the call

    @property
    def tgid(self) -> Optional[int]:
        return self.info.get("tgid") if self.info else None


class CallLog:
    def __init__(self, store, hub, directory: Path,
                 call_info: Callable[[float], Optional[dict]],
                 on_call: Optional[Callable[[dict], object]] = None, *,
                 enabled: bool = ENABLED, keep_days: float = KEEP_DAYS,
                 keep_bytes: int = KEEP_BYTES, incidents_keep_days: float = INCIDENTS_KEEP_DAYS,
                 min_free: int = MIN_FREE,
                 tail: float = TAIL, max_call: float = MAX_CALL,
                 disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
                 protect_unsent: Callable[[], bool] = lambda: False,
                 archive_dir: Optional[Path] = ARCHIVE_DIR, archive_days: float = ARCHIVE_DAYS,
                 copy_keep_days: float = COPY_KEEP_DAYS):
        """call_info(since_monotonic) returns the current call's details from a
        status taken after since_monotonic ({tgid, tag, system, src, freq}),
        or None if there is no such status yet. protect_unsent() is True on
        a node: calls Central doesn't have yet are kept."""
        self.store = store
        self.protect_unsent = protect_unsent
        self.archive_dir = archive_dir
        self._archive_days = archive_days
        self.copy_keep_days = copy_keep_days
        self.archive_error: Optional[str] = None
        self.archived_last: Optional[float] = None
        self.hub = hub
        self.dir = directory
        self.call_info = call_info
        self.on_call = on_call
        self.enabled = enabled
        # squelch.env defaults; a choice made in Settings (store) wins.
        self._keep_days = keep_days
        self._keep_bytes = keep_bytes
        self._incidents_keep_days = incidents_keep_days
        self.min_free = min_free
        self.tail = tail
        self.max_call = max_call
        self.disk_free = disk_free
        self.current: Optional[_Call] = None
        self.last_error: Optional[str] = None
        self._last_prune = 0.0

    # ── settings ──────────────────────────────────────────────────────────────
    @property
    def save_audio(self) -> bool:
        return self.store.get_setting(AUDIO_SETTING) != "0"

    @save_audio.setter
    def save_audio(self, on: bool) -> None:
        self.store.set_setting(AUDIO_SETTING, "1" if on else "0")

    def _num_setting(self, key: str, default: float) -> float:
        try:
            v = self.store.get_setting(key)
            return float(v) if v is not None else default
        except ValueError:
            return default

    @property
    def keep_days(self) -> float:
        """0 = no age limit (the audio space limit still applies)."""
        return self._num_setting(KEEP_DAYS_SETTING, self._keep_days)

    @keep_days.setter
    def keep_days(self, days: float) -> None:
        self.store.set_setting(KEEP_DAYS_SETTING, f"{days:g}")

    @property
    def keep_bytes(self) -> int:
        mb = self.store.get_setting(KEEP_MB_SETTING)
        return int(self._num_setting(KEEP_MB_SETTING, 0) * 1024 * 1024) if mb is not None else self._keep_bytes

    @keep_bytes.setter
    def keep_bytes(self, n: int) -> None:
        self.store.set_setting(KEEP_MB_SETTING, f"{n / 1024 / 1024:g}")

    @property
    def incidents_keep_days(self) -> float:
        """0 = keep incidents until deleted."""
        return self._num_setting(INC_DAYS_SETTING, self._incidents_keep_days)

    @incidents_keep_days.setter
    def incidents_keep_days(self, days: float) -> None:
        self.store.set_setting(INC_DAYS_SETTING, f"{days:g}")

    @property
    def archive_days(self) -> float:
        """0 = archive off."""
        return self._num_setting(ARCHIVE_DAYS_SETTING, self._archive_days)

    @archive_days.setter
    def archive_days(self, days: float) -> None:
        self.store.set_setting(ARCHIVE_DAYS_SETTING, f"{days:g}")

    def path_of(self, call: dict) -> Optional[Path]:
        """Where a call's audio is: the calls folder, or the archive folder
        for 'archive:...'. None if it has none (or the archive isn't set)."""
        f = call.get("file")
        if not f:
            return None
        base = self.dir
        if f.startswith(ARCHIVE):
            if self.archive_dir is None:
                return None
            base, f = self.archive_dir, f[len(ARCHIVE):]
        p = (base / f).resolve()
        return p if p.is_relative_to(base.resolve()) else None

    # ── main loop ─────────────────────────────────────────────────────────────
    async def run(self) -> None:
        if not self.enabled:
            return
        queue = self.hub.subscribe()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(queue.get(), TICK)
                except asyncio.TimeoutError:
                    chunk = None
                try:
                    await self.step(chunk, time.monotonic())
                except asyncio.CancelledError:
                    raise
                except Exception as e:          # keep logging whatever happens
                    self.last_error = str(e)
                    log.warning("call log: %s", e)
        finally:
            self.hub.unsubscribe(queue)
            if self.current:
                await self._finish(self.current)
                self.current = None

    async def step(self, chunk: Optional[bytes], now: float) -> None:
        last_voice = getattr(self.hub, "last_upstream_byte", None)
        on_air = last_voice is not None and now - last_voice < self.tail
        call = self.current

        if call is None:
            if not on_air:
                await self._maybe_prune(now)
                return
            call = self.current = _Call(last_voice)

        if on_air:
            info = self.call_info(call.start_mono)
            if info and info.get("tgid"):
                if call.tgid and info["tgid"] != call.tgid:
                    # New talkgroup with no gap: close this call, start the next.
                    await self._finish(call, end=now)
                    call = self.current = _Call(now)
                call.info = info
                if info.get("emergency"):
                    call.emergency = True
            if now - call.start_mono >= self.max_call:
                # A stuck mic or a long call: split it so files stay manageable.
                await self._finish(call, end=now)
                prev, call = call.info, _Call(now)
                call.info = prev
                self.current = call
        if getattr(self.hub, "muted_now", False) is True:
            call.muted = True
        elif chunk:
            call.chunks.append(chunk)
            call.size += len(chunk)

        if not on_air:
            self.current = None
            await self._finish(call)

    async def _finish(self, call: _Call, end: Optional[float] = None) -> None:
        if end is None:
            end = getattr(self.hub, "last_upstream_byte", None) or call.start_mono
        duration = max(0.0, end - call.start_mono)
        info = call.info or {}
        if not call.tgid and duration < MIN_CALL:
            return
        row = {
            "started": call.started, "duration": round(duration, 1),
            "tgid": call.tgid, "tag": info.get("tag") or "", "system": info.get("system") or "",
            "src": info.get("src"), "freq": info.get("freq"), "muted": 1 if call.muted else 0,
            "emergency": 1 if call.emergency else 0,
            "quality": info.get("quality"),
        }
        if call.chunks and not call.muted and self.save_audio:
            try:
                rel, size = await asyncio.to_thread(self._write, call)
                row.update(file=rel, size=size)
            except OSError as e:
                self.last_error = f"could not save call audio: {e}"
                log.warning("call log: %s", self.last_error)
                self._count_lost()
        row["id"] = await asyncio.to_thread(lambda: self.store.add_call(**row))
        if self.on_call:
            try:
                res = self.on_call(row)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    def _write(self, call: _Call) -> tuple[str, int]:
        t = datetime.fromtimestamp(call.started)
        day = t.strftime("%Y-%m-%d")
        name = f"{t:%H%M%S}_tg{call.tgid or 0}_{int(call.started * 1000) % 100000:05d}.mp3"
        folder = self.dir / day
        folder.mkdir(parents=True, exist_ok=True)
        if self.disk_free(folder) < self.min_free:
            raise OSError("disk nearly full")
        data = b"".join(call.chunks)
        (folder / name).write_bytes(data)
        return f"{day}/{name}", len(data)

    # ── retention ─────────────────────────────────────────────────────────────
    async def _maybe_prune(self, now: float) -> None:
        if now - self._last_prune < PRUNE_EVERY:
            return
        self._last_prune = now
        await asyncio.to_thread(self.prune)

    def prune(self) -> int:
        now = time.time()
        days = self.keep_days
        cutoff = now - days * 86400 if days != 0 else 0.0     # 0 = no age limit
        files = self.store.prune_calls(cutoff, self.keep_bytes, self.protect_unsent())
        if self.copy_keep_days > 0:
            try:
                files += self.store.drop_copy_audio(now - self.copy_keep_days * 86400)
            except Exception:
                log.exception("dropping old copies")
        inc_days = self.incidents_keep_days
        try:
            self.store.prune_incidents(now - inc_days * 86400 if inc_days > 0 else None)
        except Exception:
            log.exception("pruning incidents")
        # Learn-mode sweep candidates go after a month, with the call log.
        try:
            self.store.prune_candidates(time.time() - 30 * 86400)
        except Exception:
            pass
        for rel in files:
            p = self.path_of({"file": rel})
            if p:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        try:
            self.archive(now)
        except Exception as e:
            self.archive_error = str(e)
            log.exception("archiving calls")
        # Remove day folders left empty (this box's, and each node's).
        try:
            folders = [d for d in self.dir.iterdir() if d.is_dir() and d.name != "nodes"]
            nodes_dir = self.dir / "nodes"
            if nodes_dir.is_dir():
                folders += [d for n in nodes_dir.iterdir() if n.is_dir() for d in n.iterdir() if d.is_dir()]
            for day in folders:
                if not any(day.iterdir()):
                    day.rmdir()
        except OSError:
            pass
        return len(files)

    def _count_lost(self) -> None:
        try:
            n = int(self.store.get_setting(AUDIO_LOST_SETTING) or 0)
        except ValueError:
            n = 0
        self.store.set_setting(AUDIO_LOST_SETTING, str(n + 1))

    def archive_warning(self) -> Optional[str]:
        """Archive on, but calls are deleted before they're old enough to move."""
        if self.archive_dir is None or self.archive_days <= 0:
            return None
        keep = self.keep_days
        if keep and self.archive_days >= keep:
            return (f"Calls are deleted after {keep:g} days, before they're {self.archive_days:g} days old "
                    "and would move to the archive. Archive sooner or keep calls longer.")
        return None

    def archive(self, now: float) -> int:
        """Move audio older than archive_days to the archive folder. Copies,
        checks the size, then points the call at the copy and deletes the
        original. If the archive folder isn't there (a disk not mounted),
        nothing moves and nothing is deleted."""
        days = self.archive_days
        if self.archive_dir is None or days <= 0:
            self.archive_error = None
            return 0
        if not self.archive_dir.is_dir():
            self.archive_error = f"archive folder {self.archive_dir} isn't there (not mounted?)"
            return 0
        moved = 0
        for call in self.store.calls_to_archive(now - days * 86400, ARCHIVE_BATCH):
            src = self.path_of(call)
            if src is None or not src.exists():
                continue
            rel = call["file"]
            dest = (self.archive_dir / rel).resolve()
            if not dest.is_relative_to(self.archive_dir.resolve()):
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + ".part")
                shutil.copyfile(src, tmp)
                if tmp.stat().st_size != src.stat().st_size:
                    tmp.unlink(missing_ok=True)
                    raise OSError(f"copy of {rel} came out the wrong size")
                tmp.replace(dest)
            except OSError as e:
                self.archive_error = f"couldn't archive: {e}"
                return moved
            if self.store.set_call_file(call["id"], ARCHIVE + rel, expect=rel):
                src.unlink(missing_ok=True)
            else:
                dest.unlink(missing_ok=True)     # deleted or changed meanwhile
            moved += 1
        self.archive_error = None
        if moved:
            self.archived_last = now
        return moved

    def _free_mb(self) -> Optional[int]:
        try:
            return round(self.disk_free(self.dir if self.dir.exists() else self.dir.parent) / 1024 / 1024)
        except OSError:
            return None

    def delete(self, call_id: int) -> bool:
        """Delete a call, with every other box's copy of it."""
        ids = [c["id"] for c in self.store.call_copies(call_id)] or [call_id]
        found = False
        for cid in ids:
            row = self.store.delete_call(cid)
            if not row:
                continue
            found = True
            p = self.path_of(row)
            if p:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        return found

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "save_audio": self.save_audio,
            "keep_days": self.keep_days,
            "keep_mb": round(self.keep_bytes / 1024 / 1024),
            "incidents_keep_days": self.incidents_keep_days,
            "disk_free_mb": self._free_mb(),
            "audio_mb": round(self.store.call_audio_bytes() / 1024 / 1024, 1),
            "in_call": self.current is not None,
            "archive_dir": str(self.archive_dir) if self.archive_dir else None,
            "archive_days": self.archive_days,
            "archive_error": self.archive_error,
            "archive_warning": self.archive_warning(),
            "audio_lost": int(self.store.get_setting(AUDIO_LOST_SETTING) or 0),
            "last_error": self.last_error,
        }


# ── Export ────────────────────────────────────────────────────────────────────
EXPORT_MAX = 5000                   # calls per export
CSV_COLUMNS = ["id", "date", "time", "started_unix", "duration_s", "tgid", "talkgroup",
               "unit_id", "unit_name", "frequency_mhz", "system", "emergency", "muted",
               "starred", "audio_file", "transcript"]


def _safe_name(s: str, limit: int = 40) -> str:
    keep = "".join(c if c.isalnum() or c in "-_" else "-" for c in s.strip())
    while "--" in keep:
        keep = keep.replace("--", "-")
    return keep.strip("-")[:limit]


def export_rows(calls: list[dict], unit_tags: dict[int, str],
                path_of: Callable[[dict], Optional[Path]], audio: bool) -> list[tuple[dict, Optional[Path]]]:
    """CSV rows (oldest first) and the audio file to pack with each."""
    out = []
    for c in sorted(calls, key=lambda c: (c["started"], c["id"])):
        t = datetime.fromtimestamp(c["started"])
        src = None
        if audio and c.get("file"):
            p = path_of(c)
            if p and p.is_file():
                src = p
        name = ""
        if src:
            tag = _safe_name(c.get("tag") or "")
            name = (f"audio/{t:%Y-%m-%d_%H%M%S}_tg{c.get('tgid') or 0}"
                    f"{'_' + tag if tag else ''}_{c['id']}.mp3")
        freq = c.get("freq")
        out.append(({
            "id": c["id"], "date": f"{t:%Y-%m-%d}", "time": f"{t:%H:%M:%S}",
            "started_unix": round(c["started"], 3), "duration_s": c.get("duration") or 0,
            "tgid": c.get("tgid") if c.get("tgid") is not None else "",
            "talkgroup": c.get("tag") or "",
            "unit_id": c.get("src") if c.get("src") is not None else "",
            "unit_name": unit_tags.get(c.get("src"), "") if c.get("src") else "",
            "frequency_mhz": f"{freq / 1e6:.5f}" if freq else "",
            "system": c.get("system") or "", "emergency": c.get("emergency") or 0,
            "muted": c.get("muted") or 0, "starred": c.get("keep") or 0, "audio_file": name,
            "transcript": c.get("transcript") or "",
        }, src))
    return out


def _csv_text(rows: list[dict]) -> str:
    import csv
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, CSV_COLUMNS, lineterminator="\r\n")
    w.writeheader()
    for r in rows:
        # A leading = + - @ (or a tab or CR before one) would make a
        # spreadsheet run the cell as a formula.
        w.writerow({k: ("'" + v if isinstance(v, str) and v[:1] and v[0] in "=+-@\t\r" else v)
                    for k, v in r.items()})
    return buf.getvalue()


def export_csv(rows: list[tuple[dict, Optional[Path]]]) -> bytes:
    return ("﻿" + _csv_text([r for r, _ in rows])).encode()   # BOM: Excel reads UTF-8


class _Sink:
    """Write-only file object for zipfile that hands out what was written."""

    def __init__(self):
        self.parts: list[bytes] = []

    def write(self, b) -> int:
        self.parts.append(bytes(b))
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data, self.parts = b"".join(self.parts), []
        return data


def export_zip(rows: list[tuple[dict, Optional[Path]]], chunk: int = 256 * 1024):
    """Stream a zip of calls.csv and the call audio, without building it in
    memory or on disk first. MP3 is already compressed, so audio is stored."""
    import zipfile
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(zipfile.ZipInfo("calls.csv", time.localtime()[:6]),
                    export_csv(rows), compress_type=zipfile.ZIP_DEFLATED)
        yield sink.take()
        for row, src in rows:
            if not src:
                continue
            when = datetime.fromtimestamp(max(row["started_unix"], 315619200))  # zip dates start 1980
            info = zipfile.ZipInfo(row["audio_file"], when.timetuple()[:6])
            try:
                with open(src, "rb") as f, zf.open(info, "w", force_zip64=True) as out:
                    while data := f.read(chunk):
                        out.write(data)
                        yield sink.take()
            except OSError as e:          # pruned mid-export: skip it
                log.warning("export: %s", e)
            yield sink.take()
    yield sink.take()
