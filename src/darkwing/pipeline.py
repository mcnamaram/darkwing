"""Flexible DetectionPipeline for DarkWing.

Extracts the detection pipeline from ``cli.py:cmd_detect`` into a swappable,
extensible interface with pluggable phases.  Each phase is a strategy
(callable or object conforming to a ``Protocol``) that can be replaced
without touching the core loop.

Design goals (from the architecture review):

* **Depth behind a small seam** — ``run(date, tower, source_path)`` is the
  single entry point; all 9 phases (window enum, MOG2 prime, frame loop,
  classification, VLM promote/demote, backfill, AI proposal, JSONL append)
  are hidden inside.
* **Open/closed** — add a 4th VLM phase, swap the CV detector, or switch to
  a camera frame source by implementing one Protocol; the core loop never
  changes.
* **Two adapters = a real seam** — every phase has a production default
  (wrapping the existing ``darkwing.*`` modules) and a test stand-in, so
  the seam is real, not hypothetical.
* **Interception points** — ``on_*`` hooks between phases for logging,
  metrics, or external ledger sync without modifying core logic.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
)

from darkwing.agent import ObservationAgent
from darkwing.agent_payload import extract_motion_frames
from darkwing.detector import (
    DEFAULT_GLARE_MAX_AREA,
    DEFAULT_MIN_AREA,
    Detector,
    FrameResult,
    Verdict,
    classify_window,
    iter_frames,
)
from darkwing.schema import ObservationRecord
from darkwing.timestamp import compute_time_offset, extract_video_start_time
from darkwing.windows import (
    OBSERVATION_HOURS,
    WINDOW_CUTOFF_SEC,
    WindowId,
    append_result,
    iter_windows,
    pending_windows,
    resume_keys,
)

# Trace logging
_TRACING_ENABLED = (
    os.environ.get("DARKWING_TRACE_PIPELINE", "").lower() in ("1", "true", "yes")
) if (os := __import__("os")) else False
_logger = logging.getLogger(__name__)
if _TRACING_ENABLED:
    if not _logger.handlers:
        _handler = logging.StreamHandler()
        _handler.setFormatter(logging.Formatter("[PIPELINE] %(message)s"))
        _logger.addHandler(_handler)
        _logger.setLevel(logging.DEBUG)
    _logger.propagate = False


def _trace(msg: str) -> None:
    """Emit a trace message when DARKWING_TRACE_PIPELINE=1."""
    if _TRACING_ENABLED:
        _logger.debug(msg)


# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------

PhaseContext = Dict[str, Any]  # carries tower/date/results between phases


# ---------------------------------------------------------------------------
# Protocol / strategy interfaces for each pipeline phase
# ---------------------------------------------------------------------------


class WindowEnumerator(Protocol):
    """Phase 1: produce / filter observation windows (resume-aware)."""

    def __call__(
        self,
        tower: int,
        date: str,
        hours: Optional[Sequence[int]] = None,
        done: Optional[Set[str]] = None,
    ) -> List[WindowId]: ...


class FrameProvider(Protocol):
    """Phase 2: yield (sample_index, ts_sec, frame) tuples from a video source.

    The default wraps ``darkwing.frames.LocalVideoSource`` and subtracts the
    OCR-derived offset so callers get clip-relative timestamps aligned with
    the window start hour.  A streaming/camera provider can replace this
    entirely without touching the rest of the pipeline.
    """

    def __call__(
        self,
        sample_every: int,
        fps: float,
        offset_seconds: int,
    ):  # Iterator[Tuple[int, float, np.ndarray]]
        ...


class FrameClassifier(Protocol):
    """Phase 3: classify a window's collected frames into a Verdict."""

    def __call__(
        self,
        frames: Sequence[FrameResult],
        window: WindowId,
        *,
        detector_version: str,
        min_bird_frames: int,
        min_persist_frac: float,
        glare_persist_frac: float,
    ) -> Verdict: ...


class VLMBinaryChecker(Protocol):
    """Phase 4: binary VLM check (SKIP → REVIEW promotion)."""

    async def __call__(
        self,
        frames: List[bytes],
        context: PhaseContext,
    ) -> Tuple[Optional[bool], float]:  # (bird_present, confidence)
        ...


class VLLDemotionChecker(Protocol):
    """Phase 5: VLM demotion check (REVIEW/MANUAL → SKIP cleanup)."""

    async def __call__(
        self,
        frames: List[bytes],
        context: PhaseContext,
    ) -> Tuple[Optional[bool], float]:  # (bird_present_confirmed, confidence)
        ...


class VLLObserver(Protocol):
    """Phase 6: VLM observation proposal (REVIEW → ObservationRecord)."""

    async def __call__(
        self,
        frames: List[bytes],
        context: PhaseContext,
    ) -> ObservationRecord: ...


class ManifestWriter(Protocol):
    """Phase 7: append a window result to the review index JSONL manifest."""

    def __call__(
        self,
        manifest_path: Path,
        record: Dict[str, Any],
    ) -> None: ...


# ---------------------------------------------------------------------------
# Configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass
class DetectionConfig:
    """Tunable knobs for detection behaviour.

    Mirrors the environment-driven defaults from ``cli.py`` so behaviour is
    consistent between the CLI and the pipeline API.
    """

    min_bird_frames: int = 2
    min_persist_frac: float = 0.40
    glare_persist_frac: float = 0.30
    persistence_min_samples: int = 100
    min_area: int = DEFAULT_MIN_AREA
    glare_max_area: int = DEFAULT_GLARE_MAX_AREA
    vlm_confidence_threshold: float = 0.6
    vlm_demotion_confidence: float = 0.8
    observation_span_sec: float = 60.0
    backfill_max_search_sec: float = 60.0
    roi: Tuple[float, float, float, float] = (0.15, 0.40, 0.05, 0.92)
    sample_every: Optional[int] = None


@dataclass
class PipelineConfig:
    """High-level switches — which phases to enable."""

    enable_binary_check: bool = True
    enable_demotion_check: bool = True
    enable_backfill: bool = True
    enable_ai_observer: bool = True
    max_ai_retries: int = 2


# ---------------------------------------------------------------------------
# Concrete default strategies (wrap the existing module functions)
# ---------------------------------------------------------------------------


class DefaultWindowEnumerator:
    """Default window enumerator using ``darkwing.windows``."""

    def __call__(
        self,
        tower: int,
        date: str,
        hours: Optional[Sequence[int]] = None,
        done: Optional[Set[str]] = None,
    ) -> List[WindowId]:
        all_w = iter_windows(tower, date, hours or list(OBSERVATION_HOURS))
        done_set = done or set()
        return pending_windows(all_w, done_set)


class DefaultFrameProvider:
    """Default frame provider wrapping ``darkwing.frames.open_source``.

    Lazily opens the source on first iteration so the constructor can be
    called before the video path is known.
    """

    def __init__(self, kind: str = "local", source_path: Optional[Path] = None) -> None:
        self.kind = kind
        self.source_path = source_path
        self._src: Optional[Any] = None
        self._fps: Optional[float] = None

    def __call__(
        self,
        sample_every: int,
        fps: float,
        offset_seconds: int,
    ):
        from darkwing.frames import open_source

        if self._src is None:
            self._src = open_source(self.kind, path=self.source_path)  # type: ignore[arg-type]
            self._fps = self._src.fps

        src = self._src
        fps_val = fps or self._fps or 30.0

        idx = 0
        for i, frame in enumerate(src.frames()):
            if i % sample_every != 0:
                continue
            raw_ts = i / fps_val
            real_ts = raw_ts - offset_seconds
            if real_ts < 0:
                continue
            yield (i, real_ts, frame)


class DefaultFrameClassifier:
    """Default window classifier using ``darkwing.detector.classify_window``."""

    def __call__(
        self,
        frames: Sequence[FrameResult],
        window: WindowId,
        *,
        detector_version: str,
        min_bird_frames: int,
        min_persist_frac: float,
        glare_persist_frac: float,
    ) -> Verdict:
        return classify_window(
            frames,
            window,
            version=detector_version,
            min_bird_frames=min_bird_frames,
            min_persist_frac=min_persist_frac,
            glare_persist_frac=glare_persist_frac,
        )


class DefaultVLMBinaryChecker:
    """Default binary VLM checker using ``darkwing.agent.ObservationAgent``."""

    def __init__(self, vlm_adapter: ObservationAgent) -> None:
        self._adapter = vlm_adapter

    async def __call__(
        self,
        frames: List[bytes],
        context: PhaseContext,
    ) -> Tuple[Optional[bool], float]:
        try:
            ctx = {
                "tower": context.get("tower", 1),
                "date": context.get("date", datetime.now().strftime("%m/%d/%Y")),
                "hour": context.get("hour", 12),
                "minute": context.get("minute", 0),
                "detector_version": context.get("detector_version", ""),
                "max_blob_area": context.get("max_blob_area", 0),
            }
            result = await self._adapter.detect_bird(frames, ctx)
            return result  # (bird_present, confidence)
        except Exception:
            # Fail-safe: uncertain → no promotion
            return None, 0.0


class DefaultVLLDemotionChecker:
    """Default VLM demotion checker using ``darkwing.agent.ObservationAgent``.

    Requires higher confidence than promotion (fail-closed by design).
    """

    def __init__(self, vlm_adapter: ObservationAgent) -> None:
        self._adapter = vlm_adapter

    async def __call__(
        self,
        frames: List[bytes],
        context: PhaseContext,
    ) -> Tuple[Optional[bool], float]:
        try:
            ctx = {
                "tower": context.get("tower", 1),
                "date": context.get("date", datetime.now().strftime("%m/%d/%Y")),
                "hour": context.get("hour", 12),
                "minute": context.get("minute", 0),
                "detector_version": context.get("detector_version", ""),
                "max_blob_area": context.get("max_blob_area", 0),
            }
            result = await self._adapter.detect_bird(frames, ctx)
            return result  # (bird_present, confidence)
        except Exception:
            # Fail-closed: keep REVIEW/MANUAL
            return None, 0.0


class DefaultVLLObserver:
    """Default VLM observation proposer using ``darkwing.agent.ObservationAgent``."""

    def __init__(self, vlm_adapter: ObservationAgent) -> None:
        self._adapter = vlm_adapter

    async def __call__(
        self,
        frames: List[bytes],
        context: PhaseContext,
    ) -> ObservationRecord:
        ctx = {
            "tower": context.get("tower", 1),
            "date": context.get("date", datetime.now().strftime("%m/%d/%Y")),
            "hour": context.get("hour", 12),
            "minute": context.get("minute", 0),
            "detector_version": context.get("detector_version", ""),
        }
        result = await self._adapter.propose_observation(frames, ctx)
        return result


class DefaultManifestWriter:
    """Default manifest writer using ``darkwing.windows.append_result``."""

    def __call__(self, manifest_path: Path, record: Dict[str, Any]) -> None:
        append_result(manifest_path, record)


# ---------------------------------------------------------------------------
# The main DetectionPipeline class
# ---------------------------------------------------------------------------


class DetectionPipeline:
    """Flexible detection pipeline for DarkWing.

    The pipeline is a sequence of pluggable phases.  Each phase is a strategy
    callable injected via the constructor; the core ``run()`` loop never
    changes when a phase is swapped.

    Phase order (all overridable):

        1. Window enumeration + resume  (WindowEnumerator)
        2. Frame provision + sampling   (FrameProvider)
        3. Classical CV detection       (FrameClassifier + Detector)
        4. VLM promotion check          (VLMBinaryChecker, SKIP → REVIEW)
        5. VLM demotion check           (VLLDemotionChecker, REVIEW → SKIP)
        6. Timestamp backfill           (Detector.backfill_first_detection)
        7. AI observation proposal      (VLLObserver, REVIEW → record)
        8. Manifest write               (ManifestWriter)

    Interception hooks (``on_*``) are invoked between phases for logging,
    metrics, or external ledger sync.

    Example: classical CV only, no VLM::

        from darkwing.pipeline import DetectionPipeline

        pipeline = DetectionPipeline(
            vlm_binary_checker=None,
            vlm_demotion_checker=None,
            vlm_observer=None,
        )
        await pipeline.run(
            date="06/15/2026", tower=3,
            out_dir=Path("footage"), source_path=Path("footage/video.mp4"),
        )

    Example: replace the detector with a YOLO-based classifier::

        pipeline = DetectionPipeline(
            frame_classifier=MyYOLOClassifier(),
            vlm_binary_checker=None,
            vlm_demotion_checker=None,
            vlm_observer=None,
        )
    """

    def __init__(
        self,
        *,
        # --- Configuration ---
        config: DetectionConfig = DetectionConfig(),
        pipeline_config: PipelineConfig = PipelineConfig(),
        # --- Pluggable phase strategies (None → default wrapping darkwing modules) ---
        window_enumerator: Optional[WindowEnumerator] = None,
        frame_provider: Optional[FrameProvider] = None,
        frame_classifier: Optional[FrameClassifier] = None,
        vlm_binary_checker: Optional[VLMBinaryChecker] = None,
        vlm_demotion_checker: Optional[VLLDemotionChecker] = None,
        vlm_observer: Optional[VLLObserver] = None,
        manifest_writer: Optional[ManifestWriter] = None,
        # --- Resume / ledger ---
        manifest_path: Optional[Path] = None,
        # --- VLM adapter (shared across VLM phases) ---
        vlm_adapter: Optional[ObservationAgent] = None,
    ) -> None:
        self.config = config
        self.pipeline_config = pipeline_config

        self._window_enumerator = window_enumerator or DefaultWindowEnumerator()
        self._frame_provider = frame_provider
        self._frame_classifier = frame_classifier or DefaultFrameClassifier()

        self._vlm_adapter = vlm_adapter or self._make_default_vlm_adapter()
        self._vlm_binary_checker = (
            vlm_binary_checker or DefaultVLMBinaryChecker(self._vlm_adapter)
        )
        self._vlm_demotion_checker = (
            vlm_demotion_checker or DefaultVLLDemotionChecker(self._vlm_adapter)
        )
        self._vlm_observer = vlm_observer or DefaultVLLObserver(self._vlm_adapter)
        self._manifest_writer = manifest_writer or DefaultManifestWriter()
        self._manifest_path = manifest_path

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_default_vlm_adapter(self) -> ObservationAgent:
        """Create the default VLM client adapter."""
        return ObservationAgent()

    def _manifest_for(self, out_dir: Path, date: str, tower: int) -> Path:
        """Build the manifest path: {out_dir}/{date}/tower{tower}/review_index.jsonl."""
        return out_dir / date / f"tower{tower}" / "review_index.jsonl"

    def _sample_every_from_fps(self, fps: Optional[float]) -> int:
        """Derive sample_every from actual video FPS (2fps fast, 1fps slow)."""
        if self.config.sample_every is not None:
            return self.config.sample_every
        if fps and fps >= 10:
            return max(1, int(round(fps / 2)))
        if fps:
            return max(1, int(round(fps)))
        return 10

    # ------------------------------------------------------------------
    # Public API — the main entry point
    # ------------------------------------------------------------------

    async def run(
        self,
        *,
        date: str,
        tower: int,
        out_dir: Path,
        hours: Optional[Sequence[int]] = None,
        source: str = "local",
        source_path: Optional[Path] = None,
        dry_run: bool = False,
    ) -> Path:
        """Run the full detection pipeline.

        Args:
            date: Observation date in MM/DD/YYYY format.
            tower: Tower identifier (1-4).
            out_dir: Output root directory for review_index.jsonl.
            hours: Hour range to process (default: all protocol hours 6-21).
            source: Frame source kind ("local" or "synthetic").
            source_path: Path to video file when source="local".
            dry_run: If True, skip writing to the manifest.

        Returns:
            The Path to the generated review_index.jsonl manifest.
        """
        manifest = self._manifest_path or self._manifest_for(out_dir, date, tower)

        # --- Phase 1: Window enumeration + resume ---
        done = resume_keys(manifest)
        all_windows = self._window_enumerator(
            tower=tower,
            date=date,
            hours=hours,
            done=done,
        )
        pending = pending_windows(all_windows, done)

        if not pending:
            _trace("Nothing to do — all windows already processed.")
            print("Nothing to do — all windows already processed.")
            return manifest

        print(f"Windows: {len(all_windows)} total, {len(pending)} pending (done={len(done)}).")
        self.on_window_enumerated(tower, date, all_windows, pending, done)

        # --- Phase 2: Frame provider setup & video start time ---
        fps_src: Optional[float] = None
        if source_path and Path(source_path).exists():
            from darkwing.frames import open_source

            src_tmp = open_source(source, path=Path(source_path))
            fps_src = src_tmp.fps
            src_tmp.close()

        if fps_src is None:
            fps_src = 30.0  # fallback

        sample_every = self._sample_every_from_fps(fps_src)

        # Extract video start time via OCR
        video_start: Optional[datetime] = None
        offset_seconds = 0
        if source_path and Path(source_path).exists():
            video_start = extract_video_start_time(Path(source_path))
            source_label = "automatically (OCR)" if video_start else None
        else:
            source_label = None

        clip_start_hour = hours[0] if hours else 6

        if video_start:
            offset_seconds = compute_time_offset(video_start, clip_start_hour)
            print(
                f"Video start time extracted: {video_start.strftime('%H:%M:%S')} "
                f"(via {source_label}); clip_start_hour={clip_start_hour}; "
                f"offset_seconds={offset_seconds:+.1f} (subtracted)"
            )

        # Lazily construct the default frame provider with run-time source info.
        if self._frame_provider is None:
            self._frame_provider = DefaultFrameProvider(
                kind=source, source_path=Path(source_path) if source_path else None
            )

        frame_iter = self._frame_provider(
            sample_every=sample_every,
            fps=fps_src,
            offset_seconds=offset_seconds,
        )

        # --- Phase 3: Frame loop with classical CV detection ---
        frame_window_map: Dict[str, WindowId] = {w.window_id: w for w in pending}
        collected: Dict[str, List[FrameResult]] = {wid: [] for wid in frame_window_map}
        bird_first_seen: Dict[str, float] = {}
        span_end_ts: Dict[str, float] = {}
        windows_reached: set = set()
        _window_reached_logged: set = set()

        detector = Detector(
            roi=self.config.roi,
            min_area=self.config.min_area,
            glare_max_area=self.config.glare_max_area,
        )

        for sample_idx, real_ts, frame in frame_iter:
            self.on_frame_sampled(sample_idx, real_ts, frame, None)

            sec = int(real_ts)
            wh = sec // 3600 + clip_start_hour
            minute = (sec % 3600) // 60
            minute = (minute // 20) * 20  # align to 0/20/40 window minutes
            wid_key = f"T{tower}_{date.replace('/', '')}_{wh:02d}{minute:02d}"

            w = frame_window_map.get(wid_key)
            if w is None:
                continue  # frame outside pending windows' range

            windows_reached.add(w.window_id)

            # Seconds into the current 20-minute window.
            seconds_into_window = real_ts - (
                (w.hour - clip_start_hour) * 3600 + w.minute * 60
            )

            if w.window_id not in bird_first_seen:
                # Past the cutoff and still no bird → skip this window.
                if seconds_into_window > WINDOW_CUTOFF_SEC:
                    continue

                if w.window_id not in _window_reached_logged:
                    _window_reached_logged.add(w.window_id)
                    _trace(
                        f"[WINDOW REACHED] {w.window_id} "
                        f"sample={sample_idx} real_ts={real_ts:.1f}s "
                        f"seconds_into_window={seconds_into_window:.1f}s"
                    )

                fr = detector.process_frame(frame, sample_idx, real_ts)

                # Only start the observation span on a bird-sized blob.
                if fr.blobs and fr.max_blob_area >= 400:
                    bird_first_seen[w.window_id] = real_ts
                    span_end_ts[w.window_id] = (
                        real_ts + self.config.observation_span_sec
                    )
                    collected[w.window_id].append(fr)
            else:
                # Already detected a bird — collect within the 60s span.
                if real_ts < span_end_ts[w.window_id]:
                    fr = detector.process_frame(frame, sample_idx, real_ts)
                    collected[w.window_id].append(fr)

        # --- Phase 3 continued: Classify + VLM checks per window ---
        n_skip = n_review = n_manual = 0

        for w in pending:
            first_det = bird_first_seen.get(w.window_id)
            frs = collected.get(w.window_id, [])

            if first_det is None:
                if w.window_id not in windows_reached:
                    print(
                        f"⚠️  No frames collected for window {w.window_id} "
                        f"({w.hour:02d}:{w.minute:02d}) — video may not cover this window"
                    )
                    continue
                frs = []  # window exists, no bird → SKIP

            # Classify
            res = self._frame_classifier(
                frames=frs,
                window=w,
                detector_version="detector-v1",
                min_bird_frames=self.config.min_bird_frames,
                min_persist_frac=self.config.min_persist_frac,
                glare_persist_frac=self.config.glare_persist_frac,
            )
            self.on_window_classified(w, res, res)

            # --- Phase 4: Binary VLM check (SKIP → REVIEW promotion) ---
            if (
                self.pipeline_config.enable_binary_check
                and res.verdict is Verdict.SKIP
                and frs
                and self._vlm_binary_checker is not None
            ):
                first_blob_ts = min(
                    (fr.ts_sec for fr in frs if fr.blobs), default=None
                )
                if first_blob_ts is not None and source_path:
                    frames_to_send = extract_motion_frames(
                        Path(source_path),
                        frs,
                        fps=float(fps_src) if fps_src is not None else 30.0,
                        first_detection_ts=first_blob_ts,
                        span_sec=60.0,
                        max_frames=3,
                    )
                    if frames_to_send:
                        ctx = {
                            "tower": w.tower,
                            "date": w.date,
                            "hour": w.hour,
                            "minute": w.minute,
                            "detector_version": res.detector_version,
                            "max_blob_area": max(fr.max_blob_area for fr in frs),
                        }
                        bird_present, confidence = await self._vlm_binary_checker(
                            frames_to_send, ctx
                        )
                        self.on_vlm_binary_check(
                            w.window_id, bird_present, confidence
                        )

                        if (
                            bird_present is True
                            and confidence >= self.config.vlm_confidence_threshold
                        ):
                            res.verdict = Verdict.REVIEW
                            earliest_ts = min(
                                (fr.ts_sec for fr in frs if fr.blobs), default=None
                            )
                            if earliest_ts is not None:
                                res.first_detection_ts = earliest_ts
                            res.max_blob_area = max(
                                fr.max_blob_area for fr in frs
                            )
                            res.sample_count = len(frs)

            # --- Phase 5: VLM demotion check (REVIEW/MANUAL → SKIP) ---
            if (
                self.pipeline_config.enable_demotion_check
                and res.verdict in (Verdict.REVIEW, Verdict.MANUAL)
                and frs
                and self._vlm_demotion_checker is not None
            ):
                first_blob_ts = min(
                    (fr.ts_sec for fr in frs if fr.blobs), default=None
                )
                if first_blob_ts is not None and source_path:
                    frames_to_send = extract_motion_frames(
                        Path(source_path),
                        frs,
                        fps=float(fps_src) if fps_src is not None else 30.0,
                        first_detection_ts=first_blob_ts,
                        span_sec=60.0,
                        max_frames=3,
                    )
                    if frames_to_send:
                        ctx = {
                            "tower": w.tower,
                            "date": w.date,
                            "hour": w.hour,
                            "minute": w.minute,
                            "detector_version": res.detector_version,
                            "max_blob_area": max(fr.max_blob_area for fr in frs),
                        }
                        bird_present, confidence = await self._vlm_demotion_checker(
                            frames_to_send, ctx
                        )
                        self.on_vlm_demotion_check(
                            w.window_id, res.verdict, bird_present, confidence
                        )

                        if (
                            bird_present is False
                            and confidence >= self.config.vlm_demotion_confidence
                        ):
                            prior = res.verdict.value
                            res.verdict = Verdict.SKIP
                            res.first_detection_ts = None
                            res.max_blob_area = 0
                            res.sample_count = len(frs)
                            res.spot_check_due = False
                            res.glare_reason = (
                                f"VLM demoted {prior}→skip "
                                f"(no bird, conf={confidence:.2f})"
                            )

            # --- Phase 5 continued: VLM backfill (timestamp refinement) ---
            first_wallclock: Optional[str] = None
            if (
                self.pipeline_config.enable_backfill
                and res.verdict is Verdict.REVIEW
                and res.first_detection_ts is not None
                and source == "local"
                and source_path
                and Path(source_path).exists()
            ):
                video_elapsed_ts = res.first_detection_ts + offset_seconds
                refined_video_ts = detector.backfill_first_detection(
                    Path(source_path),
                    video_elapsed_ts,
                    clip_start_hour=clip_start_hour,
                    fps=fps_src or 30.0,
                    max_search_sec=self.config.backfill_max_search_sec,
                )
                refined_ts = (
                    refined_video_ts - offset_seconds
                    if refined_video_ts is not None
                    else None
                )
                if refined_ts is not None and refined_ts < res.first_detection_ts:
                    res.first_detection_ts = refined_ts
                    total_sec = int(refined_ts)
                    wh = (total_sec // 3600) + clip_start_hour
                    mm = (total_sec % 3600) // 60
                    ss = total_sec % 60
                    first_wallclock = f"{wh:02d}:{mm:02d}:{ss:02d}"
                    _trace(
                        f"[BACKFILL] Window {w.window_id}: refined first detection "
                        f"{total_sec // 3600:02d}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d}"
                    )
                else:
                    total_sec = int(res.first_detection_ts)
                    wh = (total_sec // 3600) + clip_start_hour
                    mm = (total_sec % 3600) // 60
                    ss = total_sec % 60
                    first_wallclock = f"{wh:02d}:{mm:02d}:{ss:02d}"
            else:
                if res.first_detection_ts is not None:
                    total_sec = int(res.first_detection_ts)
                    wh = (total_sec // 3600) + clip_start_hour
                    mm = (total_sec % 3600) // 60
                    ss = total_sec % 60
                    first_wallclock = f"{wh:02d}:{mm:02d}:{ss:02d}"

            # --- Phase 6: AI observation proposal (REVIEW → record) ---
            if (
                self.pipeline_config.enable_ai_observer
                and res.verdict is Verdict.REVIEW
                and self._vlm_observer is not None
                and source_path
                and Path(source_path).exists()
            ):
                fps_value = float(fps_src) if fps_src is not None else 30.0
                frames_to_send = extract_motion_frames(
                    Path(source_path),
                    frs,
                    fps=fps_value,
                    first_detection_ts=res.first_detection_ts,
                    span_sec=120.0,  # 2 minutes around the detection
                )
                if frames_to_send:
                    ctx = {
                        "tower": res.tower,
                        "date": res.date,
                        "hour": res.hour,
                        "minute": res.minute,
                        "detector_version": res.detector_version,
                    }
                    try:
                        proposal = await self._vlm_observer(frames_to_send, ctx)
                        self.on_ai_proposal(w.window_id, proposal)
                        rec = {
                            "window_id": res.window_id,
                            "tower": res.tower,
                            "date": res.date,
                            "hour": res.hour,
                            "minute": res.minute,
                            "verdict": res.verdict.value,
                            "first_detection_ts": res.first_detection_ts,
                            "first_detection_wallclock": first_wallclock,
                            "max_blob_area": res.max_blob_area,
                            "sample_count": res.sample_count,
                            "spot_check_due": res.spot_check_due,
                            "detector_version": res.detector_version,
                            "glare_reason": res.glare_reason,
                            "ai_observation": proposal.model_dump(),
                        }
                        print(f"[AI PROPOSAL] Window {w.window_id}: AI observation generated")
                    except Exception as exc:
                        print(f"⚠️  VLM analysis failed for window {w.window_id}: {exc}")
                        rec = {
                            "window_id": res.window_id,
                            "tower": res.tower,
                            "date": res.date,
                            "hour": res.hour,
                            "minute": res.minute,
                            "verdict": res.verdict.value,
                            "first_detection_ts": res.first_detection_ts,
                            "first_detection_wallclock": first_wallclock,
                            "max_blob_area": res.max_blob_area,
                            "sample_count": res.sample_count,
                            "spot_check_due": res.spot_check_due,
                            "detector_version": res.detector_version,
                            "glare_reason": res.glare_reason,
                        }
                else:
                    rec = {
                        "window_id": res.window_id,
                        "tower": res.tower,
                        "date": res.date,
                        "hour": res.hour,
                        "minute": res.minute,
                        "verdict": res.verdict.value,
                        "first_detection_ts": res.first_detection_ts,
                        "first_detection_wallclock": first_wallclock,
                        "max_blob_area": res.max_blob_area,
                        "sample_count": res.sample_count,
                        "spot_check_due": res.spot_check_due,
                        "detector_version": res.detector_version,
                        "glare_reason": res.glare_reason,
                    }
            else:
                rec = {
                    "window_id": res.window_id,
                    "tower": res.tower,
                    "date": res.date,
                    "hour": res.hour,
                    "minute": res.minute,
                    "verdict": res.verdict.value,
                    "first_detection_ts": res.first_detection_ts,
                    "first_detection_wallclock": first_wallclock,
                    "max_blob_area": res.max_blob_area,
                    "sample_count": res.sample_count,
                    "spot_check_due": res.spot_check_due,
                    "detector_version": res.detector_version,
                    "glare_reason": res.glare_reason,
                }

            # --- Phase 7: Manifest write ---
            if not dry_run:
                self._manifest_writer(manifest, rec)
            else:
                print(f"[DRY RUN] Would write result for window {w.window_id}")

            self.on_result_written(w.window_id, rec)

            if res.verdict is Verdict.SKIP:
                n_skip += 1
            elif res.verdict is Verdict.REVIEW:
                n_review += 1
            else:
                n_manual += 1

        print(f"Review index -> {manifest}")
        print(f"  SKIP={n_skip}  REVIEW={n_review}  MANUAL={n_manual}")
        return manifest

    # ------------------------------------------------------------------
    # Interception hooks — called between phases
    # ------------------------------------------------------------------

    def on_window_enumerated(
        self,
        tower: int,
        date: str,
        all_windows: List[WindowId],
        pending: List[WindowId],
        done: Set[str],
    ) -> None:
        """Called after window enumeration (Phase 1)."""
        pass

    def on_frame_sampled(
        self,
        sample_idx: int,
        real_ts: float,
        frame: Any,
        w: Optional[WindowId],
    ) -> None:
        """Called per sampled frame (Phases 2/3)."""
        pass

    def on_window_classified(
        self,
        window: WindowId,
        verdict: Verdict,
        classification_result: Any,
    ) -> None:
        """Called after window classification (Phase 3)."""
        pass

    def on_vlm_binary_check(
        self,
        window_id: str,
        bird_present: Optional[bool],
        confidence: float,
    ) -> None:
        """Called after binary VLM check (Phase 4)."""
        pass

    def on_vlm_demotion_check(
        self,
        window_id: str,
        prior_verdict: Verdict,
        bird_present: Optional[bool],
        confidence: float,
    ) -> None:
        """Called after VLM demotion check (Phase 5)."""
        pass

    def on_ai_proposal(
        self,
        window_id: str,
        proposal: Optional[ObservationRecord],
    ) -> None:
        """Called after AI observation proposal (Phase 6)."""
        pass

    def on_result_written(
        self,
        window_id: str,
        record: Dict[str, Any],
    ) -> None:
        """Called after manifest write (Phase 7)."""
        pass


# ---------------------------------------------------------------------------
# Convenience runners
# ---------------------------------------------------------------------------


async def detect(
    source_path: str | Path,
    *,
    date: str,
    tower: int,
    hours: Optional[tuple[int, int]] = None,
    out_dir: str = "footage",
    enable_vlm: bool = False,
    vlm_agent: Optional[ObservationAgent] = None,
) -> Path:
    """One-line detection runner using default pipeline configuration.

    Equivalent to building a ``DetectionPipeline`` and calling ``run()``.

    Parameters match the CLI ``detect`` command: date and tower are required;
    VLM is opt-in via ``enable_vlm``.
    """
    pipeline_config = PipelineConfig(
        enable_binary_check=enable_vlm,
        enable_demotion_check=enable_vlm,
        enable_backfill=enable_vlm,
        enable_ai_observer=enable_vlm,
    )
    pipeline = DetectionPipeline(
        config=DetectionConfig(),
        pipeline_config=pipeline_config,
        vlm_adapter=vlm_agent,
    )
    return await pipeline.run(
        date=date,
        tower=tower,
        out_dir=Path(out_dir),
        source="local",
        source_path=Path(source_path),
        hours=hours,
    )
