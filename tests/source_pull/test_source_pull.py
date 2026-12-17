from __future__ import annotations

import pytest
from fact_store_helpers import display, record_statement
from fakes import FakeClock, ScriptedConnector


def _pull(conn, tenant, connector, products, **kwargs):
    from source_pull.pull import run_pull
    from source_pull.rate_limit import RateLimiter

    clock = FakeClock()
    limiter = RateLimiter(max_calls=10, per_seconds=60, clock=clock.time, sleep=clock.sleep)
    return run_pull(conn, tenant_id=tenant, connector=connector, products=products, limiter=limiter, **kwargs)


@pytest.fixture
def product(make_product):
    return make_product()


# --- raw response, empty, failed ----------------------------------------------

def test_the_raw_response_is_kept_beside_the_parsed_values(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(
        script={"SP-1": [("answered", {"productInfo": {"mainMaterial": "Felt"}})]},
        facts=lambda body: [("material", body["productInfo"]["mainMaterial"], "value",
                             "data[0].productInfo.mainMaterial")])
    with session(tenant) as conn:
        _pull(conn, tenant, connector, [(product, "SP-1")])
        raw = conn.execute("SELECT * FROM source_raw_responses WHERE product_id = %s", (product,)).fetchone()
        statement = conn.execute(
            "SELECT source_system, source_name, source_record, source_date FROM product_source_statements "
            "WHERE product_id = %s AND field_key = 'material'", (product,)).fetchone()
    assert (raw["endpoint"], raw["outcome"], raw["http_status"], raw["body"]) == (
        "productFeed", "answered", 200, {"productInfo": {"mainMaterial": "Felt"}})
    assert (statement["source_system"], statement["source_name"]) == ("scm", "productFeed")
    # Provenance is the exact endpoint, response and field.
    assert statement["source_record"] == f"productFeed response #{raw['id']} data[0].productInfo.mainMaterial"
    assert str(statement["source_date"]) == "2030-03-01"


def test_an_empty_answer_is_no_record_not_a_negative_and_not_an_error(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(script={"SP-2": [("empty", None)]})
    with session(tenant) as conn:
        counters = _pull(conn, tenant, connector, [(product, "SP-2")])
        raw = conn.execute("SELECT outcome FROM source_raw_responses WHERE product_id = %s", (product,)).fetchone()
        statements = conn.execute("SELECT count(*) AS n FROM product_source_statements WHERE product_id = %s",
                                  (product,)).fetchone()["n"]
        item = conn.execute("SELECT status FROM source_pull_queue WHERE product_id = %s", (product,)).fetchone()
    assert raw["outcome"] == "empty"
    assert statements == 0  # no "unknown", no "none": the source simply has no record
    assert item["status"] == "empty"
    assert (counters.answered, counters.empty, counters.failed) == (0, 1, 0)


def test_a_failed_call_is_retried_then_recorded_as_failed_never_as_empty(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(script={"SP-3": [("failed", "503 from source")] * 3})
    with session(tenant) as conn:
        counters = _pull(conn, tenant, connector, [(product, "SP-3")], max_attempts=3)
        raws = conn.execute("SELECT outcome FROM source_raw_responses WHERE product_id = %s ORDER BY id",
                            (product,)).fetchall()
        item = conn.execute("SELECT status, attempts, last_error FROM source_pull_queue WHERE product_id = %s",
                            (product,)).fetchone()
        statements = conn.execute("SELECT count(*) AS n FROM product_source_statements WHERE product_id = %s",
                                  (product,)).fetchone()["n"]
    assert connector.calls == ["SP-3"] * 3
    assert [r["outcome"] for r in raws] == ["failed"] * 3
    assert (item["status"], item["attempts"], item["last_error"]) == ("failed", 3, "503 from source")
    assert statements == 0
    assert (counters.answered, counters.empty, counters.failed) == (0, 0, 1)


def test_a_failed_item_is_taken_up_again_by_the_next_run(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(script={"SP-4": [("failed", "timeout")] * 3 + [("answered", {"material": "Felt"})]})
    with session(tenant) as conn:
        _pull(conn, tenant, connector, [(product, "SP-4")], max_attempts=3)
        _pull(conn, tenant, connector, [(product, "SP-4")], max_attempts=3, resume=True)
        item = conn.execute("SELECT status FROM source_pull_queue WHERE product_id = %s ORDER BY id DESC LIMIT 1",
                            (product,)).fetchone()
        shown = display(conn, product, "material")
    assert item["status"] == "answered"
    assert shown["value"] == "Felt"


# --- what a source states, and what it does not ---------------------------------------------

def test_a_field_the_source_does_not_carry_is_never_written(session, make_tenant, product):
    """The vendor rule at the pull level: even a reader that returns a manufacturer from a vendor
    field writes nothing for it, because the API does not carry manufacturer."""
    tenant = make_tenant()
    connector = ScriptedConnector(source_system="scm_inspection", endpoint="inspectionRecords",
                                  carries=("scm_inspection_act", "intended_age"),
                                  script={"SP-5": [("answered", {"manufacturer": "Invented Vendor Co",
                                                                 "intended_age": "8+"})]})
    with session(tenant) as conn:
        _pull(conn, tenant, connector, [(product, "SP-5")])
        fields = {r["field_key"] for r in conn.execute(
            "SELECT field_key FROM product_source_statements WHERE product_id = %s", (product,)).fetchall()}
    assert fields == {"intended_age"}


# --- SCM's Act is an operational record ----------------------------------------------------

def test_scm_act_is_a_stated_fact_and_never_changes_jupiters_act_decision(admin, session, make_tenant, product):
    tenant = make_tenant()
    before = admin.execute(
        "SELECT (SELECT count(*) FROM product_acts WHERE product_id = %s) AS acts, "
        "(SELECT count(*) FROM ai_decision_acts) AS decisions", (product,)).fetchone()
    connector = ScriptedConnector(source_system="scm_inspection", endpoint="inspectionRecords",
                                  carries=("scm_inspection_act",),
                                  script={"SP-7": [("answered", {"scm_inspection_act": "어린이제품"})]})
    with session(tenant) as conn:
        _pull(conn, tenant, connector, [(product, "SP-7")])
        shown = display(conn, product, "scm_inspection_act")
    after = admin.execute(
        "SELECT (SELECT count(*) FROM product_acts WHERE product_id = %s) AS acts, "
        "(SELECT count(*) FROM ai_decision_acts) AS decisions", (product,)).fetchone()
    assert (shown["value"], shown["source_label"]) == ("어린이제품", "SCM")
    assert after == before


def _material_from(source_system, endpoint, value):
    return ScriptedConnector(source_system=source_system, endpoint=endpoint, carries=("material",),
                             script={"SP-8": [("answered", {"material": value})] * 2})


def test_two_endpoints_that_disagree_are_both_kept_and_never_resolved_by_run_order(session, make_tenant,
                                                                                    product):
    """productFeed.mainMaterial and the inspection texture are separate statements. Without a
    precedence row for the tenant the store shows a conflict, whichever endpoint ran last; a rerun of
    both writes nothing new."""
    tenant = make_tenant()
    sku = _material_from("scm", "productFeed", "Invented Plastic")
    inspection = _material_from("scm_inspection", "inspectionRecords", "Invented Resin")
    with session(tenant) as conn:
        _pull(conn, tenant, sku, [(product, "SP-8")])
        _pull(conn, tenant, inspection, [(product, "SP-8")])
        first = display(conn, product, "material")
        versions = conn.execute("SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s",
                                (product,)).fetchone()["n"]
        _pull(conn, tenant, inspection, [(product, "SP-8")])
        _pull(conn, tenant, sku, [(product, "SP-8")])
        second = display(conn, product, "material")
        versions_after = conn.execute("SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s",
                                      (product,)).fetchone()["n"]
        systems = sorted(r["source_system"] for r in conn.execute(
            "SELECT DISTINCT source_system FROM product_source_statements WHERE product_id = %s", (product,)))
    assert systems == ["scm", "scm_inspection"]
    assert first["value_kind"] == second["value_kind"] == "conflicting"
    assert first["source_label"] == "SCM"
    assert versions_after == versions


def test_a_precedence_row_decides_between_the_two_endpoints(session, precedence, make_tenant, product):
    tenant = make_tenant()
    precedence(tenant, "material", "scm", 20)
    precedence(tenant, "material", "scm_inspection", 10)
    with session(tenant) as conn:
        _pull(conn, tenant, _material_from("scm_inspection", "inspectionRecords", "Invented Resin"),
              [(product, "SP-8")])
        _pull(conn, tenant, _material_from("scm", "productFeed", "Invented Plastic"), [(product, "SP-8")])
        shown = display(conn, product, "material")
    assert (shown["value"], shown["source_label"]) == ("Invented Plastic", "SCM")


def test_no_connector_records_a_value_as_erp(session, make_tenant, product):
    """The ERP New Product Guide material arrives through productFeed. It is recorded once, as the
    endpoint that returned it, and never a second time as separate ERP evidence."""
    tenant = make_tenant()
    with session(tenant) as conn:
        _pull(conn, tenant, _material_from("scm", "productFeed", "Invented Plastic"), [(product, "SP-8")])
        rows = conn.execute("SELECT source_system FROM product_source_statements WHERE product_id = %s",
                            (product,)).fetchall()
    assert [r["source_system"] for r in rows] == ["scm"]


# --- reruns ----------------------------------------------------------------------------------

def test_a_second_pull_with_an_unchanged_value_writes_nothing_new(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(script={"SP-9": [("answered", {"material": "Felt"})] * 2})
    with session(tenant) as conn:
        _pull(conn, tenant, connector, [(product, "SP-9")])
        before = conn.execute("SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s",
                              (product,)).fetchone()["n"]
        counters = _pull(conn, tenant, connector, [(product, "SP-9")])
        after = conn.execute("SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s",
                             (product,)).fetchone()["n"]
    assert after == before
    assert (counters.written, counters.unchanged) == (0, 1)


def test_a_changed_value_adds_a_version_and_keeps_the_old_one(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(script={"SP-10": [("answered", {"material": "PP"}),
                                                    ("answered", {"material": "ABS"})]})
    with session(tenant) as conn:
        _pull(conn, tenant, connector, [(product, "SP-10")])
        _pull(conn, tenant, connector, [(product, "SP-10")])
        values = [r["value"] for r in conn.execute(
            "SELECT value FROM product_value_versions WHERE product_id = %s ORDER BY version", (product,)).fetchall()]
        shown = display(conn, product, "material")
    assert values == ["PP", "ABS"]
    assert shown["value"] == "ABS"


def test_a_pull_never_overwrites_a_reviewer_confirmed_value(session, make_tenant, product):
    tenant = make_tenant()
    connector = ScriptedConnector(script={"SP-11": [("answered", {"material": "PP"})]})
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="material", value="Polyester",
                         state="confirmed", source_system="reviewer", source_name="Reviewer")
        _pull(conn, tenant, connector, [(product, "SP-11")])
        shown = display(conn, product, "material")
        stored = conn.execute("SELECT count(*) AS n FROM product_source_statements WHERE product_id = %s "
                              "AND source_system = 'scm'", (product,)).fetchone()["n"]
    assert shown["value"] == "Polyester"
    assert stored == 1  # the pulled value is kept as history, not shown


# --- rate and counters -----------------------------------------------------------------------

def test_the_rate_limiter_never_exceeds_its_ceiling():
    from source_pull.rate_limit import RateLimiter

    clock = FakeClock()
    limiter = RateLimiter(max_calls=10, per_seconds=60, clock=clock.time, sleep=clock.sleep)
    stamps = []
    for _ in range(35):
        limiter.acquire()
        stamps.append(clock.now)
    for i, start in enumerate(stamps):
        assert sum(1 for t in stamps[i:] if t < start + 60) <= 10
    assert stamps[-1] <= 60 * 3 + 1  # and it does not wait longer than it must


def test_counters_reconcile_and_are_stored_on_the_run(session, make_tenant, make_product):
    tenant = make_tenant()
    products = [(make_product(), f"SP-2{i}") for i in range(5)]
    script = {
        "SP-20": [("answered", {"material": "Felt"})],
        "SP-21": [("answered", {"material": "Glass"})],
        "SP-22": [("empty", None)],
        "SP-23": [("failed", "503")] * 3,
        "SP-24": [("failed", "timeout"), ("answered", {"material": "Steel"})],
    }
    with session(tenant) as conn:
        counters = _pull(conn, tenant, ScriptedConnector(script=script), products, max_attempts=3)
        run = conn.execute("SELECT * FROM source_ingestion_runs WHERE id = %s", (counters.run_id,)).fetchone()
    assert counters.asked == counters.answered + counters.empty + counters.failed == 5
    assert (counters.answered, counters.empty, counters.failed) == (3, 1, 1)
    assert (run["status"], run["rows_read"]) == ("completed", 5)
