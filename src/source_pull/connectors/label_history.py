"""labelHistory: approved artwork and label history. States no product fact.

Every record is kept in ``seq`` order. ``approvalStatus=F`` means final approval, not "latest". Artwork
files and viewer links are recorded as links and never fetched; they may need an SCM session.
"""
from __future__ import annotations

from source_pull.connector import ParsedFact, RawResponse
from source_pull.connectors._base import EndpointConnector


class LabelHistoryConnector(EndpointConnector):
    endpoint = "labelHistory"
    source_system = "scm"
    carries: frozenset[str] = frozenset()
    record_key = "data"

    def records(self, raw: RawResponse) -> list[dict]:
        rows = [r for r in self._records(raw.body or {}) if isinstance(r, dict)]
        return sorted(rows, key=lambda r: (r.get("seq") is None, r.get("seq") or 0))

    def parse(self, raw: RawResponse) -> list[ParsedFact]:
        return []
