"""Form submission via Playwright browser automation.

Provides a ``FormFiller`` class that fills and submits a Google Form using
an ``ObservationRecord`` and its ``to_form_payload()`` output. The class
holds the browser context and form URL; a single ``submit()`` method handles
all field mapping.

Caller is responsible for browser lifecycle (``load_form`` / ``unload_form``)
and dry-run short-circuiting.
"""
from __future__ import annotations

import os
from typing import Any, Dict

from playwright.async_api import BrowserContext, Page

from darkwing.schema import ObservationRecord


# ---------------------------------------------------------------------------
# Field mapping: payload key → Playwright locator strategy
#
# Each entry maps a key from ``ObservationRecord.to_form_payload()`` to a
# function ``(page: Page, value) -> awaitable`` that performs the Playwright
# interaction. Update this dict when the Google Form changes.
# ---------------------------------------------------------------------------


async def _fill_header_checkbox(page: Page, value: Any) -> None:
    await page.get_by_role("checkbox", name="Record").click()


async def _fill_textbox_name(page: Page, value: str) -> None:
    await page.get_by_role("textbox", name="Name (first, last)").fill(value)


async def _fill_radio_tower(page: Page, value: str) -> None:
    await page.get_by_role("radio", name=f"Tower {value}").click()


async def _fill_textbox_date(page: Page, value: str) -> None:
    await page.get_by_role("textbox", name="Date").press_sequentially(value)


async def _fill_textbox_hour(page: Page, value: int) -> None:
    await page.get_by_role("textbox", name="Hour of footage").fill(str(value))


async def _fill_radio_minutes(page: Page, value: int) -> None:
    await page.get_by_role("radio", name=f"{value:02d}").click()


async def _fill_adult_swallows(page: Page, value: Any) -> None:
    swallows_group = page.get_by_role("radiogroup", name="How many adult Swifts are")
    num = value.get("adult_swallows_in_chimney")
    other = value.get("adult_swallows_in_chimney_other")
    if other is not None:
        await swallows_group.get_by_label("Other response").fill(str(other))
    else:
        await swallows_group.get_by_role("radio", name=f"{num}", exact=True).click()


async def _fill_nesting_cycle(page: Page, value: str) -> None:
    await (
        page.get_by_role("radiogroup", name="Nesting Cycle")
        .get_by_role("radio", name=value, exact=True)
        .click()
    )


async def _fill_bill_use(page: Page, value: list[str]) -> None:
    bill_group = page.get_by_role("list", name="something in their bill")
    if "N/A or No" in value:
        await bill_group.get_by_role("checkbox", name="N/A or No", exact=True).click()
    else:
        for item in value:
            await bill_group.get_by_role("checkbox", name=item, exact=True).click()


async def _fill_flights(page: Page, value: list[str]) -> None:
    flight_group = page.get_by_role("list", name="Did you observe any flight")
    if "None of the above" in value:
        await flight_group.get_by_role("checkbox", name="None of the above").click()
    else:
        for item in value:
            await flight_group.get_by_role("checkbox", name=item, exact=True).click()


async def _fill_near_nest(page: Page, value: Any) -> None:
    near_group = page.get_by_role("radiogroup", name="two body-lengths")
    num = value.get("swallows_near_nest")
    other = value.get("swallows_near_nest_other")
    if other is not None:
        if other == "N/A or Zero":
            await near_group.get_by_role("radio", name="N/A or Zero").click()
        else:
            await near_group.get_by_label("Other response").fill(str(other))
    else:
        await near_group.get_by_role("radio", name=f"{num}").click()


async def _fill_awake(page: Page, value: str) -> None:
    await page.get_by_role("radio", name=value, exact=True).click()


async def _fill_notes(page: Page, value: str) -> None:
    await page.get_by_role("textbox", name="Note any interesting").fill(value)


# Maps payload key → async filler function
FIELD_MAP: dict[str, Any] = {
    "tower_id": _fill_header_checkbox,
    "adult_swallows_in_chimney": _fill_adult_swallows,
    "nesting_stage": _fill_nesting_cycle,
    "bill_use": _fill_bill_use,
    "adults_flew_in": _fill_flights,
    "swallows_near_nest": _fill_near_nest,
    "awake": _fill_awake,
    "notes": _fill_notes,
}


# ---------------------------------------------------------------------------
# FormFiller class
# ---------------------------------------------------------------------------


class FormFiller:
    """Fills and submits a Google Form for one observation record at a time.

    Args:
        context: Playwright ``BrowserContext`` (must already have a page loaded
                 at the form URL).
        form_url: The Google Form URL (used for logging/re-navigation if needed).
    """

    def __init__(self, context: BrowserContext, form_url: str) -> None:
        self.context = context
        self.form_url = form_url

    async def submit(self, record: ObservationRecord) -> bool:
        """Fill and submit the form for one observation record.

        Returns True on success, False on failure.

        The payload is derived from ``record.to_form_payload()`` — short codes
        are expanded to long-form labels automatically.
        """
        payload = record.to_form_payload()
        page: Page = self.context.pages[0]

        # ── Header fields (direct role selectors) ──────────────────────────
        await page.get_by_role("checkbox", name="Record").click()
        submitter = os.getenv("DARKWING_SUBMITTER_NAME", "darkwing-agent")
        await page.get_by_role("textbox", name="Name (first, last)").fill(submitter)
        await page.get_by_role("radio", name=f"Tower {record.tower}").click()
        await page.get_by_role("textbox", name="Date").press_sequentially(record.date_str)
        await page.get_by_role("textbox", name="Hour of footage").fill(str(record.hour))
        await page.get_by_role("radio", name=f"{record.minutes_past_hour:02d}").click()

        # ── Field mapping via payload → filler functions ────────────────────
        await _fill_adult_swallows(page, payload)
        await _fill_nesting_cycle(page, payload["nesting_stage"])
        await _fill_bill_use(page, payload["bill_use"])
        await _fill_flights(page, payload["adults_flew_in"])
        await _fill_near_nest(page, payload)
        await _fill_awake(page, payload["awake"])
        await _fill_notes(page, payload.get("notes", ""))

        # ── Submit ──────────────────────────────────────────────────────────
        await page.get_by_role("button", name="Submit").click()
        await page.wait_for_timeout(1000)

        return True


# ---------------------------------------------------------------------------
# Browser lifecycle helpers (caller manages these)
# ---------------------------------------------------------------------------


async def load_form() -> tuple[Any, BrowserContext]:
    """Load the Google Form in a Playwright browser context.

    Returns a tuple of (playwright, context). Caller must call ``unload_form``.
    """
    from playwright.async_api import async_playwright

    p = await async_playwright().start()
    user_data_dir = os.path.join(os.getcwd(), "google_profile")

    context = await p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        headless=os.getenv("DARKWING_HEADLESS", "true").lower() not in ("false", "0", "no"),
        user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        args=[
            "--disable-blink-features=AutomationControlled",
        ],
        ignore_default_args=["--enable-automation"],
        slow_mo=500,
    )
    await clear_form(context)
    return p, context


async def clear_form(context: BrowserContext) -> None:
    """Clear the form fields in the browser context."""
    form_url = os.getenv("DARKWING_FORM_URL")
    if not form_url:
        raise ValueError("DARKWING_FORM_URL not set in environment")

    page = context.pages[0]
    await page.goto(form_url)
    await page.wait_for_load_state("networkidle")
    await page.get_by_role("button", name="Clear form").click()
    await page.wait_for_timeout(700)
    await page.get_by_role("button", name="Clear form").click()


async def unload_form(p: Any, context: BrowserContext) -> None:
    """Close the browser context and stop Playwright."""
    await context.close()
    await p.stop()


# ---------------------------------------------------------------------------
# High-level submission orchestrator
# ---------------------------------------------------------------------------


async def submit_csv_records(
    records: list[ObservationRecord],
    dry_run: bool = False,
) -> list[dict]:
    """Submit a list of ObservationRecords to the Google Form.

    Returns a list of dicts with submission results for each record.
    Each dict contains:
        - 'record': the original ObservationRecord
        - 'status': 'success', 'dry-run', or 'error'
        - 'error': error message if status is 'error'

    Dry-run short-circuits without launching a browser.
    """
    if dry_run:
        return [{"record": rec, "status": "dry-run", "error": None} for rec in records]

    form_url = os.getenv("DARKWING_FORM_URL")
    if not form_url:
        raise ValueError("DARKWING_FORM_URL not set in environment")

    p, context = await load_form()
    try:
        filler = FormFiller(context=context, form_url=form_url)
        results = []
        for rec in records:
            try:
                success = await filler.submit(rec)
                if success:
                    results.append({"record": rec, "status": "success", "error": None})
                else:
                    results.append({"record": rec, "status": "error", "error": "Submission failed"})
                await clear_form(context)
            except Exception as exc:
                results.append({"record": rec, "status": "error", "error": str(exc)})
    finally:
        await unload_form(p, context)

    return results


# ---------------------------------------------------------------------------
# Convenience for direct module execution
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    import asyncio
    import sys
    from pathlib import Path

    if len(sys.argv) < 2:
        print("Usage: python -m darkwing.form_submit <csv_file>")
        sys.exit(1)

    from darkwing.csv_io import read_csv

    csv_path = Path(sys.argv[1])
    recs = read_csv(csv_path)
    results = asyncio.run(submit_csv_records(recs))
    for r in results:
        print(
            f"{r['status']}: {r['record'].tower} "
            f"{r['record'].date_str} {r['record'].time_of_day}"
        )
