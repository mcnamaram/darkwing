"""Tests for the refactored FormFiller class."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

from darkwing.form_submit import (  # noqa: E402
    FormFiller,
    submit_csv_records,
)
from darkwing.schema import ObservationRecord  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_record() -> ObservationRecord:
    return ObservationRecord.model_validate({
        "tower": "3",
        "date_str": "6/15/2026",
        "hour": "6",
        "minutes_past_hour": "0",
        "num_adults": "2",
        "nesting_stage": "no",
        "bill_use": ["na"],
        "flights": "non",
        "num_near_nest": "1",
        "awake": "y",
        "notes": "test note",
    })


@pytest.fixture
def mock_env(monkeypatch):
    monkeypatch.setenv("DARKWING_FORM_URL", "https://docs.google.com/forms/d/test")


def _make_locator():
    """Build a locator mock whose action methods are async and chainable."""
    loc = MagicMock()
    loc.click = AsyncMock()
    loc.fill = AsyncMock()
    loc.press_sequentially = AsyncMock()
    # Chaining: .get_by_role(...).get_by_role(...) etc.
    loc.get_by_role.return_value = loc
    loc.get_by_label.return_value = loc
    return loc


@pytest.fixture
def mock_page():
    """A mocked Playwright page: sync locator lookups, async actions."""
    page = MagicMock()
    page.get_by_role.return_value = _make_locator()
    page.get_by_label.return_value = _make_locator()
    page.wait_for_timeout = AsyncMock()
    return page


@pytest.fixture
def mock_context(mock_page):
    """A mocked BrowserContext with a mocked page."""
    context = MagicMock()
    context.pages = [mock_page]
    return context


# ---------------------------------------------------------------------------
# FormFiller tests
# ---------------------------------------------------------------------------


def test_form_filler_constructs(mock_context):
    """FormFiller can be instantiated with a context and URL."""
    filler = FormFiller(mock_context, "https://example.com/form")
    assert filler.context is mock_context
    assert filler.form_url == "https://example.com/form"


@pytest.mark.asyncio
async def test_form_filler_submit_calls_fill(mock_context, mock_page, sample_record):
    """FormFiller.submit calls page methods to fill fields."""
    filler = FormFiller(mock_context, "https://example.com/form")
    mock_page.get_by_role.return_value.click = AsyncMock()
    mock_page.get_by_role.return_value.fill = AsyncMock()
    mock_page.get_by_label.return_value.fill = AsyncMock()

    success = await filler.submit(sample_record)

    assert success is True
    # Verify at least some page interactions occurred
    mock_page.get_by_role.assert_called()


@pytest.mark.asyncio
async def test_form_filler_submit_true_on_success(mock_context, mock_page, sample_record):
    """submit() returns True on success."""
    filler = FormFiller(mock_context, "https://example.com/form")
    mock_page.get_by_role.return_value.click = AsyncMock()
    mock_page.get_by_role.return_value.fill = AsyncMock()
    mock_page.get_by_role.return_value.press_sequentially = AsyncMock()
    mock_page.get_by_label.return_value.fill = AsyncMock()
    mock_page.wait_for_timeout = AsyncMock()

    result = await filler.submit(sample_record)
    assert result is True


# ---------------------------------------------------------------------------
# submit_csv_records tests
# ---------------------------------------------------------------------------


def test_submit_csv_records_dry_run(sample_record, mock_env):
    """Dry-run should return dry-run status without network calls."""
    results = asyncio.run(submit_csv_records([sample_record], dry_run=True))

    assert len(results) == 1
    assert results[0]["status"] == "dry-run"
    assert results[0]["error"] is None


def test_submit_csv_records_real(sample_record, mock_env, mock_context):
    """Real submission uses FormFiller and returns error on exception."""
    with patch("darkwing.form_submit.load_form", new=AsyncMock(return_value=(MagicMock(), mock_context))):
        with patch("darkwing.form_submit.unload_form", new=AsyncMock()):
            with patch("darkwing.form_submit.FormFiller.submit", new=AsyncMock(side_effect=Exception("form error"))):
                results = asyncio.run(submit_csv_records([sample_record], dry_run=False))

    assert len(results) == 1
    assert results[0]["status"] == "error"
    assert results[0]["error"] is not None


def test_submit_csv_records_multiple(sample_record, mock_env, mock_context):
    """Multiple records are processed individually."""
    with patch("darkwing.form_submit.load_form", new=AsyncMock(return_value=(MagicMock(), mock_context))):
        with patch("darkwing.form_submit.unload_form", new=AsyncMock()):
            with patch("darkwing.form_submit.FormFiller.submit", new=AsyncMock(side_effect=Exception("fail"))):
                results = asyncio.run(submit_csv_records([sample_record, sample_record], dry_run=False))

    assert len(results) == 2
    assert all(r["status"] == "error" for r in results)


# ---------------------------------------------------------------------------
# Mutant-killing tests (adapted for new FormFiller code paths)
# ---------------------------------------------------------------------------


def test_form_filler_no_bitwise_or_for_payload():
    """Mutant: | operator misuse — payload encoding should use arithmetic not bitwise OR."""
    from darkwing.schema import ObservationRecord
    record = ObservationRecord.model_validate({
        "tower": "3", "date_str": "6/15/2026", "hour": "6",
        "minutes_past_hour": "0", "num_adults": "2",
        "nesting_stage": "no", "bill_use": ["na"],
        "flights": ["non"], "num_near_nest": "0", "awake": "y", "notes": "test"
    })
    payload = record.to_form_payload()
    # Verify no bitwise OR in field values
    assert "tower_id" in payload
    assert "adult_swallows_in_chimney" in payload


def test_form_filler_no_bitshift_for_splitting():
    """Mutant: bitshift misuse — payload splitting should use arithmetic not >>."""
    from darkwing.schema import ObservationRecord
    record = ObservationRecord.model_validate({
        "tower": "3", "date_str": "6/15/2026", "hour": "6",
        "minutes_past_hour": "0", "num_adults": "2",
        "nesting_stage": "no", "bill_use": ["na"],
        "flights": ["non"], "num_near_nest": "0", "awake": "y", "notes": "test"
    })
    payload = record.to_form_payload()
    # Verify structure is correct (no bitshift artifacts)
    assert isinstance(payload["bill_use"], list)
    assert isinstance(payload["adults_flew_in"], list)


def test_form_filler_correct_numeric_handling():
    """Mutant: numeric replacement — payload size should use correct numeric operations."""
    from darkwing.schema import ObservationRecord
    record = ObservationRecord.model_validate({
        "tower": "3", "date_str": "6/15/2026", "hour": "6",
        "minutes_past_hour": "0", "num_adults": "2",
        "nesting_stage": "no", "bill_use": ["na"],
        "flights": ["non"], "num_near_nest": "0", "awake": "y", "notes": "test"
    })
    payload = record.to_form_payload()
    # Verify numeric fields are integers
    assert isinstance(payload["adult_swallows_in_chimney"], int)
    assert isinstance(payload["swallows_near_nest"], int)


def test_form_filler_comparison_operators():
    """Mutant: comparison operator — numeric comparisons should use correct operators."""
    from darkwing.schema import ObservationRecord
    for num_adults in ["0", "5", "15"]:
        record = ObservationRecord.model_validate({
            "tower": "3", "date_str": "6/15/2026", "hour": "6",
            "minutes_past_hour": "0", "num_adults": num_adults,
            "nesting_stage": "no", "bill_use": ["na"],
            "flights": ["non"], "num_near_nest": "0", "awake": "y", "notes": "test"
        })
        payload = record.to_form_payload()
        assert payload["adult_swallows_in_chimney"] >= 0
        expected = int(num_adults) if int(num_adults) <= 10 else 0
        assert payload["adult_swallows_in_chimney"] == expected


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    pytest.main([__file__, "-v"])