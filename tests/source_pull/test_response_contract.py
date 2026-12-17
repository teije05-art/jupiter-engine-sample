"""An empty reply is evidence. A failed request is not."""
from datetime import UTC, datetime, timedelta

import pytest
from fact_store_helpers import display
from fakes import FakeClock, RecordingTransport, code, sku_page, sku_row
from test_connectors import KEY, URLS, _connector
from test_feed_and_limits import _limiter

from source_pull.pull import StopPull, ceiling_guard, is_sku_code, run_pull, seed_limiter, stop_guard
from source_pull.rate_limit import CeilingExceeded


@pytest.mark.parametrize("endpoint", sorted(URLS))
@pytest.mark.parametrize("rows", [None, [], False, {}, 0, "rows", [None], ["text"]])
def test_record_list_contract(endpoint, rows):
    key = "items" if endpoint == "inspectionRecords" else "data"
    connector = _connector(endpoint, RecordingTransport([(200, {}, {key: rows})]))
    raw = connector.fetch(code(70))
    want = ("empty", None) if rows is None or rows == [] else ("failed", "unexpected response structure")
    assert (raw.outcome, raw.error) == want


@pytest.mark.parametrize("endpoint", sorted(URLS))
def test_missing_record_list_is_a_failure(endpoint):
    raw = _connector(endpoint, RecordingTransport([(200, {}, {"error": "broken"})])).fetch(code(70))
    assert (raw.outcome, raw.http_status, raw.body) == ("failed", 200, {"error": "broken"})


@pytest.mark.parametrize("reply", [
    {"success": False, "data": [{"listPrice": 15, "inventory": 12}]},
    {"success": "false", "message": "rate limit", "extra": [{"averageSales": 9}]},
    {"data": {"salePrice": 10, "listPrice": 15}},
])
def test_even_failure_records_lose_prices_and_credentials(session, make_tenant, make_product, reply):
    tenant, product = make_tenant(), make_product()
    reply["detail"] = {"echo": KEY, "inventory": 50}
    connector = _connector("productFeed", RecordingTransport([(200, {}, reply)]))
    with session(tenant) as conn:
        counts = run_pull(conn, tenant_id=tenant, connector=connector, products=[(product, code(3))],
                          limiter=_limiter(FakeClock()), max_attempts=1)
        assert counts.failed == 1
        row = conn.execute("SELECT body, error FROM source_raw_responses WHERE product_id=%s", (product,)).fetchone()
        assert row["body"] is None
        assert not any(key in str(row) for key in (KEY, "salePrice", "listPrice", "inventory", "averageSales"))
        assert not display(conn, product)


def test_an_unrelated_code_cannot_supply_a_fact(session, make_tenant, make_product):
    tenant, product = make_tenant(), make_product()
    transport = RecordingTransport([(200, {}, sku_page([sku_row(code(2), material="Steel")]))])
    with session(tenant) as conn:
        counts = run_pull(conn, tenant_id=tenant, connector=_connector("productFeed", transport),
                          products=[(product, code(1)), (make_product(), "draft")], max_attempts=1,
                          limiter=_limiter(FakeClock()), valid_code=is_sku_code)
        assert (len(transport.requests), counts.not_asked, counts.written, counts.failed) == (1, 1, 0, 1)
        assert not conn.execute("SELECT body FROM source_raw_responses WHERE body IS NOT NULL").fetchall()
        assert not display(conn, product)


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_stops_further_calls(session, make_tenant, make_product, status):
    tenant = make_tenant()
    transport = RecordingTransport([(status, {}, "")])
    with session(tenant) as conn, pytest.raises(StopPull, match=str(status)):
        run_pull(conn, tenant_id=tenant, connector=_connector("productFeed", transport),
                 products=[(make_product(), code(i)) for i in range(2)], limiter=_limiter(FakeClock()),
                 guard=stop_guard(tenant, datetime.now(UTC) - timedelta(minutes=1)))
    assert len(transport.requests) == 1


def test_a_second_process_observes_the_rate_limit(session, make_tenant):
    tenant, clock = make_tenant(), FakeClock()
    with session(tenant) as conn:
        run = conn.execute("INSERT INTO source_ingestion_runs (tenant_id, source_system, source_name) "
                           "VALUES (%s, 'scm', 'productFeed') RETURNING id", (tenant,)).fetchone()["id"]
        call = ("INSERT INTO source_raw_responses (tenant_id, ingestion_run_id, endpoint, code, outcome, called_at) "
                "VALUES (%s, %s, 'productFeed', %s, 'answered', now())")
        for i in range(10):
            conn.execute(call, (tenant, run, code(i)))
        ceiling_guard(conn)
        limiter = _limiter(clock)
        seed_limiter(conn, limiter)
        start = clock.time()
        limiter.acquire()
        assert clock.time() - start > 55
        conn.execute(call, (tenant, run, code(11)))
        with pytest.raises(CeilingExceeded):
            ceiling_guard(conn)


@pytest.mark.parametrize("response", [
    {"success": False, "data": [sku_row(code(2))], "message": code(2)},
    {"data": [sku_row(code(2))], "pagination": {"hasNext": "false"}},
    {"data": [sku_row(code(2))]},
    {"data": {"productCode": code(2)}},
])
def test_a_failed_page_cannot_store_other_products(session, make_tenant, make_product, response):
    from source_pull.pull import run_feed_pull

    tenant = make_tenant()
    connector = _connector("productFeed", RecordingTransport([(200, {}, response)]))
    with session(tenant) as conn:
        counts = run_feed_pull(conn, tenant_id=tenant, connector=connector, products=[(make_product(), code(1))],
                               limiter=_limiter(FakeClock()), max_attempts=1)
        assert counts.failed == 1
        stored, = conn.execute("SELECT body, error FROM source_raw_responses").fetchall()
        assert stored["body"] is None and code(2) not in stored["error"]
        assert not conn.execute("SELECT * FROM product_source_statements").fetchall()


@pytest.mark.parametrize("endpoint", sorted(URLS))
@pytest.mark.parametrize("successful", [True, False])
def test_wrong_product_never_enters_history(session, make_tenant, make_product, endpoint, successful):
    tenant, product = make_tenant(), make_product()
    key = "items" if endpoint == "inspectionRecords" else "data"
    body = {"success": successful, "message": code(2), key: [{"productCode": code(2)}]}
    connector = _connector(endpoint, RecordingTransport([(200, {}, body)]))
    with session(tenant) as conn:
        counts = run_pull(conn, tenant_id=tenant, connector=connector, products=[(product, code(1))],
                          limiter=_limiter(FakeClock()), max_attempts=1)
        assert counts.failed == 1
        response, = conn.execute("SELECT body, error FROM source_raw_responses").fetchall()
        assert response["body"] is None and code(2) not in response["error"]
        assert not display(conn, product)
