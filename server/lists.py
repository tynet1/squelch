"""
Server-side mute and lockout lists, persisted to a small JSON file so they are
shared by every browser and auto-lockout keeps working with no tab open.
"""

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("squelch.lists")

KINDS = ("mute", "lockout", "alert")   # alert: push a notification when it goes active


def check_shape(raw) -> None:
    """Raise ValueError unless `raw` looks like a lists.json (used by restore)."""
    if not isinstance(raw, dict):
        raise ValueError("lists.json must be an object")
    for kind in KINDS:
        entries = raw.get(kind, [])
        if not isinstance(entries, list):
            raise ValueError(f"lists.json: {kind} must be a list")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"lists.json: {kind} entries must be objects")
            try:
                int(entry["tgid"])
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"lists.json: {kind} entry without a talkgroup number")


class TalkgroupLists:
    def __init__(self, path: Path):
        self.path = path
        self._data: dict[str, dict[int, str]] = {k: {} for k in KINDS}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("could not read %s: %s — starting with empty lists", self.path, e)
            return
        if not isinstance(raw, dict):
            log.warning("%s is not a JSON object — starting with empty lists", self.path)
            return
        for kind in KINDS:
            entries = raw.get(kind, [])
            if not isinstance(entries, list):
                log.warning("%s: %r is not a list — ignored", self.path, kind)
                continue
            for entry in entries:
                try:
                    self._data[kind][int(entry["tgid"])] = str(entry.get("tag") or "Unknown")
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.snapshot(), indent=2))
        os.replace(tmp, self.path)

    def snapshot(self) -> dict:
        return {
            kind: [{"tgid": t, "tag": tag} for t, tag in sorted(self._data[kind].items())]
            for kind in KINDS
        }

    def has(self, kind: str, tgid: int) -> bool:
        return int(tgid) in self._data[kind]

    def count(self, kind: str) -> int:
        return len(self._data[kind])

    def add(self, kind: str, tgid: int, tag: str = "") -> None:
        self._data[kind][int(tgid)] = (tag or "").strip()[:100] or "Unknown"
        self._save()

    def remove(self, kind: str, tgid: int) -> None:
        if self._data[kind].pop(int(tgid), None) is not None:
            self._save()

    def clear(self, kind: str) -> None:
        if self._data[kind]:
            self._data[kind].clear()
            self._save()

    def merge(self, kind: str, entries: list[tuple[int, str]]) -> None:
        """Add entries without overwriting tags already stored."""
        changed = False
        for tgid, tag in entries:
            if int(tgid) not in self._data[kind]:
                self._data[kind][int(tgid)] = (tag or "").strip()[:100] or "Unknown"
                changed = True
        if changed:
            self._save()

    def reload(self) -> None:
        """Re-read the file (after a settings restore replaced it)."""
        self._data = {k: {} for k in KINDS}
        self._load()
