from __future__ import annotations

import pytest
from fakes import FakeClock, RecordingTransport, inspection_body, sku_page, sku_row
from test_connectors import KEY, URLS


def _limiter(clock):
    from source_pull.rate_limit import RateLimiter

    return RateLimiter(max_calls=10, per_seconds=60, clock=clock.time, sleep=clock.sleep)


def _sku_feed(answers, clock):
    from source_pull.connectors.product_feed import SkuListConnector

    transport = RecordingTransport(answers, clock=clock)
    return SkuListConnector(base_url=URLS["productFeed"], api_key=KEY, transport=transport), transport


def _inspection(answers, clock):
    from source_pull.connectors.inspection_records import InspectionConnector

    transport = RecordingTransport(answers, clock=clock)
    return InspectionConnector(base_url=URLS["inspectionRecords"], api_key=KEY, transport=transport), transport


# --- the limiter ---------------------------------------------------------------------------------

def test_the_limiter_is_pinned_at_ten_calls_a_minute():
    from source_pull.rate_limit import RateLimiter

    default = RateLimiter()
    assert (default.max_calls, default.per_seconds) == (10, 60)
    for too_fast in ({"max_calls": 20, "per_seconds": 50}, {"max_calls": 11, "per_seconds": 60},
                     {"max_calls": 10, "per_seconds": 59}):
        with pytest.raises(ValueError):
            RateLimiter(**too_fast)


def test_retry_after_holds_the_next_call_until_it_has_passed():
    clock = FakeClock()
    limiter = _limiter(clock)
    limiter.acquire()
    limiter.defer(30)
    limiter.acquire()
    assert clock.now >= 30


@pytest.mark.parametrize("refusal", [
    (429, {"Retry-After": "30"}, ""),
    (200, {}, {"success": False, "message": "Rate limit exceeded", "retry_after": 30}),
], ids=["http-429", "rate-limit-in-body"])
def test_a_refused_call_waits_for_retry_after_then_succeeds(session, make_tenant, make_product, refusal):
    from source_pull.pull import run_pull

    clock = FakeClock()
    connector, transport = _inspection([refusal, (200, {}, inspection_body("SP-R"))], clock)
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        counters = run_pull(conn, tenant_id=tenant, connector=connector, products=[(product, "SP-R")],
                            limiter=_limiter(clock), max_attempts=3)
    first, second = transport.requests
    assert second["at"] - first["at"] >= 30
    assert (counters.answered, counters.empty, counters.failed) == (1, 0, 0)


def test_one_limiter_is_shared_by_all_three_endpoints(session, make_tenant, make_product):
    from source_pull.connectors.label_history import LabelHistoryConnector
    from source_pull.pull import run_pull

    clock = FakeClock()
    limiter = _limiter(clock)
    tenant = make_tenant()
    products = [(make_product(), f"SP-S{i}") for i in range(6)]
    sku, sku_t = _sku_feed([(200, {}, sku_page([sku_row(sku)])) for _, sku in products], clock)
    inspection, inspection_t = _inspection([(200, {}, inspection_body(sku)) for _, sku in products], clock)
    history_t = RecordingTransport([(200, {}, {"success": True, "data": []})], clock=clock)
    history = LabelHistoryConnector(base_url=URLS["labelHistory"], api_key=KEY, transport=history_t)
    with session(tenant) as conn:
        for connector in (sku, inspection, history):
            run_pull(conn, tenant_id=tenant, connector=connector, products=products, limiter=limiter)
    stamps = sorted(r["at"] for t in (sku_t, inspection_t, history_t) for r in t.requests)
    assert len(stamps) == 18
    for i, start in enumerate(stamps):
        assert sum(1 for t in stamps[i:] if t < start + 60) <= 10


# --- the SKU feed ----------------------------------------------------------------------------------

def test_the_feed_is_read_page_by_page_and_only_the_tenants_products_are_stored(session, make_tenant,
                                                                              make_product):
    from source_pull.pull import run_feed_pull

    clock = FakeClock()
    pages = [
        (200, {}, sku_page([sku_row("SP-F1", material="Invented Felt"), sku_row("SP-OTHER")], page=1,
                           page_size=2, total=5, has_next=True)),
        (200, {}, sku_page([sku_row("SP-OTHER-2"), sku_row("SP-F2", material="Invented Glass")], page=2,
                           page_size=2, total=5, has_next=True)),
        (200, {}, sku_page([sku_row("SP-OTHER-3")], page=3, page_size=2, total=5, has_next=False)),
    ]
    connector, transport = _sku_feed(pages, clock)
    tenant = make_tenant()
    found_1, found_2, absent = make_product(), make_product(), make_product()
    products = [(found_1, "SP-F1"), (found_2, "SP-F2"), (absent, "SP-ABSENT")]
    with session(tenant) as conn:
        counters = run_feed_pull(conn, tenant_id=tenant, connector=connector, products=products,
                                 limiter=_limiter(clock), page_size=2)
        raws = conn.execute("SELECT id, product_id, page, body, stripped_keys FROM source_raw_responses "
                            "WHERE ingestion_run_id = %s ORDER BY page", (counters.run_id,)).fetchall()
        statements = conn.execute(
            "SELECT product_id, value, source_record FROM product_source_statements "
            "WHERE ingestion_run_id = %s AND field_key = 'material' ORDER BY product_id",
            (counters.run_id,)).fetchall()
        stored_for = {r["product_id"] for r in conn.execute(
            "SELECT DISTINCT product_id FROM product_source_statements WHERE ingestion_run_id = %s",
            (counters.run_id,))}
    assert [r["params"]["PAGE"] for r in transport.requests] in ([1, 2, 3], ["1", "2", "3"])
    assert [r["page"] for r in raws] == [1, 2, 3]
    assert all(r["product_id"] is None for r in raws)
    assert all("listPrice" not in row for r in raws for row in r["body"]["data"])
    assert raws[0]["stripped_keys"] == ["averageSales", "inventory", "listPrice"]
    assert [(s["product_id"], s["value"]) for s in statements] == [(found_1, "Invented Felt"),
                                                                    (found_2, "Invented Glass")]
    assert statements[1]["source_record"] == (
        f"productFeed response #{raws[1]['id']} data[1].productInfo.mainMaterial")
    assert stored_for == {found_1, found_2}  # rows of other products are never stored as facts
    assert counters.asked == counters.answered + counters.empty + counters.failed == 3
    assert (counters.answered, counters.empty, counters.failed) == (2, 1, 0)


def test_a_page_that_keeps_failing_counts_unseen_products_as_failed_and_the_next_run_resumes_there(
        session, make_tenant, make_product):
    from source_pull.pull import run_feed_pull

    clock = FakeClock()
    page_1 = (200, {}, sku_page([sku_row("SP-P1")], page=1, page_size=1, total=2, has_next=True))
    page_2 = (200, {}, sku_page([sku_row("SP-P2")], page=2, page_size=1, total=2, has_next=False))
    failing, _ = _sku_feed([page_1] + [(503, {}, "")] * 3, clock)
    tenant = make_tenant()
    seen, unseen = make_product(), make_product()
    products = [(seen, "SP-P1"), (unseen, "SP-P2")]
    with session(tenant) as conn:
        first = run_feed_pull(conn, tenant_id=tenant, connector=failing, products=products,
                              limiter=_limiter(clock), page_size=1, max_attempts=3)
        resumed_connector, resumed = _sku_feed([page_2], clock)
        second = run_feed_pull(conn, tenant_id=tenant, connector=resumed_connector, products=products,
                               limiter=_limiter(clock), page_size=1, max_attempts=3, resume=True)
    assert (first.answered, first.empty, first.failed) == (1, 0, 1)  # failed, never empty
    assert str(resumed.requests[0]["params"]["PAGE"]) == "2"
    assert (second.answered, second.empty, second.failed) == (1, 0, 0)


@pytest.mark.parametrize(("products", "plan"), [(40, ("by_code", 40)), (50, ("by_code", 50)), (300, ("by_page", 50))])
def test_the_sku_master_is_paged_only_when_that_takes_fewer_calls(products, plan):
    from source_pull.pull import plan_sku_calls

    assert plan_sku_calls(products=products, feed_rows=50_000, page_size=1000) == plan
