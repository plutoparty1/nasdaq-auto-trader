"""Machine-readable pre-submit block reasons and Korean operator messages."""
from __future__ import annotations

REASON_KO: dict[str, str] = {
    "automatic_order_reconciliation_required": "이전 주문 결과가 확정되지 않은 기록(uncertain)이 남아 모든 자동 주문을 보류하고 있습니다.",
    "automatic_order_submission_in_progress": "이전 자동주문이 제출 중으로 남아 있어 중복 주문을 막기 위해 대기합니다.",
    "live_authorization_attempt_limit_reached": "오늘 허용된 자동주문 시도 횟수를 모두 사용했습니다.",
    "market_close_stop_active": "장 마감 전 주문 중지 시간입니다.",
    "broker_response_not_submitted": "증권사가 주문을 접수하지 않았습니다.",
    "broker_rejection_cooldown": "증권사 주문 거부 후 30분 대기 중입니다.",
    "broker_rejection_circuit_open": "증권사 주문 거부가 연속으로 발생해 오늘 신규 매수를 멈췄습니다.",
    "regular_market_closed": "미국 정규장이 열려 있지 않습니다.",
    "overseas_etp_buy_excluded": "해외 ETP 매수가 금지되어 이 종목 주문을 제출하지 않았습니다.",
    "automatic_order_capacity_changed": "소액 계좌 주문 한도($35 등) 또는 매수 여력이 부족해 제출 전에 보류했습니다.",
    "learned_daily_loss_limit_reached": "학습된 일일 손실 한도에 도달해 신규 매수를 보류했습니다.",
    "learned_daily_order_limit_reached": "학습된 일일 주문 한도에 도달해 보류했습니다.",
    "automatic_symbol_open_order_pending": "같은 종목의 미체결 주문이 있어 제출을 보류했습니다.",
    "automatic_buy_open_order_pending": "미체결 매수 주문이 있어 추가 매수를 보류했습니다.",
    "automatic_open_order_check_unavailable": "미체결 주문을 확인하지 못해 제출을 보류했습니다.",
    "automatic_order_reconciliation_unavailable": "주문 직전 잔고·미체결 대조에 실패해 제출을 보류했습니다.",
    "safe_release_order_lock": "안전 배포 잠금으로 주문을 제출하지 않았습니다.",
    "live_trading_disabled": "실거래가 꺼져 있어 주문을 제출하지 않았습니다.",
    "live_order_confirmation_required": "실주문 확인이 없어 제출을 보류했습니다.",
    "unattended_live_requires_approved_strategy": "무인 실거래는 승인된 전략이 필요합니다.",
    "automatic_order_context_missing": "자동주문 문맥이 없어 제출을 보류했습니다.",
    "max_position_qty_exceeded": "종목당 최대 수량을 넘어 제출을 보류했습니다.",
    "budget_cannot_afford_minimum_share": "예산으로 1주를 살 수 없어 제출을 보류했습니다.",
    "pocket_budget_exceeded": "현금 예산 또는 투자 한도를 넘어 제출을 보류했습니다.",
    "entry_risk_capacity": "1주 비용이 예산 또는 손실 한도를 넘어 제출을 보류했습니다.",
    "pre_submit_block_reason_missing": "제출 전 보류 사유가 기록되지 않았습니다.",
    "etf_core_symbol_blocked": "ETF 코어 모드가 허용하지 않는 종목이라 매수를 보류했습니다.",
    "etf_core_insufficient_cash": "ETF 코어 매수에 필요한 결제 현금이 부족합니다.",
    "etf_core_already_held": "ETF 코어 종목을 이미 보유하고 있어 추가 매수하지 않습니다.",
    "etf_core_monthly_order_cap": "이번 달 ETF 코어 주문 한도에 도달했습니다.",
    "etf_core_reentry_cooldown": "ETF 코어 재진입 대기 기간입니다.",
    "safety_halt_active": "자동 안전 중단 가드가 신규 매수를 보류 중입니다.",
}


def korean_block_reason(reason: str) -> str:
    text = str(reason or "").strip()
    if not text:
        return REASON_KO["pre_submit_block_reason_missing"]
    if text in REASON_KO:
        return REASON_KO[text]
    if text.startswith("broker_order_rejected:"):
        return f"증권사가 주문을 거절했습니다 ({text.split(':', 1)[1]})."
    if text.startswith("order_response_not_submitted:"):
        return "증권사 응답이 주문 접수로 확인되지 않았습니다."
    if text.startswith("safety_halt"):
        return REASON_KO["safety_halt_active"]
    return text
