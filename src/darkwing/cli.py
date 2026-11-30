"""CLI for DarkWing: submit or validate observation CSVs."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from darkwing.pipeline import (
    DetectionConfig,
    DetectionPipeline,
    PipelineConfig,
)
from darkwing.schema import ObservationRecord


DEFAULT_LOG_PATH = Path("submitted_log.jsonl")
DETECTOR_VERSION = "detector-v1"
OBSERVATION_SPAN_SEC = 60  # seconds

_MIN_BIRD_FRAMES = 2
_MIN_PERSIST_FRAC = 0.40
_GLARE_PERSIST_FRAC = 0.30
_VLM_CONFIDENCE_THRESHOLD = 0.6
_VLM_DEMOTION_CONFIDENCE = 0.8


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _trace(msg: str) -> None:
    """Emit a trace message when DARKWING_TRACE_CLI=1."""
    if os.environ.get("DARKWING_TRACE_CLI", "").lower() in ("1", "true", "yes"):
        import logging
        _logger = logging.getLogger(__name__)
        if not _logger.handlers:
            _handler = logging.StreamHandler()
            _handler.setFormatter(logging.Formatter("[TRACE] %(message)s"))
            _logger.addHandler(_handler)
            _logger.setLevel(logging.DEBUG)
        _logger.propagate = False
        _logger.debug(msg)


# ---------------------------------------------------------------------------
# cmd_detect — thin adapter over DetectionPipeline
# ---------------------------------------------------------------------------


async def cmd_detect(args: argparse.Namespace) -> int:
    """Run detection over local footage and emit a review index (JSONL).

    Offline-first: reads from local mp4 via --source-path. A camera/RTSP
    source (plan R1) plugs into the same open_source() factory later.

    If VLM is configured (VLM_PROVIDER env var), REVIEW windows are sent to
    the VLM agent, which appends an ``ai_observation`` proposal to the review
    index for human audit.

    Parameters are read from the parsed argparse namespace (see ``main`` for
    the full argument spec).
    """
    # Build VLM-aware configuration.
    vlm_provider = os.environ.get('VLM_PROVIDER')
    vlm_agent = None
    if vlm_provider:
        from darkwing.agent import ObservationAgent
        vlm_agent = ObservationAgent()

    pipeline_config = PipelineConfig(
        enable_binary_check=bool(vlm_provider),
        enable_demotion_check=bool(vlm_provider),
        enable_backfill=bool(vlm_provider),
        enable_ai_observer=bool(vlm_provider),
    )
    detection_config = DetectionConfig(
        min_bird_frames=_MIN_BIRD_FRAMES,
        min_persist_frac=_MIN_PERSIST_FRAC,
        glare_persist_frac=_GLARE_PERSIST_FRAC,
    )

    pipeline = DetectionPipeline(
        config=detection_config,
        pipeline_config=pipeline_config,
        vlm_adapter=vlm_agent,
    )

    manifest = await pipeline.run(
        date=args.date,
        tower=args.tower,
        out_dir=Path(args.out_dir),
        hours=args.hours,
        source=args.source,
        source_path=Path(args.source_path) if args.source_path else None,
    )

    return 0


# ---------------------------------------------------------------------------
# cmd_validate
# ---------------------------------------------------------------------------


def cmd_validate(args: argparse.Namespace) -> int:
    """Validate a CSV file and print results. Exit 0 if clean, 1 if errors."""
    try:
        from darkwing.csv_io import read_csv
        records = read_csv(Path(args.csv_path))
        print(f"✓ {len(records)} record(s) validated successfully.")
        if records:
            print("Tower  Date       Time   Adults      Nesting Stage")
            for r in records:
                print(f"  - {r.tower}  {r.date_str} {r.time_of_day}  "
                    f"{r.num_adults} adult(s)  {r.nesting_stage}")
        return 0
    except Exception as exc:
        print(f"✗ Validation failed: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# cmd_submit
# ---------------------------------------------------------------------------


def cmd_submit(args: argparse.Namespace) -> int:
    """Submit a CSV file, one record at a time, to the Google Form."""
    try:
        from darkwing.csv_io import read_csv
        records = read_csv(Path(args.csv_path))
    except Exception as exc:
        print(f"✗ Failed to read CSV: {exc}", file=sys.stderr)
        return 1

    if not records:
        print("No records to submit.")
        return 0

    # Resume: skip records already logged as successfully submitted.
    log_path = DEFAULT_LOG_PATH
    if args.dry_run or not args.resume:
        pending = records
    else:
        done = _load_completed_keys(log_path)
        pending = [r for r in records
                   if f"{r.tower}|{r.date_str}|{r.time_of_day}" not in done]
        skipped = len(records) - len(pending)
        if skipped:
            print(f"Skipping {skipped} record(s) already submitted (per {log_path}).")

    if not pending:
        print("All record(s) were already submitted. Nothing to do.")
        return 0

    print(f"Submitting {len(pending)} record(s) to the form...")
    try:
        results = asyncio.run(
            _submit_csv_records(pending, dry_run=args.dry_run)
        )
    except Exception as exc:
        print(f"✗ Submission failed: {exc}", file=sys.stderr)
        return 1

    succeeded = sum(1 for r in results if r.get("status") == "success"
                    or r.get("status") == "dry-run")
    failed = len(results) - succeeded

    if args.dry_run:
        print(f"✓ {succeeded}/{len(records)} record(s) would be submitted (dry run).")
    elif failed:
        print(f"✗ {succeeded}/{len(records)} record(s) submitted; "
              f"{failed} failed. Re-run to retry the failed rows.")
        return 1
    else:
        print(f"✓ {succeeded}/{len(records)} record(s) submitted.")
        # Write submission log (skip on dry-run; errors go to stderr).
        try:
            from darkwing.csv_io import write_submission_log
            write_submission_log(results, log_path)
        except Exception as exc:
            print(f"⚠ Failed to write submission log: {exc}", file=sys.stderr)
    return 0


async def _submit_csv_records(records, dry_run: bool = False):
    """Low-level submit: delegates to form_submit for Playwright automation."""
    from darkwing.form_submit import submit_csv_records
    return await submit_csv_records(records, dry_run=dry_run)


# ---------------------------------------------------------------------------
# _load_completed_keys
# ---------------------------------------------------------------------------


def _load_completed_keys(log_path: Path) -> set[str]:
    """Return identity keys of records successfully submitted per the log."""
    keys: set[str] = set()
    for entry in _get_submission_log(log_path):
        if entry.get("status") != "success":
            continue
        rec = entry.get("record", {})
        try:
            parsed = ObservationRecord.model_validate(rec)
        except Exception:
            continue  # malformed log line — treat as not-submitted
        keys.add(f"{parsed.tower}|{parsed.date_str}|{parsed.time_of_day}")
    return keys


def _get_submission_log(log_path: Path) -> list[dict]:
    """Read the submission log back into a list of dicts."""
    log_path = Path(log_path)
    if not log_path.exists():
        return []
    records: list[dict] = []
    with log_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(__import__("json").loads(line))
    return records


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="darkwing",
        description="Submit chimney swift observations to a Google Form.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ------------------------------------------------------------------
    # validate subcommand
    # ------------------------------------------------------------------
    p_val = sub.add_parser("validate", help="Validate a CSV without submitting")
    p_val.add_argument("csv_path", help="Path to the observation CSV")
    p_val.set_defaults(func=cmd_validate)

    # ------------------------------------------------------------------
    # submit subcommand
    # ------------------------------------------------------------------
    p_sub = sub.add_parser("submit", help="Submit a CSV to the Google Form")
    p_sub.add_argument("csv_path", help="Path to the observation CSV")
    p_sub.add_argument("--dry-run", action="store_true",
                       help="Print what would be submitted without submitting")
    p_sub.add_argument("--no-resume", dest="resume", action="store_false",
                       help="Submit all rows even if already logged as submitted")
    p_sub.set_defaults(func=cmd_submit, resume=True)

    # ------------------------------------------------------------------
    # detect subcommand (MVP3)
    # ------------------------------------------------------------------
    p_det = sub.add_parser(
        "detect", help="Run detection over footage and emit a review index")
    p_det.add_argument("--date", required=True,
                       help="Observation date in MM/DD/YYYY")
    p_det.add_argument("--tower", type=int, required=True,
                       help="Tower identifier (1-4)")
    p_det.add_argument("--source", default="local",
                       choices=["local", "synthetic"],
                       help="Frame source kind (local mp4 now; camera later)")
    p_det.add_argument("--source-path", default="",
                       help="Path to local mp4 when --source=local")
    p_det.add_argument("--hours", type=int, nargs=2, default=None,
                       metavar=("H1", "H2"),
                       help="Hour range to process, e.g. 6 21 (default all)")
    p_det.add_argument("--out-dir", default="footout",
                       help="Output root for review_index.jsonl")
    # Deprecated / kept for compatibility (absorbed by pipeline core):
    p_det.add_argument("--glare-hours", type=int, nargs=2, default=None,
                       metavar=("G1", "G2"),
                       help=argparse.SUPPRESS)  # no longer used in pipeline core

    p_det.set_defaults(func=cmd_detect)

    args = parser.parse_args(argv)
    cmd = args.func
    if cmd == cmd_detect:
        return asyncio.run(cmd(args))
    return cmd(args)


if __name__ == "__main__":
    sys.exit(main())
