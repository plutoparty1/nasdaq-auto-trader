"""Deterministic Bull vs Bear verification for an AI Agent Lens packet.

The default verdict is ``VETO``. A long setup is not approved just because the
long score is high: the bull case has to clear published gates and the bear
case has to be the weaker side. An optional reviewer can be plugged in later.
It may tighten a verdict (``APPROVE`` to ``REDUCE_SIZE`` or ``VETO``) and
cannot loosen one. Kill-switches stay outside this module and always win.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal, Mapping, Protocol


Verdict = Literal["APPROVE", "VETO", "REDUCE_SIZE"]
ProposalSide = Literal["LONG", "SHORT", "NONE"]
_VERDICT_RANK = {"APPROVE": 0, "REDUCE_SIZE": 1, "VETO": 2}
_SIZE = {"APPROVE": 1.0, "REDUCE_SIZE": 0.5, "VETO": 0.0}
_BEARISH_PATTERNS = {
    "BEARISH_ENGULFING",
    "SHOOTING_STAR",
    "BEARISH_MARUBOZU",
    "WIDE_RANGE_BEAR",
}


class DebateInputError(ValueError):
    """Raised when a packet is missing a field the debate needs."""


@dataclass(frozen=True, slots=True)
class Evidence:
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class SideCase:
    side: Literal["BULL", "BEAR"]
    thesis: str
    confidence: int
    evidence: tuple[Evidence, ...]
    risk_flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewerOpinion:
    """Optional later reviewer. ``verdict`` is a suggestion, not an order."""

    verdict: Verdict
    commentary: str


@dataclass(frozen=True, slots=True)
class DebateResult:
    verdict: Verdict
    reasons: tuple[str, ...]
    size_multiplier: float
    bull: SideCase
    bear: SideCase
    proposal_side: ProposalSide
    source: str = "deterministic"
    reviewer_verdict: Verdict | None = None
    reviewer_effect: str = "reviewer_not_used"
    reviewer_commentary: str | None = None
    confidence_gap: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LensReviewer(Protocol):
    """Plug-in point for a later LLM reviewer. The core pipeline does not call a model."""

    def review(
        self,
        packet: Mapping[str, Any],
        deterministic: DebateResult,
    ) -> ReviewerOpinion | None:
        """Return a tighter opinion, or ``None`` to keep the deterministic verdict."""


def verify_setup(
    packet: Mapping[str, Any],
    reviewer: LensReviewer | None = None,
) -> DebateResult:
    """Build both cases and return the risk-manager verdict."""

    _require_schema(packet)
    bull_confidence, bull_notes = _bull_confidence(packet)
    bear_confidence, bear_flags = _bear_confidence(packet)
    proposal = _proposal_side(packet)
    bull = SideCase(
        side="BULL",
        thesis=(
            f"Long confluence {int(_get(packet, 'scores', 'long'))}/100 "
            f"in regime {packet['regime']}."
        ),
        confidence=bull_confidence,
        evidence=_bull_evidence(packet, bull_notes),
        risk_flags=(),
    )
    bear = SideCase(
        side="BEAR",
        thesis=(
            f"Bear confluence {int(_get(packet, 'scores', 'short'))}/100 "
            f"with {len(bear_flags)} risk flags."
        ),
        confidence=bear_confidence,
        evidence=_bear_evidence(packet, bear_flags),
        risk_flags=bear_flags,
    )
    vetoes, reductions = _gates(packet, proposal, bull_confidence, bear_confidence)
    if vetoes:
        verdict: Verdict = "VETO"
        reasons = tuple(vetoes)
    elif reductions:
        verdict = "REDUCE_SIZE"
        reasons = tuple(reductions)
    else:
        verdict = "APPROVE"
        reasons = (
            "long_setup_cleared_bull_bear_gates"
            if proposal == "LONG"
            else "short_setup_cleared_bull_bear_gates",
        )
    gap = (
        bull_confidence - bear_confidence
        if proposal == "LONG"
        else bear_confidence - bull_confidence
    )
    deterministic = DebateResult(
        verdict=verdict,
        reasons=reasons,
        size_multiplier=_SIZE[verdict],
        bull=bull,
        bear=bear,
        proposal_side=proposal,
        confidence_gap=gap,
    )
    if reviewer is None:
        return deterministic
    return _apply_reviewer(packet, deterministic, reviewer)


def _apply_reviewer(
    packet: Mapping[str, Any],
    deterministic: DebateResult,
    reviewer: LensReviewer,
) -> DebateResult:
    try:
        opinion = reviewer.review(packet, deterministic)
    except Exception as exc:  # noqa: BLE001 - a reviewer must not loosen or crash the run
        return DebateResult(
            verdict=deterministic.verdict,
            reasons=deterministic.reasons + ("reviewer_error",),
            size_multiplier=deterministic.size_multiplier,
            bull=deterministic.bull,
            bear=deterministic.bear,
            proposal_side=deterministic.proposal_side,
            source="deterministic",
            reviewer_verdict=None,
            reviewer_effect="reviewer_error",
            reviewer_commentary=f"{type(exc).__name__}: {exc}",
            confidence_gap=deterministic.confidence_gap,
        )
    if opinion is None:
        return deterministic
    if opinion.verdict not in _VERDICT_RANK:
        raise DebateInputError("reviewer verdict must be APPROVE, VETO, or REDUCE_SIZE")
    if _VERDICT_RANK[opinion.verdict] > _VERDICT_RANK[deterministic.verdict]:
        final: Verdict = opinion.verdict
        effect = "reviewer_tightened"
        reasons = deterministic.reasons + ("reviewer_tightened",)
    elif _VERDICT_RANK[opinion.verdict] < _VERDICT_RANK[deterministic.verdict]:
        final = deterministic.verdict
        effect = "reviewer_loosening_ignored"
        reasons = deterministic.reasons + ("reviewer_loosening_ignored",)
    else:
        final = deterministic.verdict
        effect = "reviewer_agreed"
        reasons = deterministic.reasons
    return DebateResult(
        verdict=final,
        reasons=reasons,
        size_multiplier=_SIZE[final],
        bull=deterministic.bull,
        bear=deterministic.bear,
        proposal_side=deterministic.proposal_side,
        source="deterministic_plus_reviewer",
        reviewer_verdict=opinion.verdict,
        reviewer_effect=effect,
        reviewer_commentary=opinion.commentary,
        confidence_gap=deterministic.confidence_gap,
    )


def _gates(
    packet: Mapping[str, Any],
    proposal: ProposalSide,
    bull_confidence: int,
    bear_confidence: int,
) -> tuple[list[str], list[str]]:
    if proposal == "NONE":
        return ["no_fresh_setup"], []
    atr = _get(packet, "volatility", "atr")
    atr_pct = _get(packet, "volatility", "atr_percentile")
    regime = str(packet["regime"])
    htf = str(_get(packet, "trend", "htf_bias"))
    structure_bias = str(_get(packet, "structure", "bias"))
    structure_event = str(_get(packet, "structure", "event"))
    rsi = _get(packet, "momentum", "rsi")
    macd = _get(packet, "momentum", "macd_hist")
    long_score = int(_get(packet, "scores", "long"))
    short_score = int(_get(packet, "scores", "short"))
    threshold = int(_get(packet, "scores", "threshold"))
    vetoes: list[str] = []
    reductions: list[str] = []
    if atr is None or float(atr) <= 0:
        vetoes.append("risk_map_unavailable")
    if atr_pct is None:
        vetoes.append("atr_percentile_unavailable")
    if regime == "HIGH_VOLATILITY":
        vetoes.append("regime_high_volatility")
    if proposal == "LONG":
        factors = _get(packet, "scores", "long_factors")
        aligned = _aligned(factors)
        if regime == "TREND_DOWN":
            vetoes.append("regime_trend_down")
        if htf == "DOWN":
            vetoes.append("htf_bias_down")
        if structure_bias == "BEARISH":
            vetoes.append("structure_bearish")
        if structure_event == "BREAK_DOWN":
            vetoes.append("structure_break_down")
        if long_score < threshold:
            vetoes.append("score_below_threshold")
        if short_score >= long_score:
            vetoes.append("bear_score_not_lower")
        if aligned < 3:
            vetoes.append("confluence_below_3")
        if rsi is None or float(rsi) >= 75:
            vetoes.append("rsi_overbought_or_missing")
        if macd is None or float(macd) <= 0:
            vetoes.append("macd_histogram_not_positive")
        if bear_confidence >= bull_confidence:
            vetoes.append("bear_confidence_not_lower")
        if htf in {"N/A", "FLAT"}:
            reductions.append("htf_not_confirmed_up")
        if regime == "RANGE":
            reductions.append("regime_range")
        if int(factors["volume"]) < 12:
            reductions.append("volume_not_confirmed")
        if atr_pct is not None and float(atr_pct) >= 75:
            reductions.append("atr_percentile_elevated")
        if aligned == 3:
            reductions.append("confluence_only_3")
        if bull_confidence - bear_confidence < 20:
            reductions.append("confidence_gap_below_20")
        if structure_bias != "BULLISH":
            reductions.append("structure_not_bullish")
    else:
        factors = _get(packet, "scores", "short_factors")
        aligned = _aligned(factors)
        if regime == "TREND_UP":
            vetoes.append("regime_trend_up")
        if htf == "UP":
            vetoes.append("htf_bias_up")
        if structure_bias == "BULLISH":
            vetoes.append("structure_bullish")
        if structure_event == "BREAK_UP":
            vetoes.append("structure_break_up")
        if short_score < threshold:
            vetoes.append("score_below_threshold")
        if long_score >= short_score:
            vetoes.append("bull_score_not_lower")
        if aligned < 3:
            vetoes.append("confluence_below_3")
        if rsi is None or float(rsi) <= 25:
            vetoes.append("rsi_oversold_or_missing")
        if macd is None or float(macd) >= 0:
            vetoes.append("macd_histogram_not_negative")
        if bull_confidence >= bear_confidence:
            vetoes.append("bull_confidence_not_lower")
        if htf in {"N/A", "FLAT"}:
            reductions.append("htf_not_confirmed_down")
        if regime == "RANGE":
            reductions.append("regime_range")
        if int(factors["volume"]) < 12:
            reductions.append("volume_not_confirmed")
        if atr_pct is not None and float(atr_pct) >= 75:
            reductions.append("atr_percentile_elevated")
        if aligned == 3:
            reductions.append("confluence_only_3")
        if bear_confidence - bull_confidence < 20:
            reductions.append("confidence_gap_below_20")
        if structure_bias != "BEARISH":
            reductions.append("structure_not_bearish")
    return vetoes, reductions


def _bull_confidence(packet: Mapping[str, Any]) -> tuple[int, tuple[str, ...]]:
    score = int(_get(packet, "scores", "long"))
    notes: list[str] = []
    if packet["regime"] != "TREND_UP":
        score -= 15
        notes.append("regime_not_trend_up")
    if _get(packet, "structure", "bias") != "BULLISH":
        score -= 10
        notes.append("structure_not_bullish")
    if _get(packet, "trend", "htf_bias") != "UP":
        score -= 10
        notes.append("htf_not_up")
    rsi = _get(packet, "momentum", "rsi")
    if rsi is not None and float(rsi) >= 75:
        score -= 10
        notes.append("rsi_overbought")
    macd = _get(packet, "momentum", "macd_hist")
    if macd is None or float(macd) <= 0:
        score -= 8
        notes.append("macd_not_positive")
    return _clamp(score), tuple(notes)


def _bear_confidence(packet: Mapping[str, Any]) -> tuple[int, tuple[str, ...]]:
    score = int(_get(packet, "scores", "short"))
    flags: list[str] = []
    regime = packet["regime"]
    if regime == "HIGH_VOLATILITY":
        score += 15
        flags.append("regime_high_volatility")
    elif regime == "TREND_DOWN":
        score += 12
        flags.append("regime_trend_down")
    htf = _get(packet, "trend", "htf_bias")
    if htf == "DOWN":
        score += 10
        flags.append("htf_bias_down")
    elif htf == "N/A":
        score += 8
        flags.append("htf_unconfirmed")
    elif htf == "FLAT":
        score += 4
        flags.append("htf_flat")
    if _get(packet, "structure", "bias") == "BEARISH":
        score += 10
        flags.append("structure_bearish")
    if _get(packet, "structure", "event") == "BREAK_DOWN":
        score += 10
        flags.append("structure_break_down")
    rsi = _get(packet, "momentum", "rsi")
    if rsi is not None and float(rsi) >= 75:
        score += 8
        flags.append("rsi_overbought")
    atr_pct = _get(packet, "volatility", "atr_percentile")
    if atr_pct is not None and float(atr_pct) >= 90:
        score += 8
        flags.append("atr_percentile_extreme")
    elif atr_pct is not None and float(atr_pct) >= 75:
        score += 6
        flags.append("atr_percentile_elevated")
    relative = _get(packet, "volume", "relative")
    if relative is not None and float(relative) < 1:
        score += 6
        flags.append("weak_volume")
    pattern = _get(packet, "candle", "pattern")
    if pattern in _BEARISH_PATTERNS:
        score += 6
        flags.append("bearish_candle_pattern")
    return _clamp(score), tuple(flags)


def _bull_evidence(packet: Mapping[str, Any], notes: tuple[str, ...]) -> tuple[Evidence, ...]:
    factors = _get(packet, "scores", "long_factors")
    evidence = [
        Evidence(code, f"{code} factor {int(factors[code])}/20")
        for code in ("trend", "momentum", "strength", "volume", "htf")
        if int(factors[code]) > 0
    ]
    evidence.append(Evidence("regime", str(packet["regime"])))
    evidence.append(Evidence("htf_bias", str(_get(packet, "trend", "htf_bias"))))
    evidence.append(Evidence("structure", str(_get(packet, "structure", "bias"))))
    evidence.append(Evidence("pattern", str(_get(packet, "candle", "pattern"))))
    evidence.extend(Evidence(note, note) for note in notes)
    return tuple(evidence)


def _bear_evidence(packet: Mapping[str, Any], flags: tuple[str, ...]) -> tuple[Evidence, ...]:
    factors = _get(packet, "scores", "short_factors")
    evidence = [
        Evidence(code, f"short {code} factor {int(factors[code])}/20")
        for code in ("trend", "momentum", "strength", "volume", "htf")
        if int(factors[code]) > 0
    ]
    evidence.extend(Evidence(flag, flag) for flag in flags)
    if not evidence:
        evidence.append(Evidence("no_bear_confirmation", "short factors are all zero"))
    return tuple(evidence)


def _aligned(factors: Mapping[str, Any]) -> int:
    return sum(
        1
        for key in ("trend", "momentum", "strength", "volume", "htf")
        if int(factors[key]) >= 12
    )


def _proposal_side(packet: Mapping[str, Any]) -> ProposalSide:
    event = str(packet["event"])
    if event == "LONG_SETUP":
        return "LONG"
    if event == "SHORT_SETUP":
        return "SHORT"
    return "NONE"


def _clamp(value: int) -> int:
    return max(0, min(100, value))


def _require_schema(packet: Mapping[str, Any]) -> None:
    if packet.get("schema") != "ai-agent-lens/v1":
        raise DebateInputError("packet schema must be ai-agent-lens/v1")
    for key in (
        "event",
        "regime",
        "scores",
        "trend",
        "structure",
        "momentum",
        "volatility",
        "volume",
        "candle",
    ):
        if key not in packet:
            raise DebateInputError(f"packet missing {key}")


def _get(packet: Mapping[str, Any], *keys: str) -> Any:
    current: Any = packet
    for key in keys:
        if not isinstance(current, Mapping) or key not in current:
            raise DebateInputError("packet missing " + ".".join(keys))
        current = current[key]
    return current
