"""Cash-only purchase capacity; held shares are capital, never spendable cash."""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class AccountBudget:
    cash_usd: float
    spendable_usd: float
    capital_usd: float

    @classmethod
    def from_account(cls, account):
        values = (account.cash, account.equity, account.buying_power)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or
               not isfinite(v) or v < 0 for v in values) or account.equity < account.cash:
            raise ValueError('account_cash_budget_invalid')
        # ProductionUSDClient includes unsettled debits/credits in net assets.
        # Keep this basis as cash turns into shares; never spend held value,
        # margin buying power, KRW, or an assumed currency conversion.
        return cls(account.cash, min(account.cash, account.buying_power), account.equity)

    def purchase_cash(self, buffer_pct):
        return max(0.0, min(self.spendable_usd, self.cash_usd - self.capital_usd * buffer_pct))

    def view(self, risk, *, pending=False, exposure_usd=0.0):
        if not isfinite(exposure_usd) or exposure_usd < 0:
            raise ValueError('account_exposure_invalid')
        available = self.purchase_cash(risk.min_cash_buffer_pct)
        cash_only = risk.cash_only_portfolio is True
        if cash_only and risk.max_total_exposure_pct is not None:
            raise ValueError('account_cash_policy_mismatch')
        remaining = (None if cash_only else
            max(0.0, self.capital_usd * (risk.max_total_exposure_pct or 0) - exposure_usd))
        entry = min(available, self.capital_usd * risk.max_position_pct,
                    risk.max_order_notional if risk.max_order_notional is not None else float('inf'))
        if remaining is not None:
            entry = min(entry, remaining)
        return {'mode': 'account_cash', 'currency': 'USD', 'cash_usd': self.cash_usd,
                'spendable_cash_usd': self.spendable_usd,
                'cash_buffer_usd': self.capital_usd * risk.min_cash_buffer_pct,
                'purchase_cash_usd': 0.0 if pending else available,
                'remaining_total_exposure_usd': remaining,
                'cash_only_portfolio': cash_only,
                'aggregate_exposure_cap_applied': not cash_only,
                'max_entry_including_fee_usd': 0.0 if pending else max(0.0, entry),
                'allocation_basis_usd': self.capital_usd,
                'pending_orders_block_new_buys': bool(pending),
                'fixed_krw_ceiling_applied': False,
                'price_and_fee_included': True,
                'symbol_buying_power_rechecked_before_order': True}
