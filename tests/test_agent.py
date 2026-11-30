"""Tests for the deep ObservationAgent (Pydantic AI VLM client)."""
from __future__ import annotations

from unittest import mock

import pytest

from darkwing.agent import (
    BirdDetection,
    ObservationAgent,
    VLMConfig,
    create_agent,
)
from darkwing.schema import ObservationRecord


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _record() -> ObservationRecord:
    return ObservationRecord(
        tower=3,
        date_str="09/23/2026",
        hour=14,
        minutes_past_hour=20,
        num_adults=5,
        num_adults_other="0",
        nesting_stage="nst",
        bill_use=["fd"],
        flights=["in"],
        num_near_nest=2,
        num_near_nest_other="0",
        awake="y",
        notes="Test observation",
    )


def _mock_observation_agent(output: ObservationRecord):
    """Build a mock pydantic-ai agent whose async run() returns ``output``."""
    agent = mock.AsyncMock()
    result = mock.Mock()
    result.output = output
    agent.run.return_value = result
    return agent


def _mock_binary_agent(bird_present: bool, confidence: float):
    """Build a mock pydantic-ai agent returning a BirdDetection."""
    agent = mock.AsyncMock()
    result = mock.Mock()
    result.output = BirdDetection(bird_present=bird_present, confidence=confidence)
    agent.run.return_value = result
    return agent


# ---------------------------------------------------------------------------
# Construction / config
# ---------------------------------------------------------------------------


def test_create_agent_returns_observation_agent():
    """create_agent returns an ObservationAgent instance."""
    agent = create_agent()
    assert isinstance(agent, ObservationAgent)


def test_agent_has_required_methods():
    """ObservationAgent exposes detect_bird and propose."""
    agent = create_agent()
    assert hasattr(agent, "detect_bird")
    assert hasattr(agent, "propose")


def test_vlm_config_from_env(monkeypatch):
    """VLMConfig.from_env reads provider settings from the environment."""
    monkeypatch.setenv("VLM_MODEL", "test-model")
    monkeypatch.setenv("VLM_BASE_URL", "http://test.example.com/v1")
    monkeypatch.setenv("VLM_CONFIDENCE_THRESHOLD", "0.7")
    cfg = VLMConfig.from_env()
    assert cfg.model_name == "test-model"
    assert cfg.base_url == "http://test.example.com/v1"
    assert cfg.confidence_threshold == 0.7


def test_agent_accepts_injected_agents():
    """Constructor injection: pre-built pydantic-ai agents are used directly."""
    injected = _mock_observation_agent(_record())
    agent = ObservationAgent(
        config=VLMConfig(),
        observation_agent=injected,
        binary_agent=_mock_binary_agent(True, 0.9),
    )
    assert agent._observation_agent is injected


# ---------------------------------------------------------------------------
# detect_bird — async, injected mock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detect_bird_true():
    agent = ObservationAgent(
        config=VLMConfig(),
        observation_agent=_mock_observation_agent(_record()),
        binary_agent=_mock_binary_agent(True, 0.9),
    )
    result = await agent.detect_bird(
        [b"\xff\xd8fake1\xff\xd9"], {"tower": 3, "date": "09/23/2026"}
    )
    assert result == (True, 0.9)


@pytest.mark.asyncio
async def test_detect_bird_false():
    agent = ObservationAgent(
        config=VLMConfig(),
        observation_agent=_mock_observation_agent(_record()),
        binary_agent=_mock_binary_agent(False, 0.1),
    )
    result = await agent.detect_bird([b"\xff\xd8fake1\xff\xd9"], {})
    assert result == (False, 0.1)


@pytest.mark.asyncio
async def test_detect_bird_fails_safe_on_error():
    """A VLM error yields (False, 0.0) — never auto-detect on failure."""
    failing = mock.AsyncMock()
    failing.run.side_effect = RuntimeError("network down")
    agent = ObservationAgent(
        config=VLMConfig(),
        observation_agent=_mock_observation_agent(_record()),
        binary_agent=failing,
    )
    result = await agent.detect_bird([b"\xff\xd8x\xff\xd9"], {})
    assert result == (False, 0.0)


# ---------------------------------------------------------------------------
# propose — async, injected mock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_propose_returns_record():
    rec = _record()
    agent = ObservationAgent(
        config=VLMConfig(),
        observation_agent=_mock_observation_agent(rec),
        binary_agent=_mock_binary_agent(True, 0.9),
    )
    structured = await agent.propose(
        [b"\xff\xd8fake1\xff\xd9"],
        {"tower": 3, "date": "09/23/2026", "hour": 14, "minute": 20},
    )
    assert isinstance(structured, ObservationRecord)
    assert structured.tower == 3
    assert structured.num_adults == 5
    assert structured.nesting_stage == "nst"


@pytest.mark.asyncio
async def test_propose_falls_back_on_error():
    """A VLM error yields a minimal valid fallback record."""
    failing = mock.AsyncMock()
    failing.run.side_effect = RuntimeError("boom")
    agent = ObservationAgent(
        config=VLMConfig(),
        observation_agent=failing,
        binary_agent=_mock_binary_agent(True, 0.9),
    )
    rec = await agent.propose([b"\xff\xd8x\xff\xd9"], {"tower": 2, "hour": 10})
    assert isinstance(rec, ObservationRecord)
    assert rec.tower == 2
    assert rec.num_adults == 0
    assert rec.awake == "nap"


# ---------------------------------------------------------------------------
# Fallback helpers
# ---------------------------------------------------------------------------


def test_fallback_observation_snaps_minute():
    agent = create_agent()
    rec = agent._fallback_observation({"tower": 1, "hour": 9, "minute": 25})
    assert rec.minutes_past_hour == 20  # 25 snaps to 20


def test_validate_context_clamps_values():
    agent = create_agent()
    ctx = agent._validate_context({"tower": 99, "hour": 3, "minute": 41})
    assert ctx["tower"] == 4
    assert ctx["hour"] == 6
    assert ctx["minute"] == 41