from datetime import UTC, datetime, timedelta
import json

import pytest

from nasdaq_auto_trader.pocket_start_diagnostics import record_start_blockers


NOW = datetime(2026, 11, 17, 2, 15, tzinfo=UTC)  # still Nov 16 in New York
BUDGET = "budget_cannot_afford_minimum_share"
LOSS = "pocket_loss_or_period_limit"


def records(directory):
    return json.loads((directory / "recurring-blockers.json").read_text(encoding="utf-8"))["sessions"]


def test_blockers_are_deduplicated_across_ticks_and_process_restarts(tmp_path):
    consent = tmp_path / "recurring-consent.json"
    assert record_start_blockers(consent, NOW, [BUDGET, BUDGET])
    path = tmp_path / "recurring-blockers.json"
    original = path.read_bytes()
    later = NOW + timedelta(minutes=1)
    assert not record_start_blockers(consent, later, [BUDGET])
    assert path.read_bytes() == original
    assert record_start_blockers(consent, later, [BUDGET, LOSS])
    assert records(tmp_path) == {"2026-11-16": {BUDGET: NOW.isoformat(), LOSS: later.isoformat()}}
    assert not consent.exists()
    assert not (tmp_path / "recurring-starts.jsonl").exists()


def test_different_market_date_recorded_even_with_same_reason(tmp_path):
    consent = tmp_path / "recurring-consent.json"
    assert record_start_blockers(consent, NOW, [BUDGET])
    assert record_start_blockers(consent, NOW + timedelta(hours=13), [BUDGET])
    assert list(records(tmp_path)) == ["2026-11-16", "2026-11-17"]


def test_audit_holds_latest_thirty_distinct_dates(tmp_path):
    consent = tmp_path / "recurring-consent.json"
    for offset in range(33):
        assert record_start_blockers(consent, NOW + timedelta(days=offset), [LOSS])
    data = records(tmp_path)
    assert len(data) == 30
    assert next(iter(data)) == "2026-11-19"
    before = (tmp_path / "recurring-blockers.json").read_bytes()
    assert not record_start_blockers(consent, NOW, [BUDGET])
    assert (tmp_path / "recurring-blockers.json").read_bytes() == before


def test_unknown_broker_text_never_appears_in_audit(tmp_path):
    consent = tmp_path / "recurring-consent.json"
    private = "private_broker_payload_that_must_not_be_stored"
    assert record_start_blockers(consent, NOW, [BUDGET, private, "account: dummy-data"])
    assert set(records(tmp_path)["2026-11-16"]) == {BUDGET, "unclassified_start_blocker"}
    assert private not in (tmp_path / "recurring-blockers.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("invalid", [
    "incomplete or malformed evidence",
    '{"schema_version":1,"sessions":{"0001-01-01":{"start_blocked":"0001-01-01T00:00:00+00:00"}}}',
    "[" * 1500 + "0" + "]" * 1500,
])
def test_bad_audit_is_preserved_without_raising_or_mutating_consent(tmp_path, invalid):
    consent = tmp_path / "recurring-consent.json"
    consent.write_text("existing consent", encoding="utf-8")
    path = tmp_path / "recurring-blockers.json"
    path.write_text(invalid, encoding="utf-8")
    assert not record_start_blockers(consent, NOW, [BUDGET])
    assert path.read_text(encoding="utf-8") == invalid
    assert consent.read_text(encoding="utf-8") == "existing consent"
