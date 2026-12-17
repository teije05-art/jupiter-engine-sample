"""Classify source replies before any fact is written. Only an explicit empty answer means no record."""
from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from source_pull.connector import ParsedFact, RawResponse
from source_pull.transport import RequestsTransport, TransportError

DEFAULT_RETRY_AFTER = 60.0


def _seconds(value: Any) -> float:
    try:
        return max(float(value), 1.0)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER


def text(value: Any) -> str | None:
    if value is None:
        return None
    value = unicodedata.normalize("NFC", str(value).strip())
    return value or None


REFUSED = "source refused the request (HTTP 400)"


class EndpointConnector:
    endpoint = ""
    source_system = "scm"
    carries: frozenset[str] = frozenset()
    record_key = "data"
    stripped: tuple[str, ...] = ()
    timeout = 30.0
    # The messages of a 200 ``success: false`` the endpoint's own the retailer document names as "no record". None
    # unless documented or observed.
    no_record_messages: frozenset[str] = frozenset()

    def __init__(self, *, base_url: str, api_key: str, transport=None,
                 clock: Callable[[], datetime] | None = None):
        if not base_url:
            raise ValueError(f"{self.endpoint} has no configured URL")
        self.base_url = base_url
        self._api_key = api_key
        self._transport = transport or RequestsTransport()
        self._now = clock or (lambda: datetime.now(UTC))

    def __repr__(self) -> str:  # never shows the key
        return f"{type(self).__name__}({self.endpoint})"

    def fetch(self, code: str) -> RawResponse:
        return self._get({"PRODUCT_CODE": str(code)})

    def fetch_for_product(self, code: str) -> RawResponse:
        """Only a reply for the requested product may enter its history, including on retries."""
        raw = self.fetch(code)
        if raw.outcome != "answered":
            error = "source request failed" if raw.error and raw.error.startswith("success: false") else raw.error
            return replace(raw, body=None, error=error)
        rows = self._records(raw.body)
        stated = text(raw.body.get("productCode"))
        if stated not in (None, code) or any(text(row.get("productCode")) != code for row in rows):
            return replace(raw, body=None, outcome="failed", error="unexpected product code")
        return replace(raw, body={self.record_key: rows})

    def parse(self, raw: RawResponse) -> list[ParsedFact]:
        return []

    def set_aside(self, raw: RawResponse) -> list[tuple[str, str]]:
        """(field, reason) for each value in the response that ``parse`` read as no value of that field."""
        return []

    def _records(self, body: dict) -> list:
        records = body.get(self.record_key)
        return records if isinstance(records, list) else []

    def _strip(self, body: dict) -> tuple[dict, list[str]]:
        removed: set[str] = set()

        def clean(value):
            if isinstance(value, dict):
                removed.update(set(value).intersection(self.stripped))
                return {clean(k): clean(v) for k, v in value.items() if k not in self.stripped}
            if isinstance(value, list):
                return [clean(v) for v in value]
            if isinstance(value, str) and self._api_key:
                return value.replace(self._api_key, "<key>")
            return value

        return clean(body), sorted(removed)

    def _get(self, params: dict) -> RawResponse:
        called_at = self._now()

        def failed(status, error, retry_after=None, body=None):
            # An error text can quote the request it failed on; the key never leaves this object.
            if self._api_key and error:
                error = error.replace(self._api_key, "<key>")
            return RawResponse(outcome="failed", http_status=status, body=body, called_at=called_at, error=error,
                               retry_after=retry_after)

        try:
            result = self._transport.get(self.base_url, params=params,
                                         headers={"Authorization-Key": self._api_key, "Accept": "application/json"},
                                         timeout=self.timeout)
        except TransportError as exc:
            return failed(None, f"no answer: {exc}")
        headers = {str(k).lower(): v for k, v in (result.headers or {}).items()}
        if result.status == 429:
            return failed(429, "HTTP 429", _seconds(headers.get("retry-after")))
        if result.status == 400:
            return failed(400, REFUSED)
        if result.status != 200:
            return failed(result.status, f"HTTP {result.status}")
        try:
            body = json.loads(result.text)
        except ValueError:
            return failed(200, "unparseable body")
        if not isinstance(body, dict):
            return failed(200, "unexpected body")
        body, removed = self._strip(body)
        if body.get("success") is False or str(body.get("success")).strip().lower() == "false":
            # In normal form: the API may deliver Korean decomposed, and the documented message must match.
            stated = unicodedata.normalize("NFC", str(body.get("message") or "").strip())
            message = stated.lower()
            if "rate limit" in message or "too many" in message:
                return failed(200, "rate-limit refusal", _seconds(body.get("retry_after")), body)
            if stated in self.no_record_messages:
                return RawResponse(outcome="empty", http_status=200, body=body, called_at=called_at, error=None)
            return failed(200, f"success: false: {stated}" if stated else "success: false", body=body)
        rows = body.get(self.record_key, False)
        if rows is not None and (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)):
            return failed(200, "unexpected response structure", body=body)
        outcome = "answered" if self._records(body) else "empty"
        return RawResponse(outcome=outcome, http_status=200, body=body, called_at=called_at, error=None,
                           stripped_keys=removed)
