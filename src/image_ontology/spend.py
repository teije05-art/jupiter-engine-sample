"""Spend guard: stop before estimated spend passes the limit."""
from __future__ import annotations

import threading

from .reader import AbortRun


class SpendLimitReached(AbortRun):
    pass


class SpendGuard:
    """``prices`` maps a model name to (US$ per M input tokens, US$ per M output tokens)."""

    def __init__(self, limit_usd: float, prices: dict[str, tuple[float, float]]):
        self.limit_usd = limit_usd
        self.prices = prices
        self.spent_usd = 0.0
        self.calls = 0
        self._lock = threading.Lock()

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price_in, price_out = self.prices[model]
        return (input_tokens * price_in + output_tokens * price_out) / 1_000_000

    def check(self, model: str, *, input_tokens: int, output_tokens: int) -> None:
        """Raise before a call whose estimate would take spend above the limit."""
        estimate = self.cost(model, input_tokens, output_tokens)
        with self._lock:
            if self.spent_usd + estimate > self.limit_usd:
                raise SpendLimitReached(
                    f"spent US${self.spent_usd:.2f}; next call estimated US${estimate:.4f}; limit US${self.limit_usd:.2f}")

    def seed(self, file_by_model: dict[str, float], stored_by_model: dict[str, float]) -> None:
        models = set(file_by_model) | set(stored_by_model)
        with self._lock:
            self.spent_usd = sum(max(file_by_model.get(m, 0.0), stored_by_model.get(m, 0.0)) for m in models)

    def record(self, model: str, *, input_tokens: int, output_tokens: int) -> float:
        cost = self.cost(model, input_tokens, output_tokens)
        with self._lock:
            self.spent_usd += cost
            self.calls += 1
        return cost


def stored_run_spend(conn, *, tenant: int, run_key: str, prices: dict[str, tuple[float, float]]) -> dict[str, float]:
    """US$ per model priced from the tokens of the run's stored reads."""
    rows = conn.execute(
        "SELECT r.model_name, coalesce(sum(r.input_tokens), 0) AS i, coalesce(sum(r.output_tokens), 0) AS o"
        " FROM image_reads r JOIN image_scan_runs s ON s.id = r.run_id"
        " WHERE s.tenant_id = %s AND s.run_key = %s GROUP BY r.model_name", (tenant, run_key)).fetchall()
    out = {}
    for row in rows:
        price_in, price_out = prices[row["model_name"]]
        out[row["model_name"]] = (row["i"] * price_in + row["o"] * price_out) / 1_000_000
    return out
