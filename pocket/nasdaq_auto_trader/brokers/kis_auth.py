from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from re import fullmatch
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request

from ..live_canary_policy import CANARY_POLICY
from .common import BrokerOrderRejected, BrokerRequestError
from .common import broker_urlopen as urlopen
from .kis_diagnostics import (
    ORDER_PATH,
    credential_secrets,
    format_kis_error,
    kis_error_diagnostics,
    order_ids_present,
    parse_kis_error_payload,
)


class KISAuthMixin:
    def _request(
        self,
        method: str,
        path: str,
        tr_id: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        tr_cont: str = "",
        deadline: float | None = None,
    ) -> Any:
        self._ensure_token()
        effective_deadline = deadline
        if effective_deadline is None:
            effective_deadline = getattr(self, "_reconciliation_deadline", None)
        query = f"?{urlencode(params)}" if params else ""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = Request(
            f"{self.base_url}{path}{query}",
            data=data,
            method=method,
            headers={
                "authorization": f"Bearer {self._access_token}",
                "appkey": self.credentials.app_key,
                "appsecret": self.credentials.app_secret,
                "tr_id": tr_id,
                "custtype": "P",
                "tr_cont": tr_cont,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        for attempt in range(CANARY_POLICY.maximum_get_retries + 1):
            timeout = self._remaining_timeout(effective_deadline)
            try:
                self._active_timeout_seconds = timeout
                return self._open_json(request, "KIS API")
            except (ConnectionError, OSError, TimeoutError, BrokerRequestError) as exc:
                retryable = isinstance(exc, (ConnectionError, OSError, TimeoutError)) or "EGW00201" in str(exc)
                if (
                    method != "GET"
                    or not retryable
                    or attempt >= CANARY_POLICY.maximum_get_retries
                ):
                    raise
                delay = min(2.0, 0.5 * (2**attempt) + max(0.0, self._retry_jitter()))
                if effective_deadline is not None and self._retry_clock() + delay >= effective_deadline:
                    raise BrokerRequestError("KIS GET reconciliation deadline exceeded") from exc
                sleeper = self._retry_sleep or time.sleep
                sleeper(delay)
            finally:
                self._active_timeout_seconds = None
        raise BrokerRequestError("KIS GET retry state invalid")

    def _ensure_token(self) -> None:
        now = datetime.now(timezone.utc)
        if self._access_token and now < self._token_expires_at:
            return
        if self._load_cached_token(now):
            return
        body = {
            "grant_type": "client_credentials",
            "appkey": self.credentials.app_key,
            "appsecret": self.credentials.app_secret,
        }
        request = Request(
            f"{self.base_url}/oauth2/tokenP",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        payload = self._open_json(request, "KIS token")
        token = payload.get("access_token")
        if not token:
            raise BrokerRequestError(
                f"KIS token response missing access_token: {payload}"
            )
        self._access_token = str(token)
        expires_in = int(payload.get("expires_in", 86400))
        self._token_expires_at = now + timedelta(seconds=max(expires_in - 60, 60))
        self._write_cached_token()

    def _load_cached_token(self, now: datetime) -> bool:
        try:
            payload = json.loads(self._token_cache_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            return False

        if not isinstance(payload, dict):
            return False
        if payload.get("cache_key") != self._token_cache_key():
            return False
        token = payload.get("access_token")
        expires_at_raw = payload.get("expires_at")
        if not token or not expires_at_raw:
            return False
        try:
            expires_at = datetime.fromisoformat(str(expires_at_raw))
        except ValueError:
            return False
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if now >= expires_at:
            return False

        self._access_token = str(token)
        self._token_expires_at = expires_at
        return True

    def _write_cached_token(self) -> None:
        payload = {
            "cache_key": self._token_cache_key(),
            "access_token": self._access_token,
            "expires_at": self._token_expires_at.isoformat(),
        }
        try:
            self._token_cache_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            self._token_cache_write_error = exc

    def _token_cache_key(self) -> str:
        source = f"{self.base_url}|{self.credentials.app_key}"
        return sha256(source.encode("utf-8")).hexdigest()

    def _open_json(
        self,
        request: Request,
        label: str,
    ) -> Any:
        try:
            timeout = min(
                float(self.credentials.timeout),
                float(CANARY_POLICY.max_get_timeout_seconds),
                self._active_timeout_seconds
                if self._active_timeout_seconds is not None
                else float(CANARY_POLICY.max_get_timeout_seconds),
            )
            with urlopen(request, timeout=timeout) as response:
                self._last_tr_cont = response.headers.get("tr_cont", "")
                text = response.read().decode("utf-8")
        except HTTPError as exc:
            error_text = exc.read().decode("utf-8", errors="replace")
            payload = parse_kis_error_payload(error_text)
            diagnostics = kis_error_diagnostics(
                payload, request, http_status=exc.code, secrets=self._diagnostic_secrets(),
            )
            raise BrokerRequestError(
                format_kis_error(label, diagnostics, error_text),
                diagnostics=diagnostics,
            ) from exc

        if not text:
            return {}
        payload = json.loads(text)
        rt_cd_raw = payload.get("rt_cd") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and rt_cd_raw is not None and str(rt_cd_raw) != "0":
            diagnostics = kis_error_diagnostics(
                payload, request, http_status=response.status, secrets=self._diagnostic_secrets(),
            )
            code = payload.get("msg_cd")
            if self._definitive_order_rejection(request, response.status, payload, code):
                raise BrokerOrderRejected(str(code or "rejected"), diagnostics=diagnostics)
            raise BrokerRequestError(
                format_kis_error(label, diagnostics),
                diagnostics=diagnostics,
            )
        return payload

    def _diagnostic_secrets(self) -> tuple[str, ...]:
        return credential_secrets(self.credentials, getattr(self, "_access_token", None))

    def _definitive_order_rejection(
        self,
        request: Request,
        status: int,
        payload: dict[str, Any],
        code: object,
    ) -> bool:
        # HTTP 200 + any non-zero rt_cd + APBK business code + no order number is a
        # completed broker rejection. KIS uses rt_cd 1 and other non-zero values
        # such as 7 for the same pre-acceptance refusal. Gateway EGW codes,
        # timeouts and payloads that still carry an order id stay unresolved so a
        # live order is never retried blindly.
        rt_cd = str(payload.get("rt_cd") or "")
        return bool(
            request.get_method() == "POST"
            and urlsplit(request.full_url).path == ORDER_PATH
            and status == 200
            and rt_cd not in ("", "0")
            and isinstance(code, str) and fullmatch(r"APBK[0-9]{4}", code)
            and payload.get("output") in (None, "", {})
            and not order_ids_present(payload)
        )

    def _remaining_timeout(self, deadline: float | None) -> float:
        if deadline is None:
            return float(CANARY_POLICY.max_get_timeout_seconds)
        remaining = deadline - self._retry_clock()
        if remaining <= 0:
            raise BrokerRequestError("KIS GET reconciliation deadline exceeded")
        return min(float(CANARY_POLICY.max_get_timeout_seconds), remaining)
