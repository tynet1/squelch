"""
What learn mode actually does with the dongles (see learn_mode.py for the
takeover around it).

  1. Sweep   rtl_power across each chosen band (sweeper.py); narrow carriers
             that are on in nearly every pass become candidates.
  2. Check   OP25 on each candidate, strongest first; keep it if control
             messages decode (tracker, next phase).

With two dongles the first sweeps while the second checks; with one they
take turns: every band is swept first, then the candidates are checked.

Raw sweeps are kept in $SQUELCH_DATA_DIR/learn/<run>/<band>.csv (a month)
so a run can be replayed, and so real captures can become test data.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

from . import sweeper
from .learn_mode import BANDS, LearnAbort, LearnRun
from .paths import DATA_DIR

log = logging.getLogger("squelch.learn")

SWEEP_DIR = DATA_DIR / "learn"
PASSES = 6
LISTEN_MIN = 60          # seconds left worth parking on a found system for
KEEP_DAYS = 30

SweepFn = Callable[..., Awaitable[list]]
# check(run, candidate, dongle) sets candidate["verdict"] and returns more
# candidates to check (control channels the system it found announces).
CheckFn = Callable[[LearnRun, dict, dict], Awaitable[None]]


def summarize(cands: list[dict]) -> str:
    def n(count: int, word: str) -> str:
        return f"{count} {word}{'s' if count != 1 else ''}"
    count = {v: sum(1 for c in cands if c.get("verdict") == v)
             for v in ("p25_cc", "smartnet_cc", "voice", "error")}
    parts = [n(count["p25_cc"], "P25 control channel")]
    if count["smartnet_cc"]:
        parts.append(n(count["smartnet_cc"], "SmartNet control channel"))
    if count["voice"]:
        parts.append(n(count["voice"], "voice channel") + " of found systems")
    text = f"Checked {len(cands) - count['error']} candidates: " + ", ".join(parts) + "."
    if count["error"]:
        text += (f" {n(count['error'], 'candidate')} couldn't be checked because OP25 didn't start"
                 " (see each one for the reason).")
    return text


class Engine:
    def __init__(self, store, sweep: SweepFn = sweeper.sweep, check: Optional[CheckFn] = None,
                 passes: int = PASSES, sweep_dir: Optional[Path] = None):
        self.store = store
        self.sweep = sweep
        self.check = check
        self.passes = passes
        self.sweep_dir = sweep_dir or SWEEP_DIR

    async def __call__(self, run: LearnRun) -> None:
        self._prune()
        folder = self.sweep_dir / run.id
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            folder = None
        sweeper_dongle = run.dongles[0]
        queue: asyncio.Queue = asyncio.Queue()
        checker = None
        if self.check and len(run.dongles) > 1:
            # Two dongles: the second checks candidates while the first sweeps.
            checker = asyncio.create_task(self._check_loop(run, queue, run.dongles[1]))
        try:
            for band in run.bands:
                await self._sweep_band(run, band, sweeper_dongle, folder, queue)
            if self.check is None:
                n = len(run.candidates)
                run.stage = "done"
                run.message = (f"Swept {len(run.bands)} band{'s' if len(run.bands) != 1 else ''}: "
                               f"{n} always-on carrier{'s' if n != 1 else ''}. Checking them with OP25 "
                               "comes in the next update.")
                run.changed()
                return
            await queue.put(None)
            if checker:
                await checker
            else:
                await self._check_loop(run, queue, sweeper_dongle)
            found = [c for c in run.candidates if c.get("verdict") == "p25_cc"]
            summary = summarize(run.candidates)
            listen = getattr(self.check, "listen", None)
            found = [c for c in found if c.get("lsys_id")]
            if found and listen and run.deadline - time.time() > LISTEN_MIN:
                # Use the time left on the found system you have set up the
                # least: a new one first, strongest control channel.
                saved = {s["id"]: s["system_id"] for s in self.store.list_learned_systems()}
                best = sorted(found, key=lambda c: (saved.get(c["lsys_id"]) is not None,
                                                    -(c.get("margin_db") or 0)))[0]
                run.message = summary
                run.changed()
                await listen(run, best, run.dongles[-1])
            run.stage = "done"
            run.message = summary
            run.changed()
        finally:
            if checker and not checker.done():
                checker.cancel()

    async def _sweep_band(self, run: LearnRun, band: str, dongle: dict, folder: Optional[Path],
                          queue: asyncio.Queue) -> None:
        b = BANDS[band]
        run.stage = "sweeping"
        run.message = f"Sweeping {b['label']} for always-on carriers."
        run.sweep[band] = {"done": 0.0, "passes": 0}
        run.changed()
        last = [0.0]

        def progress(done: float, passes: int) -> None:
            frac = min(1.0, (passes + done) / self.passes) if done < 1.0 else 1.0
            run.sweep[band] = {"done": round(frac, 3), "passes": passes}
            if time.monotonic() - last[0] > 1.0:
                last[0] = time.monotonic()
                run.changed()

        passes = await self.sweep(dongle.get("serial") or "0", b["lo"], b["hi"], self.passes,
                                  ppm=dongle.get("ppm") or 0, gain=sweeper.gain_db(dongle.get("gain", "")),
                                  on_progress=progress,
                                  save_to=str(folder / f"{band}.csv") if folder else None)
        found = [c.as_dict() for c in sweeper.find_candidates(passes)]
        known = {c["freq_mhz"] for c in run.candidates}
        new = [dict(c, band=band, verdict="") for c in found if c["freq_mhz"] not in known]
        run.candidates.extend(new)
        run.candidates.sort(key=lambda c: (c.get("verdict") != "p25_cc", -(c.get("margin_db") or 0)))
        run.sweep[band] = {"done": 1.0, "passes": len(passes)}
        try:
            self.store.save_candidates(run.id, new)
        except Exception:
            log.exception("learn: saving candidates")
        run.changed()
        for c in sorted(new, key=lambda c: -c["margin_db"]):
            await queue.put(c)

    async def _check_loop(self, run: LearnRun, queue: asyncio.Queue, dongle: dict) -> None:
        extra: list[dict] = []        # control channels announced by systems found so far
        sweeping = True
        while True:
            if sweeping:
                cand = await queue.get()
                if cand is None:
                    sweeping = False
                    continue
            elif extra:
                cand = extra.pop(0)
            else:
                return
            if cand.get("verdict"):
                # Already settled (announced by a system found earlier).
                try:
                    self.store.set_candidate_verdict(run.id, cand["freq_mhz"], cand["verdict"],
                                                     cand.get("lsys_id"), detail=cand.get("detail", ""))
                except Exception:
                    pass
                continue
            try:
                more = await self.check(run, cand, dongle)
            except LearnAbort:
                self._save_verdict(run, cand)
                raise
            extra.extend(more or [])
            try:
                if cand.get("source") == "announced":
                    self.store.save_candidates(run.id, [cand])
                self.store.set_candidate_verdict(run.id, cand["freq_mhz"], cand.get("verdict", ""),
                                                 cand.get("lsys_id"), detail=cand.get("detail", ""))
                # A check can settle others too (voice channels of the system
                # it found, a SmartNet system's alternates): save those now.
                for c in run.candidates:
                    if c is not cand and c.get("verdict") in ("voice", "smartnet_cc"):
                        self.store.set_candidate_verdict(run.id, c["freq_mhz"], c["verdict"],
                                                         c.get("lsys_id"), detail=c.get("detail", ""))
            except Exception:
                log.exception("learn: saving a verdict")
            run.changed()

    def _save_verdict(self, run: LearnRun, cand: dict) -> None:
        try:
            self.store.set_candidate_verdict(run.id, cand["freq_mhz"], cand.get("verdict", ""),
                                             cand.get("lsys_id"), detail=cand.get("detail", ""))
        except Exception:
            log.exception("learn: saving a verdict")

    def _prune(self) -> None:
        cutoff = time.time() - KEEP_DAYS * 86400
        try:
            for d in self.sweep_dir.iterdir():
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
