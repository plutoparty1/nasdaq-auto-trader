from __future__ import annotations

import time

from .ai_quant_lab.audit_logger import AuditEvent
from .ai_quant_lab.types import JsonObject
from .automatic_order_types import (
    AuditSink,
    AutomaticBlockRequest,
    AutomaticOrderBlock,
    AutomaticOrderPermit,
)
from .broker_response import (
    broker_order_id,
    broker_response_reconcile_required,
    broker_response_submitted,
)
from .order_block_reasons import korean_block_reason
from .session_claims import AcceptedBuyReceipt, AcceptedSellReceipt, ClaimStatus
from .trading_session_store import SessionStoreError, TradingSessionStore


class AutomaticOrderAuditor:
    def __init__(self, audit: AuditSink, session_store: TradingSessionStore) -> None:
        self.audit = audit
        self.session_store = session_store

    def blocked(self, request: AutomaticBlockRequest) -> AutomaticOrderBlock:
        self.audit.append(
            AuditEvent(
                "automatic_order_blocked",
                strategy_id=request.context.strategy_id,
                strategy_version=request.context.strategy_version,
                payload={
                    "symbol": request.order.symbol,
                    "side": request.order.side,
                    "reason": request.reason,
                    "reason_ko": korean_block_reason(request.reason),
                    "signal_timestamp": request.context.signal_timestamp,
                    "elapsed_milliseconds": round(
                        (time.monotonic() - request.started_monotonic) * 1000,
                        3,
                    ),
                },
            )
        )
        return AutomaticOrderBlock(request.reason, request.terminal)

    def finish(
        self,
        permit: AutomaticOrderPermit,
        response: JsonObject,
    ) -> AutomaticOrderBlock | None:
        submitted = broker_response_submitted(response)
        order_id = broker_order_id(response)
        accepted_sell = submitted and permit.key.side == "sell"
        sell_receipt = AcceptedSellReceipt(
            order_id, permit.key.symbol, permit.key.market_date, permit.initial_position_qty,
            permit.planned_quantity, permit.account_digest,
        ) if accepted_sell and order_id else None
        uncertain = broker_response_reconcile_required(response) or (accepted_sell and not order_id)
        status = (
            ClaimStatus.UNCERTAIN if uncertain
            else ClaimStatus.SUBMITTED if submitted else ClaimStatus.REJECTED
        )
        blocked_reason = "broker_response_not_submitted"
        if not submitted and not uncertain:
            response_reason = response.get("reason")
            response_status = str(response.get("status") or "")
            if isinstance(response_reason, str) and response_reason.strip():
                blocked_reason = response_reason.strip()
            elif response_status == "blocked":
                blocked_reason = "pre_submit_block_reason_missing"
        outcome_written = self.audit.append(
            AuditEvent(
                "automatic_order_submitted" if submitted else "automatic_order_blocked",
                strategy_id=permit.context.strategy_id,
                strategy_version=permit.context.strategy_version,
                payload={
                    "symbol": permit.key.symbol,
                    "side": permit.key.side,
                    "signal_timestamp": permit.key.signal_timestamp,
                    "broker_submitted": submitted,
                    **({"broker_order_id": order_id, "account_digest": permit.account_digest}
                       if accepted_sell and order_id else {}),
                    "reason": (
                        "order_response_reconcile_required" if uncertain
                        else "" if submitted else blocked_reason
                    ),
                    **({} if submitted or uncertain else {
                        "reason_ko": korean_block_reason(blocked_reason),
                    }),
                    "elapsed_milliseconds": round(
                        (time.monotonic() - permit.started_monotonic) * 1000,
                        3,
                    ),
                },
            )
        )
        if not outcome_written:
            return self._uncertain_outcome(permit, sell_receipt)
        try:
            receipt = None
            if submitted and permit.key.side == "buy":
                receipt = AcceptedBuyReceipt(
                    order_id,
                    permit.key.symbol, permit.key.market_date,
                    permit.initial_position_qty, permit.planned_quantity,
                )
            if sell_receipt is not None:
                self.session_store.complete(permit.key, status, sell_receipt=sell_receipt)
            else:
                self.session_store.complete(permit.key, status, receipt)
        except SessionStoreError:
            return AutomaticOrderBlock(
                "claim_finalization_failed_reconcile_required",
                terminal=True,
            )
        if uncertain:
            if permit.key.side == "sell":
                return AutomaticOrderBlock("automatic_sell_receipt_reconciliation_pending")
            return AutomaticOrderBlock("order_response_reconcile_required", terminal=True)
        return None

    def _uncertain_outcome(
        self,
        permit: AutomaticOrderPermit,
        sell_receipt: AcceptedSellReceipt | None = None,
    ) -> AutomaticOrderBlock:
        try:
            if sell_receipt is not None:
                self.session_store.complete(permit.key, ClaimStatus.UNCERTAIN, sell_receipt=sell_receipt)
            else:
                self.session_store.complete(permit.key, ClaimStatus.UNCERTAIN)
        except SessionStoreError:
            return AutomaticOrderBlock(
                "order_outcome_and_claim_finalization_failed_reconcile_required",
                terminal=True,
            )
        return AutomaticOrderBlock(
            "order_outcome_audit_failed_reconcile_required",
            terminal=True,
        )
