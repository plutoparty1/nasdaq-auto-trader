"""ETF core mode and Phase 1 guard toggles for the pocket web app.

Both flags default to off. The saved values live in trading_config.json, which
the production runtime loads into the engine. Changing them invalidates the
current live-trading approval; callers must stop a running session first.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from .config_settings import SettingsError, TradingSettings
from .config_storage import load_or_create_settings, save_settings

STRATEGY_MODE_KEYS = ("etf_core_mode_enabled", "phase1_guard_enabled")

LABELS = {
    "etf_core_mode_enabled": "ETF 코어 모드 (SPYM 저회전 보유)",
    "phase1_guard_enabled": "Phase 1 출혈 차단 필터",
}


def parse_strategy_mode_updates(payload: dict) -> dict[str, bool]:
    """Accept only the two boolean toggles. Other keys are rejected."""

    if not isinstance(payload, dict) or not payload:
        raise ValueError("변경할 전략 모드를 지정해 주세요.")
    unknown = set(payload) - set(STRATEGY_MODE_KEYS)
    if unknown:
        raise ValueError("전략 모드 항목을 확인해 주세요.")
    updates: dict[str, bool] = {}
    for key in STRATEGY_MODE_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, bool):
            raise ValueError("전략 모드는 켜기 또는 끄기로만 바꿀 수 있습니다.")
        updates[key] = value
    if not updates:
        raise ValueError("변경할 전략 모드를 지정해 주세요.")
    return updates


def load_strategy_modes(path: Path) -> TradingSettings:
    """Load trading settings, refusing to invent a file that is not there."""

    if not path.is_file():
        raise ValueError("trading_config.json이 없어 전략 모드를 저장할 수 없습니다.")
    try:
        return load_or_create_settings(path)
    except SettingsError as exc:
        raise ValueError("trading_config.json을 읽지 못했습니다. 설정 파일을 확인해 주세요.") from exc


def save_strategy_modes(path: Path, updates: dict[str, bool]) -> tuple[TradingSettings, bool]:
    """Persist toggles. The second value is whether any flag actually changed."""

    current = load_strategy_modes(path)
    updated = replace(current, **updates)
    changed = any(getattr(updated, key) != getattr(current, key) for key in updates)
    if not changed:
        return updated, False
    try:
        save_settings(updated, path)
    except SettingsError as exc:
        raise ValueError("trading_config.json에 전략 모드를 저장하지 못했습니다.") from exc
    return updated, True


def apply_strategy_modes(runtime, settings: TradingSettings):
    """Point the in-memory runtime and its factory at the saved flags.

    ProductionRuntime is frozen, and the engine factory reads runtime.config
    rather than the controller copy. Both references are replaced.
    """

    flags = {key: bool(getattr(settings, key)) for key in STRATEGY_MODE_KEYS}
    next_settings = replace(runtime.settings, **flags)
    next_config = replace(
        runtime.config,
        strategy=replace(runtime.config.strategy, **flags),
    )
    try:
        updated = replace(runtime, settings=next_settings, config=next_config)
    except TypeError:
        runtime.settings = next_settings
        runtime.config = next_config
        updated = runtime
    return updated


def strategy_mode_view(*, connected: bool, saved: TradingSettings | None, strategy) -> dict:
    """Status payload for the web UI. Active flags are what the engine reads."""

    saved_etf = bool(saved.etf_core_mode_enabled) if saved is not None else False
    saved_phase1 = bool(saved.phase1_guard_enabled) if saved is not None else False
    active_etf = bool(getattr(strategy, "etf_core_mode_enabled", False)) if strategy is not None else False
    active_phase1 = bool(getattr(strategy, "phase1_guard_enabled", False)) if strategy is not None else False
    if not connected:
        message = "운영 폴더를 연결하면 trading_config.json에 저장되고 엔진에 적용됩니다."
    elif active_etf != saved_etf or active_phase1 != saved_phase1:
        message = "저장값과 엔진 적용 상태가 다릅니다. 실거래를 끄고 다시 저장해 주세요."
    elif active_etf or active_phase1:
        message = "선택한 전략 모드가 엔진에 적용되어 있습니다. 실거래는 별도 승인이 필요합니다."
    else:
        message = "전략 모드는 꺼져 있습니다. 저장해도 실거래는 켜지지 않습니다."
    return {
        "connected": connected,
        "persisted": saved is not None,
        "storage": "trading_config.json",
        "etf_core_mode_enabled": saved_etf,
        "phase1_guard_enabled": saved_phase1,
        "active_etf_core_mode": active_etf,
        "active_phase1_guard": active_phase1,
        "labels": dict(LABELS),
        "reapproval_required": True,
        "message": message,
    }
