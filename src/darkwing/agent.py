"""Deep VLM agent for DarkWing observations.

Provides an ``ObservationAgent`` class with dependency injection for testability,
async methods for proposal and binary detection, and no import-time side effects.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field
from pydantic_ai import Agent, NativeOutput, ModelRetry
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.providers.ollama import OllamaProvider
from pydantic_ai import messages
from pydantic_ai.messages import UserContent

import logfire
from darkwing.schema import ObservationRecord

# ---------------------------------------------------------------------------
# Trace logging
# ---------------------------------------------------------------------------

_TRACING_ENABLED = (
    os.environ.get("DARKWING_TRACE_AGENT", "").lower() in ("1", "true", "yes")
)
_logger = logging.getLogger(__name__)
if _TRACING_ENABLED:
    if not _logger.handlers:
        _handler = logging.StreamHandler()
        _handler.setFormatter(logging.Formatter("[AGENT] %(message)s"))
        _logger.addHandler(_handler)
        _logger.setLevel(logging.DEBUG)
    _logger.propagate = False


def _trace(msg: str) -> None:
    """Emit a trace message when DARKWING_TRACE_AGENT=1."""
    if _TRACING_ENABLED:
        _logger.debug(msg)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class VLMConfig:
    """Configuration for the VLM provider and thresholds."""

    model_name: str = os.getenv("VLM_MODEL", "qwen3-vl:8b")
    base_url: str = os.getenv("VLM_BASE_URL", "http://localhost:11434/v1")
    api_key: str = os.getenv("VLM_API_KEY", "ollama")
    provider: str = os.getenv("VLM_PROVIDER", "ollama")
    confidence_threshold: float = float(os.getenv("VLM_CONFIDENCE_THRESHOLD", "0.6"))
    demotion_confidence: float = float(os.getenv("VLM_DEMOTION_CONFIDENCE", "0.8"))

    @classmethod
    def from_env(cls) -> "VLMConfig":
        """Create config from current environment variables."""
        return cls(
            model_name=os.getenv("VLM_MODEL", "qwen3-vl:8b"),
            base_url=os.getenv("VLM_BASE_URL", "http://localhost:11434/v1"),
            api_key=os.getenv("VLM_API_KEY", "ollama"),
            provider=os.getenv("VLM_PROVIDER", "ollama"),
            confidence_threshold=float(os.getenv("VLM_CONFIDENCE_THRESHOLD", "0.6")),
            demotion_confidence=float(os.getenv("VLM_DEMOTION_CONFIDENCE", "0.8")),
        )


# ---------------------------------------------------------------------------
# Pydantic models for structured output
# ---------------------------------------------------------------------------


class BirdDetection(BaseModel):
    """Binary bird presence check result."""

    bird_present: bool = Field(
        description="Are one or more Chimney Swifts or other birds visible?"
    )
    confidence: float = Field(ge=0.0, le=1.0, description="Detection confidence 0-1")


# ---------------------------------------------------------------------------
# System prompts
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are an expert ornithologist analyzing Chimney Swift nesting tower footage.
Propose one observation record for the 60-second window shown. Output strict JSON matching the provided schema.
Short-code maps:
nesting_stage: no,bld,egg,nst,fld
bill_use: na,mat,fd,egg,nst,ps,po,oth
flights: in,out,chg,non
awake: y,n,mbe,nap
num_adults 0-10; num_near_nest 0-5 (0=NA). minutes_past_hour in 0,20,40."""

BINARY_SYSTEM_PROMPT = """You are an expert ornithologist reviewing surveillance footage.
Your only task: answer YES or NO — are one or more Chimney Swifts or other birds visible in the observation window?
Answer with exactly one word: YES or NO. Do not include any explanation or reasoning.

Use high confidence when the bird is clearly visible and persistent. Use lower
confidence when the bird is brief, small, or partially obscured. Only answer YES
when you are confident a bird is present. Only answer NO when you are confident
no bird is present."""


# ---------------------------------------------------------------------------
# Main agent class
# ---------------------------------------------------------------------------


class ObservationAgent:
    """VLM agent for Chimney Swift observations.

    Provides two operations:
      - ``detect_bird(frames, context)`` → (bool, confidence): binary presence check
      - ``propose(frames, context)`` → ObservationRecord: full observation proposal

    Configuration is injected via ``VLMConfig`` at construction time.
    pydantic-ai agents are constructed internally unless overridden for testing.
    """

    def __init__(
        self,
        config: Optional[VLMConfig] = None,
        *,
        observation_agent: Optional[Agent[Any, ObservationRecord]] = None,
        binary_agent: Optional[Agent[Any, BirdDetection]] = None,
    ) -> None:
        """Initialize the observation agent."""
        self.config = config or VLMConfig.from_env()

        try:
            logfire.configure()
            logfire.instrument_pydantic_ai()
            logfire.instrument_httpx(capture_all=True)
        except Exception:
            pass

        self._observation_agent = observation_agent or self._build_observation_agent()
        self._binary_agent = binary_agent or self._build_binary_agent()

    # -----------------------------------------------------------------------
    # Internal agent builders
    # -----------------------------------------------------------------------

    def _build_observation_agent(self) -> Agent[Any, ObservationRecord]:
        """Construct the full observation proposal agent."""
        return Agent(
            model=OllamaModel(
                model_name=self.config.model_name,
                provider=OllamaProvider(base_url=self.config.base_url),
            ),
            name="chimney_swift_observation_agent",
            instructions=SYSTEM_PROMPT,
            output_type=NativeOutput(ObservationRecord),
        )

    def _build_binary_agent(self) -> Agent[Any, BirdDetection]:
        """Construct the binary bird presence agent."""
        return Agent(
            model=OllamaModel(
                model_name=self.config.model_name,
                provider=OllamaProvider(base_url=self.config.base_url),
            ),
            name="binary_bird_presence_agent",
            instructions=BINARY_SYSTEM_PROMPT,
            output_type=NativeOutput(BirdDetection),
        )

    # -----------------------------------------------------------------------
    # Output validators
    # -----------------------------------------------------------------------

    def _validate_observation(self, output: ObservationRecord) -> ObservationRecord:
        """Enforce ornithological invariants that the VLM might miss."""
        if output.num_adults > 0 and not output.flights:
            raise ModelRetry(
                "num_adults > 0 but flights list is empty. Add 'in' or 'out' or 'non'."
            )

        if output.nesting_stage in ("egg", "nst", "fld") and output.num_near_nest == 0:
            pass

        return output

    def _validate_bird_detection(self, output: BirdDetection) -> BirdDetection:
        """Sanity-check the binary detection."""
        if output.bird_present and output.confidence < self.config.confidence_threshold:
            raise ModelRetry(
                f"bird_present=True with low confidence ({output.confidence}). "
                f"Either raise confidence or set bird_present=False."
            )
        return output

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    async def detect_bird(
        self, frames: List[bytes], context_metadata: Dict[str, Any]
    ) -> tuple[bool, float]:
        """Binary bird presence check with confidence."""
        try:
            prompt = self._build_prompt(frames, context_metadata, "Binary bird check:")
            result = await self._binary_agent.run(prompt)
            output = result.output
            _trace(
                f"Binary bird check: bird_present={output.bird_present}, "
                f"confidence={output.confidence:.2f}"
            )
            return output.bird_present, output.confidence
        except Exception as exc:
            _trace(f"Binary bird detection failed: {exc}")
            return False, 0.0

    async def propose(
        self, frames: List[bytes], context_metadata: Dict[str, Any]
    ) -> ObservationRecord:
        """Full observation proposal for a REVIEW window."""
        try:
            prompt = self._build_prompt(frames, context_metadata, "Observation proposal:")
            result = await self._observation_agent.run(prompt)
            record = result.output
            _trace(
                f"Proposed observation: tower={record.tower}, adults={record.num_adults}, "
                f"nesting_stage={record.nesting_stage}"
            )
            return record
        except Exception as exc:
            _trace(f"Observation proposal failed: {exc}")
            return self._fallback_observation(context_metadata)

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    def _build_prompt(
        self, frames: List[bytes], context: Dict[str, Any], label: str
    ) -> list:
        """Convert frames + context into a pydantic-ai user prompt."""
        parts: List[UserContent] = [
            messages.TextContent(content=f"{label} Window context: {json.dumps(context)}")
        ]
        for frame in frames:
            parts.append(messages.BinaryImage(data=frame, media_type="image/jpeg"))
        return parts

    def _fallback_observation(self, context: Dict[str, Any]) -> ObservationRecord:
        """Construct a minimal valid record when VLM fails."""
        ctx = self._validate_context(context)

        date = ctx["date"] or datetime.now().strftime("%m/%d/%Y")
        hour = ctx["hour"]
        minute = ctx["minute"]
        snapped = min([0, 20, 40], key=lambda m: abs(m - minute))
        return ObservationRecord(
            tower=ctx["tower"],
            date_str=date,
            hour=hour,
            minutes_past_hour=snapped,
            num_adults=0,
            num_adults_other=None,
            nesting_stage="no",
            bill_use=["na"],
            flights=["non"],
            num_near_nest=0,
            num_near_nest_other=None,
            awake="nap",
            notes="VLM failed; auto-generated fallback",
        )

    def _validate_context(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and normalize context fields for fallback."""
        tower = context.get("tower", 1)
        try:
            tower = int(tower)
        except (ValueError, TypeError):
            tower = 1
        tower = max(1, min(4, tower))

        date = context.get("date", datetime.now().strftime("%m/%d/%Y"))
        if not isinstance(date, str):
            date = datetime.now().strftime("%m/%d/%Y")

        hour = context.get("hour", 12)
        try:
            hour = int(hour)
        except (ValueError, TypeError):
            hour = 12
        hour = max(6, min(21, hour))

        minute = context.get("minute", 0)
        try:
            minute = int(minute)
        except (ValueError, TypeError):
            minute = 0

        return {"tower": tower, "date": date, "hour": hour, "minute": minute}


# ---------------------------------------------------------------------------
# Convenience factory
# ---------------------------------------------------------------------------


def create_agent(config: Optional[VLMConfig] = None) -> ObservationAgent:
    """Factory: create an ``ObservationAgent`` with default or provided config."""
    return ObservationAgent(config=config)


# ---------------------------------------------------------------------------
# Trace logging helper
# ---------------------------------------------------------------------------


def _trace(msg: str) -> None:
    """Emit a trace message when DARKWING_TRACE_AGENT=1."""
    if os.environ.get("DARKWING_TRACE_AGENT", "").lower() in ("1", "true", "yes"):
        import logging

        _logger = logging.getLogger(__name__)
        if not _logger.handlers:
            _handler = logging.StreamHandler()
            _handler.setFormatter(logging.Formatter("[AGENT] %(message)s"))
            _logger.addHandler(_handler)
            _logger.setLevel(logging.DEBUG)
        _logger.propagate = False
        _logger.debug(msg)
