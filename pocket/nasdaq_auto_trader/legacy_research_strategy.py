"""Historical comparator for offline experiments; never selected by live code."""
from .strategy import TechnicalStrategy
from .indicators import atr


class LegacyResearchStrategy(TechnicalStrategy):
    def blocks_conflicting_entry(self) -> bool:
        return False

    def _requires_valid_atr(self) -> bool:
        return self.config.corrected_exits

    def _risk_per_share(self, bars, latest_price):
        # Preserve the recorded historical comparator; production uses first exit.
        fixed = latest_price * self.config.stop_loss_pct
        if len(bars) < self.config.atr_period + 1:
            return fixed
        return max(fixed, atr(bars,self.config.atr_period)*self.config.atr_stop_multiplier)
