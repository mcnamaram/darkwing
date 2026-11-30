"""Shared JSON-Lines resume ledger for append-only, filterable logs.

Both the CSV submission log and the detector review index need to resume from
already-processed identity keys. This module provides a single implementation
of the common pattern: read JSONL, extract identity keys via a caller-provided
key function, filter by status, and append new entries.

Design principles:
- One implementation, two adapters (csv_io key_fn + windows key_fn) = real seam.
- Configurable status filter: strict (success-only for retries) or permissive
  (all entries for detector windows).
- Pure functions for testability; no CLI, no env vars.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set


# ---------------------------------------------------------------------------
# Core ledger class
# ---------------------------------------------------------------------------


class ResumeLedger:
    """Append-only JSONL ledger with resume key extraction.

    Args:
        path: Path to the JSONL file.
        key_fn: Function mapping a parsed JSON dict to its identity key string.
                e.g. lambda rec: f"{rec['tower']}|{rec['date_str']}|{rec['time_of_day']}"
                or lambda rec: rec.get('window_id', '')
        status_filter: Optional status value that marks an entry as "done".
                       If None, any entry with a valid key counts as done.
                       If a string (e.g. "success"), only entries with that
                       status value are considered done.
    """

    def __init__(
        self,
        path: Path,
        key_fn: Callable[[Dict[str, Any]], str],
        status_filter: Optional[str] = None,
    ) -> None:
        self.path = Path(path)
        self._key_fn = key_fn
        self._status_filter = status_filter
        self._completed_keys: Optional[Set[str]] = None

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    def completed_keys(self) -> Set[str]:
        """Return the set of identity keys already processed (cached after first call)."""
        if self._completed_keys is None:
            self._completed_keys = self._load_keys()
        return self._completed_keys

    def is_done(self, key: str) -> bool:
        """Check if a given identity key is already completed."""
        return key in self.completed_keys()

    def pending(self, all_keys: Iterable[str]) -> List[str]:
        """Filter ``all_keys`` to only those not yet completed."""
        done = self.completed_keys()
        return [k for k in all_keys if k not in done]

    def append(self, entry: Dict[str, Any]) -> None:
        """Append one entry to the ledger (JSONL line).

        Does NOT update the cached completed_keys — callers should call
        `completed_keys()` again if they need the refreshed set.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def read_all(self) -> List[Dict[str, Any]]:
        """Read all entries from the ledger (for inspection/debugging).

        Malformed JSONL lines are silently skipped.
        """
        if not self.path.exists():
            return []
        records: List[Dict[str, Any]] = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    # Malformed line — skip silently
                    continue
        return records

    # -----------------------------------------------------------------------
    # Internal
    # -----------------------------------------------------------------------

    def _load_keys(self) -> Set[str]:
        """Load completed keys from the JSONL file."""
        keys: Set[str] = set()
        if not self.path.exists():
            return keys

        for entry in self.read_all():
            try:
                key = self._key_fn(entry)
            except Exception:
                # Malformed entry — skip silently
                continue

            # Apply status filter if configured
            if self._status_filter is not None:
                if entry.get("status") != self._status_filter:
                    continue

            if key:
                keys.add(key)

        return keys


# ---------------------------------------------------------------------------
# Convenience: build standard ledgers for the two call sites
# ---------------------------------------------------------------------------


def csv_io_ledger(log_path: Path) -> ResumeLedger:
    """Resume ledger for CSV submission log (success-only filter)."""

    def key_fn(entry: Dict[str, Any]) -> str:
        rec = entry.get("record", {})
        try:
            # Validate via ObservationRecord to reject malformed entries
            # (e.g., tower="not-a-tower"). Silent skip on failure.
            from darkwing.schema import ObservationRecord
            parsed = ObservationRecord.model_validate(rec)
            time_of_day = parsed.time_of_day
            return f"{parsed.tower}|{parsed.date_str}|{time_of_day}"
        except Exception:
            # Malformed entry — return empty key so it won't be added to done set
            return ""

    return ResumeLedger(
        path=log_path,
        key_fn=key_fn,
        status_filter="success",
    )


def windows_ledger(manifest_path: Path) -> ResumeLedger:
    """Resume ledger for detector review index (all entries are terminal)."""

    def key_fn(entry: Dict[str, Any]) -> str:
        return entry.get("window_id", "")

    return ResumeLedger(
        path=manifest_path,
        key_fn=key_fn,
        status_filter=None,  # all entries count as done
    )