"""Bounded, read-only collection of NASD/USD settled charges."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os

from .live_authorization import broker_authorization_digest
from .market_hours import EASTERN
from .settled_fee_observations import FeeObservationError, parse_fee_observations

TRANSACTIONS = "/uapi/overseas-stock/v1/trading/inquire-period-trans"
PROFITS = "/uapi/overseas-stock/v1/trading/inquire-period-profit"
FIELDS = frozenset("trad_dt sttl_dt pdno sll_buy_dvsn_cd ccld_qty ft_ccld_unpr2 tr_frcr_amt2 frcr_excc_amt_1 dmst_frcr_fee1 frcr_fee1 crcy_cd trad_day ovrs_pdno slcl_qty pchs_avg_pric avg_sll_unpr frcr_pchs_amt1 frcr_sll_amt_smtl1 ovrs_rlzt_pfls_amt ovrs_excg_cd smtl_fee1 ovrs_rlzt_pfls_tot_amt stck_buy_amt_smtl stck_sll_amt_smtl stck_sll_tlex".split())


def collect_pages(client, path, tr_id, params, suffix):
    pages, seen, continuation = [], set(), ""
    for _ in range(10):
        response = client._request("GET", path, tr_id=tr_id, params=params, tr_cont=continuation)
        page = {}
        for key in ("output1", "output2"):
            items = response.get(key)
            items = [items] if isinstance(items, dict) else items
            if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
                raise FeeObservationError("fee_rows_missing_or_invalid")
            page[key] = [{k: v for k, v in row.items() if k in FIELDS} for row in items]
        pages.append(page)
        if str(response.get("tr_cont") or getattr(client, "_last_tr_cont", "")).upper() not in ("M", "F"):
            return {"complete": True, "pages": pages}
        fk, nk = str(response.get("ctx_area_fk" + suffix, "")), str(response.get("ctx_area_nk" + suffix, ""))
        if not nk or (fk, nk) in seen:
            raise FeeObservationError("fee_continuation_invalid")
        seen.add((fk, nk))
        params = {**params, "CTX_AREA_FK" + suffix: fk, "CTX_AREA_NK" + suffix: nk}
        continuation = "N"
    raise FeeObservationError("fee_continuation_limit")


def fee_cache_path(runtime):
    return runtime.state_root / "pocket_web" / "settled-fee-observations.json"


def collect_fee_snapshot(runtime, *, client=None, now=None):
    checked = now or datetime.now(timezone.utc)
    if client is None:
        from .production_checks import ProductionReadOnlyClient, make_client
        class FeeReader(ProductionReadOnlyClient):
            _ALLOWED_TRANSPORT = ProductionReadOnlyClient._ALLOWED_TRANSPORT | frozenset({
                ("GET", TRANSACTIONS), ("GET", PROFITS)})
        client = FeeReader(make_client(runtime, read_only=True).credentials)
        client._token_cache_path = runtime.token_cache
    today = checked.astimezone(EASTERN).date()
    start, end = (today - timedelta(days=29)).strftime("%Y%m%d"), today.strftime("%Y%m%d")
    identity = {"CANO": runtime.config.kis.account_no, "ACNT_PRDT_CD": runtime.config.kis.account_product_code}
    tx = collect_pages(client, TRANSACTIONS, "CTOS4001R", {**identity,
        "ERLM_STRT_DT": start, "ERLM_END_DT": end, "OVRS_EXCG_CD": "NASD", "PDNO": "", "SLL_BUY_DVSN_CD": "00",
        "LOAN_DVSN_CD": "", "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""}, "100")
    profits = collect_pages(client, PROFITS, "TTTS3039R", {**identity,
        "INQR_STRT_DT": start, "INQR_END_DT": end, "OVRS_EXCG_CD": "NASD", "NATN_CD": "", "CRCY_CD": "USD",
        "PDNO": "", "WCRC_FRCR_DVSN_CD": "01", "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}, "200")
    payload = {"schema_version": 1, "account_digest": broker_authorization_digest(runtime.config),
               "checked_at": checked.isoformat(), "query_from": start, "query_to": end, "scope": "NASD/USD",
               "transactions": tx, "profits": profits}
    parse_fee_observations(payload, payload["account_digest"], checked)
    return payload


def refresh_fee_observations(runtime, *, client=None, now=None, output=None):
    payload = collect_fee_snapshot(runtime, client=client, now=now)
    path = output or fee_cache_path(runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    from .file_lock import exclusive_file_lock
    with exclusive_file_lock(path.with_suffix(".lock"), 2):
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    return parse_fee_observations(payload, payload["account_digest"], datetime.now(timezone.utc) if now is None else now)
