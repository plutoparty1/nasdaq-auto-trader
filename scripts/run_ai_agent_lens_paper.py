# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Stage-1 paper/backtest verification for the AI Agent Lens pipeline.

The script loads bars through the repository CSV loader, or builds a
deterministic hourly sample and round-trips that sample through the loader.
It does not import the live engine. Network and subprocess use is rejected.

Run from the repository root:

    python scripts/run_ai_agent_lens_paper.py
    python scripts/run_ai_agent_lens_paper.py --csv path/to/bars.csv --symbol QQQ
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType


class OfflineNetworkError(RuntimeError):
    pass


def deny_network(event: str, args: tuple[str, ...]) -> None:
    if event.startswith("socket.") or event in {
        "http.client.connect",
        "urllib.Request",
        "subprocess.Popen",
    }:
        raise OfflineNetworkError(
            "network and subprocess access are forbidden in the lens paper runner"
        )


sys.addaudithook(deny_network)
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
OFFLINE_PACKAGE = ModuleType("nasdaq_auto_trader")
OFFLINE_PACKAGE.__path__ = [str(REPO_ROOT / "nasdaq_auto_trader")]  # type: ignore[attr-defined]
sys.modules["nasdaq_auto_trader"] = OFFLINE_PACKAGE

from nasdaq_auto_trader.ai_agent_lens.journal import TradeJournal
from nasdaq_auto_trader.ai_agent_lens.paper import (
    PaperConfig,
    PaperRunner,
    deterministic_sample_bars,
)
from nasdaq_auto_trader.data import load_bars_csv
from nasdaq_auto_trader.models import Bar


def write_sample_csv(path: Path, bars: list[Bar]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["symbol", "timestamp", "open", "high", "low", "close", "volume"],
        )
        writer.writeheader()
        for bar in bars:
            writer.writerow(
                {
                    "symbol": bar.symbol,
                    "timestamp": bar.timestamp,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                }
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, help="OHLCV CSV with the repository columns")
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--journal", type=Path, default=Path("logs") / "ai_agent_lens_journal.jsonl")
    parser.add_argument("--timeframe", default="60")
    parser.add_argument("--htf-timeframe", default="240")
    parser.add_argument("--slippage-pct", type=float, default=0.01)
    args = parser.parse_args()
    if args.slippage_pct > 0.5:
        raise SystemExit("verification slippage must stay at or below the 0.5% kill-switch")

    sample_csv = Path("logs") / "ai_agent_lens_sample.csv"
    if args.csv is None:
        write_sample_csv(sample_csv, deterministic_sample_bars())
        source = sample_csv
    else:
        source = args.csv
    loaded = load_bars_csv(source)
    if args.symbol in loaded:
        bars = loaded[args.symbol]
    else:
        bars = next(iter(loaded.values()))
    if args.journal.exists():
        args.journal.unlink()
    report = PaperRunner(
        PaperConfig(
            timeframe=args.timeframe,
            htf_timeframe=args.htf_timeframe,
            slippage_pct=args.slippage_pct,
            journal_path=args.journal,
        )
    ).run(bars)
    payload = report.to_dict()
    records = TradeJournal(args.journal).read_records()
    payload["journal_type_counts"] = dict(Counter(record["type"] for record in records))
    payload["source_csv"] = str(source)
    payload["loader"] = "nasdaq_auto_trader.data.load_bars_csv"
    text = json.dumps(payload, indent=2)
    print(text)
    report_path = Path("logs") / "ai_agent_lens_paper_report.json"
    report_path.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
