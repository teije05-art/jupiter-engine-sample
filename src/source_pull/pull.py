from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC

from psycopg.types.json import Jsonb

from source_pull.connector import ParsedFact, RawResponse
from source_pull.rate_limit import CEILING_CALLS, CEILING_SECONDS, CeilingExceeded

ONE_PROCESS_LOCK = 7244  # advisory lock namespace: one pull per tenant at a time
BACKOFF_SECONDS = (5.0, 15.0)
MAX_PAGE_SIZE = 1000

SOURCE_PRECEDENCE = (("material", "scm", 20), ("material", "scm_inspection", 10))


VALID_SKU_CODE = re.compile(r"[0-9]{8}")
NOT_A_SKU_CODE = "code is not a valid SKU code"


def is_sku_code(code: str | None) -> bool:
    return code is not None and VALID_SKU_CODE.fullmatch(code) is not None


class PullLocked(RuntimeError):
    """Another source pull for this tenant holds the lock."""


class StopPull(RuntimeError):
    """A stop condition for an unattended pull was met; a person looks before it resumes."""


STOP_STATUSES = (401, 403)
STOP_RETRY_AFTER_IN_A_ROW = 3  # products answered with Retry-After in a row
STOP_FAILED_PER_WINDOW = 2  # more than this many products with a failed call ...
STOP_WINDOW_CALLS = 100  # ... in any this many calls stops the run


@dataclass
class Counters:
    run_id: int
    asked: int = 0
    answered: int = 0
    empty: int = 0
    failed: int = 0
    written: int = 0  # answered products with at least one new statement
    unchanged: int = 0  # answered products with nothing new
    statements: int = 0  # new statements written
    not_asked: int = 0  # products never sent: their code is not a valid SKU code (not part of ``asked``)
    # A reply can be valid even when one field contains only a reference.
    set_aside: dict[str, int] = field(default_factory=dict)


def plan_sku_calls(*, products: int, feed_rows: int, page_size: int = MAX_PAGE_SIZE) -> tuple[str, int]:
    """Page the SKU feed only when that takes fewer calls than one call per product."""
    pages = math.ceil(feed_rows / page_size)
    return ("by_page", pages) if products > pages else ("by_code", products)


def _value(row, key: str, index: int = 0):
    return row[key] if isinstance(row, dict) else row[index]


@contextmanager
def _one_process(conn, tenant_id: int) -> Iterator[None]:
    if not _value(conn.execute("SELECT pg_try_advisory_lock(%s, %s) AS ok", (ONE_PROCESS_LOCK, tenant_id))
                  .fetchone(), "ok"):
        raise PullLocked(f"another source pull holds the lock for tenant {tenant_id}")
    try:
        yield
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s, %s)", (ONE_PROCESS_LOCK, tenant_id))


def ensure_source_precedence(conn, tenant_id: int) -> None:
    """Add the precedence rows the pull relies on for each field the tenant does not rank yet."""
    for field_key in dict.fromkeys(f for f, _, _ in SOURCE_PRECEDENCE):
        if conn.execute("SELECT 1 FROM fact_source_precedence WHERE tenant_id = %s AND field_key = %s",
                        (tenant_id, field_key)).fetchone():
            continue
        for _, source_system, rank in (row for row in SOURCE_PRECEDENCE if row[0] == field_key):
            conn.execute("INSERT INTO fact_source_precedence (tenant_id, field_key, source_system, rank) "
                         "VALUES (%s, %s, %s, %s)", (tenant_id, field_key, source_system, rank))


def _start_run(conn, tenant_id: int, connector, locator: str | None = None) -> int:
    conn.execute("SELECT set_config('jupiter.tenant_id', %s, false)", (str(tenant_id),))
    run_id = _value(conn.execute(
        "INSERT INTO source_ingestion_runs (tenant_id, source_system, source_name, source_locator, status) "
        "VALUES (%s, %s, %s, %s, 'running') RETURNING id",
        (tenant_id, connector.source_system, connector.endpoint, locator)).fetchone(), "id")
    conn.execute("SELECT fact_hold_run(%s)", (run_id,))
    return run_id


def _finish_run(conn, counters: Counters, error: BaseException | None) -> None:
    if error is None:
        conn.execute(
            "UPDATE source_ingestion_runs SET status = 'completed', rows_read = %s, written = %s, unchanged = %s, "
            "failed = %s, empty = %s, completed_at = now(), updated_at = now() WHERE id = %s",
            (counters.asked, counters.written, counters.unchanged, counters.failed, counters.empty,
             counters.run_id))
    else:
        conn.execute(
            "UPDATE source_ingestion_runs SET status = 'failed', failure_detail = %s, updated_at = now() "
            "WHERE id = %s", (f"{type(error).__name__}: {error}"[:2000], counters.run_id))
    conn.execute("SELECT fact_release_run(%s)", (counters.run_id,))


def _store_raw(conn, tenant_id: int, run_id: int, endpoint: str, raw: RawResponse, *,
               product_id: int | None = None, code: str | None = None, page: int | None = None) -> int:
    return _value(conn.execute(
        "INSERT INTO source_raw_responses (tenant_id, ingestion_run_id, endpoint, product_id, code, page, outcome, "
        "http_status, body, stripped_keys, called_at, error, retry_after) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, coalesce(%s, now()), %s, %s) RETURNING id",
        (tenant_id, run_id, endpoint, product_id, code, page, raw.outcome, raw.http_status,
         Jsonb(raw.body) if raw.body is not None else None, list(raw.stripped_keys or []), raw.called_at,
         raw.error, raw.retry_after)).fetchone(), "id")


def _queue(conn, tenant_id: int, run_id: int, endpoint: str, *, product_id=None, code=None, page=None,
           page_size=None) -> int:
    return _value(conn.execute(
        "INSERT INTO source_pull_queue (tenant_id, ingestion_run_id, endpoint, product_id, code, page, page_size) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (tenant_id, run_id, endpoint, product_id, code, page, page_size)).fetchone(), "id")


def _settle(conn, queue_id: int, status: str, attempts: int, error: str | None, raw_id: int | None) -> None:
    conn.execute(
        "UPDATE source_pull_queue SET status = %s, attempts = %s, last_error = %s, raw_response_id = %s, "
        "updated_at = now() WHERE id = %s", (status, attempts, error, raw_id, queue_id))


def _latest_status(conn, tenant_id: int, endpoint: str, product_id: int) -> str | None:
    row = conn.execute(
        "SELECT status FROM source_pull_queue WHERE tenant_id = %s AND endpoint = %s AND product_id = %s "
        "ORDER BY id DESC LIMIT 1", (tenant_id, endpoint, product_id)).fetchone()
    return _value(row, "status") if row else None


def ceiling_guard(conn) -> None:
    """Stop the run if the 60 s window ending at the latest call holds more than 10 calls.

    Counted on the raw responses' call times, across every endpoint, which is the measure the sample
    report gives. Checking the window that ends at each new call covers every window.
    """
    row = conn.execute(
        "SELECT count(*) AS n FROM source_raw_responses WHERE called_at > "
        "(SELECT max(called_at) FROM source_raw_responses) - make_interval(secs => %s)",
        (CEILING_SECONDS,)).fetchone()
    calls = _value(row, "n")
    if calls > CEILING_CALLS:
        raise CeilingExceeded(f"{calls} calls in {CEILING_SECONDS} s by request time; the ceiling is "
                              f"{CEILING_CALLS}")


def seed_limiter(conn, limiter) -> None:
    """Count the calls stored in the last 60 s, by request time, before this process makes its own."""
    rows = conn.execute(
        "SELECT extract(epoch FROM clock_timestamp() - called_at)::float8 AS age FROM source_raw_responses "
        "WHERE called_at > clock_timestamp() - make_interval(secs => %s)", (CEILING_SECONDS,)).fetchall()
    limiter.seed([_value(r, "age") for r in rows])


def stop_guard(tenant_id: int, since):
    def guard(conn) -> None:
        rows = conn.execute(
            "SELECT http_status, retry_after, outcome, endpoint, coalesce(product_id::text, code) AS product "
            "FROM source_raw_responses WHERE tenant_id = %s "
            "AND called_at >= %s ORDER BY id DESC LIMIT %s", (tenant_id, since, STOP_WINDOW_CALLS)).fetchall()
        if not rows:
            return
        status = _value(rows[0], "http_status", 0)
        if status in STOP_STATUSES:
            raise StopPull(f"HTTP {status}: the key or its access was refused")
        in_a_row: set = set()
        for row in rows:
            if _value(row, "retry_after", 1) is None:
                break
            in_a_row.add((_value(row, "endpoint", 3), _value(row, "product", 4)))
        if len(in_a_row) >= STOP_RETRY_AFTER_IN_A_ROW:
            raise StopPull(f"Retry-After answers in a row on {len(in_a_row)} products")
        failed = {(_value(r, "endpoint", 3), _value(r, "product", 4))
                  for r in rows if _value(r, "outcome", 2) == "failed"}
        if len(failed) > STOP_FAILED_PER_WINDOW:
            raise StopPull(f"{len(failed)} of the last {len(rows)} calls failed, counted by product")

    return guard


def _call(limiter, fetch, store, max_attempts: int, guard=None, conn=None) -> tuple[RawResponse, int, int]:
    """Up to ``max_attempts`` calls; returns the last response, its raw row id and the attempts made."""
    raw, raw_id = None, None
    for attempt in range(1, max_attempts + 1):
        limiter.acquire()
        try:
            raw = fetch()
        finally:
            limiter.complete()
        raw_id = store(raw)
        if guard is not None:
            guard(conn)
        if raw.outcome != "failed" or raw.http_status == 400:
            return raw, raw_id, attempt  # an answer, or a refusal that a retry would only repeat
        wait = getattr(raw, "retry_after", None)
        if wait:
            limiter.defer(wait)
        elif attempt < max_attempts:
            limiter.defer(BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)])
    return raw, raw_id, max_attempts


def _write_facts(conn, tenant_id: int, run_id: int, connector, product_id: int, raw_id: int, raw: RawResponse,
                 facts: Iterable[ParsedFact]) -> int:
    """The facts the endpoint carries, one statement per field per response. Returns new statements."""
    source_date = raw.called_at.astimezone(UTC).date() if raw.called_at else None
    seen: set[str] = set()
    written = 0
    for fact in facts:
        if fact.field not in connector.carries or fact.field in seen:
            continue  # not from this source; a second value from one response is not new evidence
        seen.add(fact.field)
        record = f"{connector.endpoint} response #{raw_id} {fact.path}".strip()
        outcome = _value(conn.execute(
            "SELECT outcome FROM fact_write_statement(p_tenant => %s, p_product => %s, p_field => %s, "
            "p_value => %s, p_kind => %s, p_state => 'stated', p_source_system => %s, p_source_name => %s, "
            "p_source_record => %s, p_source_date => %s, p_run => %s)",
            (tenant_id, product_id, fact.field, fact.value, fact.kind, connector.source_system,
             connector.endpoint, record, source_date, run_id)).fetchone(), "outcome", 0)
        written += outcome == "written"
    return written


def _count_set_aside(counters: Counters, connector, raw: RawResponse) -> None:
    for field_key, reason in getattr(connector, "set_aside", lambda raw: [])(raw):
        key = f"{field_key}: {reason}"
        counters.set_aside[key] = counters.set_aside.get(key, 0) + 1


def _count_answer(counters: Counters, new_statements: int) -> None:
    counters.answered += 1
    counters.statements += new_statements
    if new_statements:
        counters.written += 1
    else:
        counters.unchanged += 1


def run_pull(conn, *, tenant_id: int, connector, products: Iterable[tuple[int, str]], limiter,
             max_attempts: int = 3, resume: bool = False, guard=None, valid_code=None) -> Counters:
    """One call per product to ``connector`` (by product code). ``products`` holds (product id, code).

    With ``valid_code``, a product whose code fails it is never sent: its
    queue row is ``not_asked`` with the reason, and ``not_asked`` counts it."""
    with _one_process(conn, tenant_id):
        counters = Counters(run_id=_start_run(conn, tenant_id, connector))
        error = None
        try:
            for product_id, code in products:
                if valid_code is not None and not valid_code(code):
                    counters.not_asked += 1
                    _settle(conn, _queue(conn, tenant_id, counters.run_id, connector.endpoint, product_id=product_id,
                                         code=code), "not_asked", 0, NOT_A_SKU_CODE, None)
                    continue
                if resume and _latest_status(conn, tenant_id, connector.endpoint, product_id) in ("answered",
                                                                                                  "empty"):
                    continue
                counters.asked += 1
                queue_id = _queue(conn, tenant_id, counters.run_id, connector.endpoint, product_id=product_id,
                                  code=code)
                raw, raw_id, attempts = _call(
                    limiter, lambda c=code: connector.fetch_for_product(c),
                    lambda r, p=product_id, c=code: _store_raw(conn, tenant_id, counters.run_id, connector.endpoint,
                                                               r, product_id=p, code=c),
                    max_attempts, guard, conn)
                with conn.transaction():
                    if raw.outcome == "answered":
                        facts = [f for f in connector.parse(raw) if f.code in (None, code)]
                        _count_set_aside(counters, connector, raw)
                        _count_answer(counters, _write_facts(conn, tenant_id, counters.run_id, connector,
                                                             product_id, raw_id, raw, facts))
                    elif raw.outcome == "empty":
                        counters.empty += 1
                    else:
                        counters.failed += 1
                    _settle(conn, queue_id, raw.outcome, attempts,
                            raw.error if raw.outcome == "failed" else None, raw_id)
        except BaseException as exc:
            error = exc
            raise
        finally:
            _finish_run(conn, counters, error)
    return counters


def _keep_ours(raw: RawResponse, page: int, ours: set[str]) -> RawResponse:
    """A feed page as kept: the tenant's rows in their positions, every other row discarded (an empty
    object holds its place so paths still point at their rows), plus the page number and counts."""
    body = raw.body
    # An error can echo an entire catalogue in either the body or a free-text message.
    if raw.outcome != "answered":
        reason = "feed request failed" if raw.error and raw.error.startswith("success: false") else raw.error
        return replace(raw, body=None, error=reason)
    pagination = body.get("pagination")
    if not isinstance(pagination, dict) or not isinstance(pagination.get("hasNext"), bool):
        return replace(raw, outcome="failed", body=None, error="unexpected pagination")
    rows = body["data"]
    kept = [row if isinstance(row, dict) and str(row.get("productCode") or "").strip() in ours else {} for row in rows]
    return replace(raw, body={"pagination": {"hasNext": pagination["hasNext"]}, "data": kept, "page": page, "rows_on_page": len(rows),
                              "rows_kept": sum(1 for row in kept if row)})


def _resume_page(conn, tenant_id: int, endpoint: str, page_size: int) -> int:
    row = conn.execute(
        "SELECT page, page_size, status FROM source_pull_queue WHERE tenant_id = %s AND endpoint = %s "
        "AND page IS NOT NULL ORDER BY id DESC LIMIT 1", (tenant_id, endpoint)).fetchone()
    if row and _value(row, "status", 2) == "failed" and _value(row, "page_size", 1) == page_size:
        return _value(row, "page")
    return 1


def run_feed_pull(conn, *, tenant_id: int, connector, products: Iterable[tuple[int, str]], limiter,
                  page_size: int = MAX_PAGE_SIZE, max_attempts: int = 3, resume: bool = False,
                  guard=None) -> Counters:
    """The SKU feed page by page (``PAGE``, ``PAGE_SIZE``, ``pagination.hasNext``).

    Only the tenant's products are stored. A product found on a page is answered; one absent from the
    whole feed is empty; when a page fails for good, the products not yet seen are failed and a resumed
    run starts at that page.
    """
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        raise ValueError(f"PAGE_SIZE is 1 to {MAX_PAGE_SIZE}")
    with _one_process(conn, tenant_id):
        counters = Counters(run_id=_start_run(conn, tenant_id, connector))
        error = None
        try:
            products_list = list(products)
            wanted: dict[str, tuple[int, int]] = {}
            for product_id, code in products_list:
                if resume and _latest_status(conn, tenant_id, connector.endpoint, product_id) in ("answered",
                                                                                                  "empty"):
                    continue
                wanted[code] = (product_id, _queue(conn, tenant_id, counters.run_id, connector.endpoint,
                                                   product_id=product_id, code=code))
            counters.asked = len(wanted)
            ours = {code for _, code in products_list}
            page = _resume_page(conn, tenant_id, connector.endpoint, page_size) if resume else 1
            unseen = dict(wanted)
            while unseen:
                page_queue = _queue(conn, tenant_id, counters.run_id, connector.endpoint, page=page,
                                    page_size=page_size)
                raw, raw_id, attempts = _call(
                    limiter, lambda p=page: _keep_ours(connector.fetch_page(p, page_size), p, ours),
                    lambda r, p=page: _store_raw(conn, tenant_id, counters.run_id, connector.endpoint, r, page=p),
                    max_attempts, guard, conn)
                _settle(conn, page_queue, raw.outcome, attempts, raw.error if raw.outcome == "failed" else None,
                        raw_id)
                if raw.outcome == "failed":
                    with conn.transaction():
                        for product_id, queue_id in unseen.values():
                            counters.failed += 1
                            _settle(conn, queue_id, "failed", 0, f"feed page {page} failed", raw_id)
                    unseen.clear()
                    break
                if raw.outcome == "answered":
                    facts_by_code: dict[str, list[ParsedFact]] = {}
                    for fact in connector.parse(raw):
                        facts_by_code.setdefault(fact.code, []).append(fact)
                    for code in connector.codes(raw):
                        if code not in unseen:
                            continue
                        product_id, queue_id = unseen.pop(code)
                        with conn.transaction():
                            _count_answer(counters, _write_facts(conn, tenant_id, counters.run_id, connector,
                                                                 product_id, raw_id, raw,
                                                                 facts_by_code.get(code, [])))
                            _settle(conn, queue_id, "answered", 1, None, raw_id)
                has_next = raw.outcome == "answered" and bool(
                    ((raw.body or {}).get("pagination") or {}).get("hasNext"))
                if not has_next:
                    break
                page += 1
            with conn.transaction():
                for product_id, queue_id in unseen.values():
                    counters.empty += 1
                    _settle(conn, queue_id, "empty", 0, None, None)
        except BaseException as exc:
            error = exc
            raise
        finally:
            _finish_run(conn, counters, error)
    return counters
