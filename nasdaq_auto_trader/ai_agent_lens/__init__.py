"""Experimental stage-1 AI Agent Lens paper/backtest pipeline.

This package does not import the live engine, brokers, or order routes.
``CURRENT_PROMOTION_STAGE`` is 1. Later stages are declared and disabled.
"""

from .debate import DebateResult, LensReviewer, ReviewerOpinion, verify_setup
from .entry_gate import EntryLensDecision, EntryLensFacts, EntryLensHooks, evaluate_entry
from .guards import (
    HARD_CONSECUTIVE_LOSSES,
    HARD_DAILY_LOSS_LIMIT_PCT,
    HARD_MAX_SLIPPAGE_PCT,
    KillSwitchMonitor,
)
from .journal import TradeJournal, default_journal_path
from .packet import SCHEMA, SPEC_PINE_BLOB, AiAgentLens, LensConfig, build_risk_map
from .paper import (
    CURRENT_PROMOTION_STAGE,
    PROMOTION_LADDER,
    PaperConfig,
    PaperRunner,
    Stage1BoundaryError,
)

__all__ = [
    "SCHEMA",
    "SPEC_PINE_BLOB",
    "CURRENT_PROMOTION_STAGE",
    "PROMOTION_LADDER",
    "HARD_CONSECUTIVE_LOSSES",
    "HARD_DAILY_LOSS_LIMIT_PCT",
    "HARD_MAX_SLIPPAGE_PCT",
    "AiAgentLens",
    "DebateResult",
    "EntryLensDecision",
    "EntryLensFacts",
    "EntryLensHooks",
    "KillSwitchMonitor",
    "LensConfig",
    "LensReviewer",
    "PaperConfig",
    "PaperRunner",
    "ReviewerOpinion",
    "Stage1BoundaryError",
    "TradeJournal",
    "build_risk_map",
    "default_journal_path",
    "evaluate_entry",
    "verify_setup",
]
