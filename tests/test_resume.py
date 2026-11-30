"""Tests for the shared ResumeLedger class."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, Optional

import pytest

from darkwing.resume import ResumeLedger, csv_io_ledger, windows_ledger


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_log_path(tmp_path: Path) -> Path:
    return tmp_path / "test.jsonl"


# ---------------------------------------------------------------------------
# ResumeLedger core behavior
# ---------------------------------------------------------------------------


def test_completed_keys_empty_when_file_missing(tmp_log_path):
    """No file → empty key set."""
    ledger = ResumeLedger(tmp_log_path, lambda rec: rec.get("k", ""))
    assert ledger.completed_keys() == set()


def test_completed_keys_from_jsonl(tmp_log_path):
    """Read keys from JSONL file."""
    ledger = ResumeLedger(tmp_log_path, lambda rec: rec.get("window_id", ""))
    ledger.append({"window_id": "T3_06152026_0600"})
    ledger.append({"window_id": "T3_06152026_0620"})
    keys = ledger.completed_keys()
    assert keys == {"T3_06152026_0600", "T3_06152026_0620"}


def test_is_done_and_pending(tmp_log_path):
    """is_done() and pending() filter correctly."""
    ledger = ResumeLedger(tmp_log_path, lambda rec: rec.get("k", ""))
    ledger.append({"k": "a"})
    ledger.append({"k": "b"})
    ledger.append({"k": "c"})

    assert ledger.is_done("a") is True
    assert ledger.is_done("z") is False
    assert ledger.pending(["a", "b", "c", "d"]) == ["d"]


def test_malformed_entries_skipped(tmp_log_path):
    """Malformed JSONL entries are skipped silently."""
    ledger = ResumeLedger(tmp_log_path, lambda rec: rec.get("k", ""))
    ledger.append({"k": "valid"})
    with tmp_log_path.open("a") as f:
        f.write('not valid json\n')
        f.write('{"k": null}\n')

    keys = ledger.completed_keys()
    assert keys == {"valid"}


def test_key_fn_exception_skipped(tmp_log_path):
    """Exceptions in key_fn are skipped silently."""
    def bad_key(rec):
        raise ValueError("bad")

    ledger = ResumeLedger(tmp_log_path, bad_key)
    ledger.append({"anything": "true"})

    keys = ledger.completed_keys()
    assert keys == set()


def test_append_creates_parent_dirs(tmp_log_path):
    """Parent directories are created on append."""
    nested = tmp_log_path.parent / "sub" / "nested.jsonl"
    ledger = ResumeLedger(nested, lambda rec: rec.get("k", ""))
    ledger.append({"k": "a"})
    assert nested.exists()


# ---------------------------------------------------------------------------
# Status filter behavior
# ---------------------------------------------------------------------------


def test_status_filter_permissive_none(tmp_log_path):
    """status_filter=None → all entries count as done."""
    ledger = ResumeLedger(tmp_log_path, lambda rec: rec.get("k", ""))
    ledger.append({"k": "a", "status": "success"})
    ledger.append({"k": "b", "status": "error"})
    keys = ledger.completed_keys()
    assert keys == {"a", "b"}


def test_status_filter_success_only(tmp_log_path):
    """status_filter='success' → only success entries count as done."""
    ledger = ResumeLedger(tmp_log_path, lambda rec: rec.get("k", ""), status_filter="success")
    ledger.append({"k": "a", "status": "success"})
    ledger.append({"k": "b", "status": "error"})
    ledger.append({"k": "c", "status": "success"})
    keys = ledger.completed_keys()
    assert keys == {"a", "c"}


# ---------------------------------------------------------------------------
# csv_io_ledger and windows_ledger
# ---------------------------------------------------------------------------


def test_csv_io_ledger(tmp_log_path):
    """csv_io_ledger uses success-only filter."""
    ledger = csv_io_ledger(tmp_log_path)
    rec = {
        "tower": "3", "date_str": "06/15/2026", "hour": "6", "minutes_past_hour": "0",
        "nesting_stage": "no", "bill_use": "na", "flights": "non", "num_near_nest": "0",
        "awake": "y", "notes": "test",
    }
    ledger.append({"record": rec, "status": "success"})
    ledger.append({"record": rec, "status": "error"})
    keys = ledger.completed_keys()
    assert len(keys) == 1
    assert "3|06/15/2026|06:00" in keys


def test_windows_ledger(tmp_log_path):
    """windows_ledger counts all entries as done."""
    ledger = windows_ledger(tmp_log_path)
    ledger.append({"window_id": "T3_06152026_0600"})
    ledger.append({"window_id": "T3_06152026_0620"})
    keys = ledger.completed_keys()
    assert keys == {"T3_06152026_0600", "T3_06152026_0620"}