"""
Tracker: check learn-mode candidates with OP25 (learn mode, stages 2 and 3).

For each candidate, strongest first, a private OP25 (multi_rx) is started on
the learn dongle with that one frequency as its control channel list and NAC
"any". If control-channel messages decode within LOCK_SECONDS it is a P25
control channel: OP25 stays on it for HARVEST_SECONDS while a learner keeps
the system's identity, site, secondary control channels, adjacent sites,
grants and units. A strong miss (STRONG_DB or more above the floor: simulcast,
or C4FM that the CQPSK demodulator can't take) is retried once with the C4FM
demodulator.

What doesn't decode as P25 gets one more try as a Motorola SmartNet/SmartZone
control channel (OP25's tk_smartnet, 3600 baud FSK) when it sits in a band
those systems use: 800 and 900 MHz, and VHF/UHF ("OBT"). SmartNet systems are
found and labelled with their system ID and site, but Squelch can't follow
them yet (its OP25 config is P25 only). Otherwise the candidate is "not P25",
or "strong but undecodable".

While OP25 sits on a P25 control channel it also sees the system's voice
frequencies (grants). Candidates on one of those are labelled "voice channel"
instead of "not P25": a busy Phase 2 TDMA voice channel is on nearly all the
time, so the sweep picks it up, but it carries no control channel messages.

Control channels the found system announces (secondaries, other sites) are
settled without another check when they were also candidates, and the ones
the sweep never saw are added to the queue, so neighbouring sites get
checked too.

This OP25 runs on its own ports (HTTP 8090, audio UDP 23457; settable with
SQUELCH_LEARN_OP25_PORT and SQUELCH_LEARN_AUDIO_PORT), so the normal status
poller and audio hub never see it.

A check where that OP25 never started (its port taken, the dongle busy, a
crash) is not a verdict: the candidate gets "error" with the reason from
OP25's log and counts as unchecked. If the first checks of a run all fail
that way the run stops with the reason, instead of labelling every
candidate. Its config goes next to the run's
sweep files.

Timing depends on the hardware spike: how long OP25 takes to lock a known
control channel decides LOCK_SECONDS (SQUELCH_LEARN_LOCK), and whether a
restart per candidate is fast enough or one OP25 should hunt a list instead.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import socket
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx

from . import op25_client, op25_config
from .learn_mode import LearnAbort, LearnRun
from .learner import Learner, adjacent_sites, identity, site_of
from .paths import ROOT
from .watchdog import extract_progress

log = logging.getLogger("squelch.learn")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


LOCK_SECONDS = _env_float("SQUELCH_LEARN_LOCK", 12)       # time to decode a control channel
HARVEST_SECONDS = _env_float("SQUELCH_LEARN_HARVEST", 45)  # time on a found control channel
STRONG_DB = 20.0
START_SECONDS = _env_float("SQUELCH_LEARN_START", 20)     # time for OP25 to start answering
START_FAILURES = 3        # a run stops if its first this many checks all fail to start
HTTP_PORT = op25_config.env_port("SQUELCH_LEARN_OP25_PORT", 8090)
AUDIO_PORT = op25_config.env_port("SQUELCH_LEARN_AUDIO_PORT", 23457)
OP25_APP = Path(os.getenv("SQUELCH_OP25_APP", str(ROOT / "op25" / "op25" / "gr-op25_repeater" / "apps")))
# Development: a command template run instead of multi_rx, e.g.
#   python3 scripts/mock_op25.py --http-port {port} --learn-cc {freq_hz} --audio udp://127.0.0.1:{audio}
OP25_CMD = os.getenv("SQUELCH_LEARN_OP25_CMD", "")


# SmartNet/SmartZone downlink bands and the tk_smartnet bandplan for each. The
# bandplan only turns channel numbers into voice frequencies; system ID and
# site decode without it. Most US 800 MHz systems are rebanded. VHF/UHF
# ("OBT") needs a per-system table we don't have, so there the bp_ values are
# placeholders: the system ID is right, voice frequencies are not.
SMARTNET_BANDS = [(851.0, 870.0, "800_rebanded"), (935.0, 941.0, "900"),
                  (136.0, 174.0, "OBT"), (380.0, 512.0, "OBT")]
SN_ID = re.compile(r"System ID ([0-9A-Fa-f]{4})")
SN_SITE = re.compile(r"Site (\d+)")


def smartnet_bandplan(freq_mhz: float) -> Optional[str]:
    return next((bp for lo, hi, bp in SMARTNET_BANDS if lo <= freq_mhz < hi), None)


def learn_config(freq_mhz: float, dongle: dict, sample_rate: int = 1000000, c4fm: bool = False) -> dict:
    """multi_rx config: one dongle, one channel, one candidate, NAC any."""
    system = {"name": "Learn", "control_channels": [f"{freq_mhz:.6f}".rstrip("0").rstrip(".")],
              "nac": "0", "wacn": "0", "sysid": "0", "modulation": "c4fm" if c4fm else "cqpsk"}
    sdr = op25_config.normalize_sdr({"mode": "single", "sample_rate": sample_rate,
                                     "control": {k: dongle[k] for k in ("serial", "gain", "ppm") if k in dongle}})
    cfg = op25_config.build_op25_config(system, sdr)
    cfg["terminal"]["terminal_type"] = f"http:127.0.0.1:{HTTP_PORT}"
    for ch in cfg["channels"]:
        ch["destination"] = f"udp://127.0.0.1:{AUDIO_PORT}"
    return cfg


def smartnet_config(freq_mhz: float, dongle: dict, sample_rate: int = 1000000) -> dict:
    """multi_rx config: one dongle on one candidate as a SmartNet control
    channel. No voice channel: this is only to identify the system."""
    cfg = learn_config(freq_mhz, dongle, sample_rate)
    ch = cfg["channels"][0]
    ch.update(demod_type="fsk", filter_type="fsk2", symbol_rate=3600, if_rate=18000, excess_bw=0.35,
              destination="smartnet", enable_analog="off")
    ch.pop("squelch_role", None)
    bandplan = smartnet_bandplan(freq_mhz) or "800_rebanded"
    chan = {"sysname": "Learn", "control_channel_list": cfg["trunking"]["chans"][0]["control_channel_list"],
            "tgid_tags_file": "", "tgid_hold_time": 2.0, "blacklist": "", "whitelist": "",
            "bandplan": bandplan}
    if bandplan == "OBT":
        chan.update(bp_base=round(freq_mhz - 1.0, 4), bp_base_spacing=0.0125, bp_base_offset=380)
    cfg["trunking"] = {"module": "tk_smartnet.py", "chans": [chan]}
    return cfg


def smartnet_system(update: Optional[list]) -> Optional[dict]:
    for msg in update or []:
        if isinstance(msg, dict) and msg.get("json_type") == "trunk_update":
            for val in msg.values():
                if isinstance(val, dict) and val.get("type") == "smartnet":
                    return val
    return None


def smartnet_identity(sys_: Optional[dict]) -> Optional[tuple[int, Optional[int]]]:
    """(system ID, site or None) from tk_smartnet's top_line; None until the
    system ID has been decoded."""
    line = (sys_ or {}).get("top_line") or ""
    m = SN_ID.search(line)
    if not m:
        return None
    site = SN_SITE.search(line)
    return int(m.group(1), 16), (int(site.group(1)) if site else None)


def voice_freqs(sys_: Optional[dict]) -> set[float]:
    """Voice frequencies (MHz) a trunk_update entry lists in frequency_data
    (keyed by Hz; JSON makes the keys strings)."""
    out = set()
    for k, v in ((sys_ or {}).get("frequency_data") or {}).items():
        if isinstance(v, dict) and v.get("type") == "voice":
            try:
                out.add(int(float(k)) / 1e6)
            except (TypeError, ValueError):
                pass
    return out


async def launch_op25(cfg: dict, freq_mhz: float, workdir: Path) -> asyncio.subprocess.Process:
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / "op25-learn.json"
    path.write_text(json.dumps(cfg, indent=2))
    if OP25_CMD:
        cmd = OP25_CMD.format(port=HTTP_PORT, audio=AUDIO_PORT, freq_hz=int(round(freq_mhz * 1e6)),
                              config=path).split()
        cwd = str(ROOT)
    else:
        cmd = ["/usr/bin/python3", str(OP25_APP / "multi_rx.py"), "-c", str(path), "-v", "1"]
        cwd = str(OP25_APP)
    env = dict(os.environ, PYTHONPATH=str(ROOT / "op25_ext"))
    log_file = open(workdir / "op25-learn.log", "ab")
    try:
        return await asyncio.create_subprocess_exec(*cmd, cwd=cwd, env=env, stdout=log_file,
                                                    stderr=log_file, start_new_session=True)
    finally:
        log_file.close()


async def stop_op25(proc) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), 8)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        await proc.wait()
    await asyncio.sleep(1.0)       # let libusb release the dongle


async def fetch_update() -> Optional[list]:
    async with httpx.AsyncClient() as client:
        return await op25_client.fetch_update(client, f"http://127.0.0.1:{HTTP_PORT}", timeout=2.0)


def port_problem(port: Optional[int] = None) -> Optional[str]:
    """Why the learn OP25 couldn't open its http terminal, or None. Binding
    127.0.0.1:N fails if anything holds 0.0.0.0:N, as waitress would."""
    port = port or HTTP_PORT
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
    except OSError:
        return (f"OP25 can't start: port {port} is in use by another program. "
                "Set SQUELCH_LEARN_OP25_PORT to a free port in squelch.env and restart Squelch.")
    finally:
        s.close()
    return None


class NoStart(Exception):
    """The learn OP25 never answered: it didn't run, so nothing was heard."""


def log_tail(path: Path, offset: int = 0) -> str:
    """The last non-empty line written to `path` after `offset`."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()[-8192:]
    except OSError:
        return ""
    lines = [ln.strip() for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    return lines[-1][:300] if lines else ""


def start_reason(tail: str, exited: bool) -> str:
    """Plain words for why OP25 didn't start, from the last line of its log."""
    low = tail.lower()
    if "address already in use" in low:
        why = f"port {HTTP_PORT} is in use (set SQUELCH_LEARN_OP25_PORT in squelch.env)"
    elif "rtlsdr" in low or "usb_claim_interface" in low or "no supported devices" in low:
        why = "the dongle is busy or missing"
    elif exited:
        why = "it exited"
    else:
        why = f"its http terminal on port {HTTP_PORT} never answered"
    return f"{why}: {tail}" if tail else why


def mhz(f: float) -> str:
    return f"{f:.5f}".rstrip("0").rstrip(".")


def _same(a: float, b: float) -> bool:
    return abs(a - b) < 0.003      # MHz; within half a raster step


class Tracker:
    def __init__(self, store, workdir: Callable[[LearnRun], Path],
                 launch: Callable[..., Awaitable[Any]] = launch_op25,
                 stop: Callable[[Any], Awaitable[None]] = stop_op25,
                 fetch: Callable[[], Awaitable[Optional[list]]] = fetch_update,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 lock_seconds: float = LOCK_SECONDS, harvest_seconds: float = HARVEST_SECONDS,
                 sample_rate: Optional[int] = None, start_seconds: float = START_SECONDS,
                 on_system: Optional[Callable[[LearnRun, int, bool], Awaitable[None]]] = None):
        self.store = store
        self.workdir = workdir
        self.launch, self.stop, self.fetch = launch, stop, fetch
        self.sleep, self.clock = sleep, clock
        self.lock_seconds, self.harvest_seconds = lock_seconds, harvest_seconds
        self.start_seconds = start_seconds
        self._starts: tuple[str, int, int] = ("", 0, 0)   # run id, checks that started, that didn't
        self.sample_rate = sample_rate
        self.on_system = on_system
        self.learner = Learner(store, enabled=True)
        self.status: Optional[dict] = None       # learn OP25's status, for clip tagging
        self.status_at = 0.0                     # monotonic time it was fetched

    async def __call__(self, run: LearnRun, cand: dict, dongle: dict) -> list[dict]:
        """Check one candidate; returns control channels to check next."""
        freq = cand["freq_mhz"]
        cand["verdict"] = "checking"
        run.stage = "checking"
        run.message = f"Checking {mhz(freq)} MHz with OP25."
        run.changed()
        strong = (cand.get("margin_db") or 0) >= STRONG_DB
        try:
            update = await self._try(run, cand, dongle, c4fm=False)
            if update is None and strong:
                run.message = f"{mhz(freq)} MHz is strong but didn't decode; trying the C4FM demodulator."
                run.changed()
                update = await self._try(run, cand, dongle, c4fm=True)
            if update is None and smartnet_bandplan(freq):
                run.message = f"{mhz(freq)} MHz isn't P25; trying it as a Motorola SmartNet control channel."
                run.changed()
                update = await self._try_smartnet(run, cand, dongle)
        except NoStart as e:
            # Nobody listened: not a verdict on the frequency.
            reason = str(e)
            cand.update(verdict="error", lsys_id=None, detail=f"not checked: OP25 didn't start ({reason})")
            log.warning("learn: OP25 didn't start for %s MHz: %s", mhz(freq), reason)
            self._count_start(run, ok=False)
            _, ok, failed = self._starts
            if ok == 0 and failed >= START_FAILURES:
                run.message = f"Stopped: OP25 can't start, so no candidate can be checked. Last reason: {reason}"
                run.changed()
                raise LearnAbort(run.message)
            run.changed()
            return self.take_pending()
        self._count_start(run, ok=True)
        if update is None:
            cand["verdict"] = "undecodable" if strong else "not_p25"
        return self.take_pending()

    def _count_start(self, run: LearnRun, ok: bool) -> None:
        run_id, good, bad = self._starts
        if run_id != run.id:
            good = bad = 0
        self._starts = (run.id, good + ok, bad + (not ok))

    async def _try(self, run: LearnRun, cand: dict, dongle: dict, c4fm: bool) -> Optional[list]:
        freq = cand["freq_mhz"]
        rate = self.sample_rate or self._sample_rate()
        offset = self._log_size(run)
        proc = await self.launch(learn_config(freq, dongle, rate, c4fm), freq, self.workdir(run))
        try:
            update = await self._wait_for_lock(proc=proc, run=run, offset=offset)
            if update is None:
                return None
            await self._harvest(run, cand, update)
            return update
        finally:
            await self.stop(proc)

    async def _try_smartnet(self, run: LearnRun, cand: dict, dongle: dict) -> Optional[list]:
        freq = cand["freq_mhz"]
        rate = self.sample_rate or self._sample_rate()
        offset = self._log_size(run)
        proc = await self.launch(smartnet_config(freq, dongle, rate), freq, self.workdir(run))
        try:
            update = await self._wait_for_lock(smartnet=True, proc=proc, run=run, offset=offset)
            if update is None:
                return None
            await self._harvest_smartnet(run, cand, update)
            return update
        finally:
            await self.stop(proc)

    @staticmethod
    def _sample_rate() -> int:
        try:
            return op25_config.load_sdr()["sample_rate"]
        except Exception:
            return 1000000

    def _log_path(self, run: LearnRun) -> Path:
        return Path(self.workdir(run)) / "op25-learn.log"

    def _log_size(self, run: LearnRun) -> int:
        try:
            return self._log_path(run).stat().st_size
        except OSError:
            return 0

    async def _wait_for_lock(self, smartnet: bool = False, proc: Any = None,
                             run: Optional[LearnRun] = None, offset: int = 0) -> Optional[list]:
        """The first update showing control channel messages moving and the
        system's identity, or None after lock_seconds. Raises NoStart if
        OP25 exits or its http terminal doesn't answer within start_seconds:
        then nothing was heard. The lock time counts from the first answer."""
        start = self.clock()
        answered = False
        baseline = None
        while True:
            if not answered:
                exited = getattr(proc, "returncode", None) is not None
                if exited or self.clock() - start >= self.start_seconds:
                    tail = log_tail(self._log_path(run), offset) if run is not None else ""
                    raise NoStart(start_reason(tail, exited))
            elif self.clock() - start >= self.lock_seconds:
                return None
            update = await self.fetch()
            if update is not None and not answered:
                answered = True
                start = self.clock()
            progress = extract_progress(update) if update else None
            if progress is not None:
                if baseline is None:
                    baseline = progress
                elif progress != baseline and (smartnet_identity(smartnet_system(update)) if smartnet
                                               else identity(op25_client.p25_system(update))):
                    return update
            await self.sleep(0.5)

    async def _harvest(self, run: LearnRun, cand: dict, update: list) -> None:
        sys_ = op25_client.p25_system(update) or {}
        wacn, sysid, nac = identity(sys_)
        new = self.store.saved_system_for(wacn, sysid) is None and \
            not any(s["wacn"] == wacn and s["sysid"] == sysid for s in self.store.list_learned_systems())
        self.learner.observe(update, source="learn")
        lsys = self.learner.lsys_id
        site = site_of(sys_) or {}
        label = f"system {wacn:X}-{sysid:X}" + (f", site {site['rfss']}-{site['site']}" if site else "")
        cand.update(verdict="p25_cc", lsys_id=lsys, detail=label)
        if lsys not in run.systems:
            run.systems.append(lsys)
            if self.on_system:
                try:
                    await self.on_system(run, lsys, new)
                except Exception:
                    log.exception("learn: new-system hook")
        run.stage = "tracking"
        run.message = f"{mhz(cand['freq_mhz'])} MHz is a P25 control channel ({label}). Collecting sites and talkgroups."
        run.changed()

        end = self.clock() + self.harvest_seconds
        last = update
        voice = voice_freqs(sys_)
        while self.clock() < end and run.deadline - time.time() > 2:
            await self.sleep(1.0)
            u = await self.fetch()
            if u:
                self.learner.observe(u, source="learn")
                last = u
                voice |= voice_freqs(op25_client.p25_system(u))
        self.learner.flush()
        self._settle_announced(run, last)
        self.label_voice(run, voice, label, lsys)

    def label_voice(self, run: LearnRun, voice: set[float], label: str, lsys: Optional[int] = None,
                    save: bool = False) -> None:
        """Candidates on a voice frequency of a system found this run are its
        voice channels, not unknown carriers. Ones already checked and
        marked "not P25" or undecodable are relabelled too."""
        for c in run.candidates:
            if c.get("verdict") not in ("", "not_p25", "undecodable") or c.get("source") == "announced":
                continue
            if any(_same(c["freq_mhz"], f) for f in voice):
                c.update(verdict="voice", lsys_id=lsys, detail=f"voice channel of {label}")
                if save:
                    try:
                        self.store.set_candidate_verdict(run.id, c["freq_mhz"], "voice", lsys, detail=c["detail"])
                    except Exception:
                        log.exception("learn: saving a voice channel verdict")
        run.changed()

    async def _harvest_smartnet(self, run: LearnRun, cand: dict, update: list) -> None:
        """Note what a SmartNet control channel says about itself: system ID,
        site, alternate control channels and adjacent sites. Talkgroups are
        not learned: Squelch can't follow a SmartNet system yet."""
        sys_ = smartnet_system(update) or {}
        sysid, site = smartnet_identity(sys_) or (0, None)
        kind = "SmartZone" if site is not None else "SmartNet"
        label = f"{kind} system {sysid:04X}" + (f", site {site}" if site is not None else "")
        cand.update(verdict="smartnet_cc", lsys_id=None, detail=label)
        run.stage = "tracking"
        run.message = (f"{mhz(cand['freq_mhz'])} MHz is a Motorola {label} control channel. "
                       "Noting its other control channels and sites.")
        run.changed()
        end = self.clock() + min(self.harvest_seconds, 20)
        last = sys_
        voice = voice_freqs(sys_)
        while self.clock() < end and run.deadline - time.time() > 2:
            await self.sleep(1.0)
            s = smartnet_system(await self.fetch())
            if s:
                last = s
                voice |= voice_freqs(s)
        sysid, site = smartnet_identity(last) or (sysid, site)
        announced = [(int(f) / 1e6, f"alternate control channel of {label}")
                     for f in last.get("secondary") or [] if isinstance(f, (int, float))]
        for k, v in (last.get("adjacent_data") or {}).items():
            try:
                f = int(float(k)) / 1e6
            except (TypeError, ValueError):
                continue
            announced.append((f, f"{kind} system {sysid:04X}, site {(v or {}).get('stid')} (announced)"))
        for freq, why in announced:
            match = next((c for c in run.candidates if _same(c["freq_mhz"], freq)), None)
            if match is not None and match.get("verdict") in ("", "not_p25", "undecodable") \
                    and match.get("source") != "announced":
                match.update(verdict="smartnet_cc", lsys_id=None, detail=why)
        if smartnet_bandplan(cand["freq_mhz"]) != "OBT":     # OBT voice frequencies are guesses
            self.label_voice(run, voice, label)
        run.changed()

    def _settle_announced(self, run: LearnRun, update: list) -> None:
        """Mark candidates the found system announces as its control
        channels, and queue the announced ones the sweep didn't see."""
        sys_ = op25_client.p25_system(update) or {}
        site = site_of(sys_) or {}
        announced = [(f, f"secondary control channel of site {site.get('rfss')}-{site.get('site')}")
                     for f in site.get("alt", [])]
        announced += [(a["cc"], f"site {a['rfss']}-{a['site']} (announced)") for a in adjacent_sites(sys_)
                      if (a["rfss"], a["site"]) != (site.get("rfss"), site.get("site"))]
        lsys = self.learner.lsys_id
        for freq, why in announced:
            match = next((c for c in run.candidates if _same(c["freq_mhz"], freq)), None)
            if match is None:
                run.candidates.append({"freq_mhz": freq, "verdict": "", "source": "announced",
                                       "detail": why, "power_db": None, "duty": None, "margin_db": None})
                self.pending.append(run.candidates[-1])
            elif not match.get("verdict"):
                if why.startswith("secondary"):
                    match.update(verdict="p25_cc", lsys_id=lsys, detail=why)
                else:
                    match["detail"] = why     # another site: still worth decoding to verify
        run.changed()

    async def listen(self, run: LearnRun, cand: dict, dongle: dict) -> None:
        """Stay on a found control channel for the rest of the run. OP25
        follows the voice grants, the learner counts talkgroups and units,
        and the learn call log (main.py) keeps a clip of each call, so new
        talkgroups have something to listen to before you name them."""
        freq = cand["freq_mhz"]
        proc = await self.launch(learn_config(freq, dongle, self.sample_rate or self._sample_rate()),
                                 freq, self.workdir(run))
        run.stage = "listening"
        voice: set[float] = set()
        try:
            while run.deadline - time.time() > 1:
                sent = self.clock()
                u = await self.fetch()
                if u:
                    self.learner.observe(u, source="learn")
                    self.status, self.status_at = op25_client.normalize_update(u), sent
                    new = voice_freqs(op25_client.p25_system(u)) - voice
                    if new:
                        voice |= new
                        label = (cand.get("detail") or "the system").split(" (")[0]
                        self.label_voice(run, new, label, self.learner.lsys_id, save=True)
                lsys = self.learner.lsys_id
                n = len(self.store.learned_talkgroups(lsys, unknown_only=True)) if lsys else 0
                msg = (f"Listening on {mhz(freq)} MHz until the time limit: {n} talkgroup"
                       f"{'s' if n != 1 else ''} with no name so far, with clips in Groups → Unknown.")
                if msg != run.message:
                    run.message = msg
                    run.changed()
                await self.sleep(1.0)
        finally:
            self.learner.flush()
            self.status = None
            await self.stop(proc)

    def call_info(self, since: float) -> Optional[dict]:
        """For the learn call log: the call on the air, from a status taken
        after `since` (monotonic)."""
        s = self.status
        if not s or self.status_at < since or not s.get("tgid"):
            return None
        return {"tgid": s["tgid"], "tag": s.get("tgid_tag") or "", "system": "Learn mode",
                "src": s.get("src_addr") or None, "freq": s.get("du_freq") or None,
                "emergency": bool(s.get("emergency"))}

    @property
    def pending(self) -> list:
        if not hasattr(self, "_pending"):
            self._pending: list[dict] = []
        return self._pending

    def take_pending(self) -> list[dict]:
        out, self._pending = self.pending, []
        return out
