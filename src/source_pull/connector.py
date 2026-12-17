"""What every endpoint connector returns: the raw response, and the facts parsed from it."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class RawResponse:


    outcome: str
    http_status: int | None
    body: Any
    called_at: datetime | None
    error: str | None
    retry_after: float | None = None
    stripped_keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ParsedFact:
    """One store field read from a response, with the JSON path it came from (its provenance).

    ``code`` is the product code of the row it was read from, when a response can hold several.
    """

    field: str
    value: str
    kind: str = "value"
    path: str = ""
    code: str | None = None


class Connector(Protocol):
    endpoint: str
    source_system: str
    carries: frozenset[str]

    def fetch_for_product(self, code: str) -> RawResponse: ...

    def parse(self, raw: RawResponse) -> list[ParsedFact]: ...
