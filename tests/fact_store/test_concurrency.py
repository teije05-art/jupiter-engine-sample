"""Step 5: two writers to one tenant, product and field at the same moment.

The first writer holds its transaction open while the second writes. Without a lock per field the
second would read the same highest version number and fail on the unique version key once the first
commits; with the lock it waits, then resolves against the committed rows.
"""
from __future__ import annotations

import threading
import time

import psycopg
from psycopg.rows import dict_row


def _session(test_db, tenant):
    conn = psycopg.connect(dbname=test_db, autocommit=True, row_factory=dict_row)
    conn.execute("SET ROLE jupiter_sample_app")
    conn.execute("SELECT set_config('jupiter.tenant_id', %s, false)", (str(tenant),))
    return conn


def test_two_simultaneous_writes_leave_one_active_value_and_both_statements(test_db, make_tenant, make_product,
                                                                             precedence):
    tenant = make_tenant()
    product = make_product()
    precedence(tenant, "material", "scm", 100)
    precedence(tenant, "material", "erp", 100)
    first, second = _session(test_db, tenant), _session(test_db, tenant)
    errors: list[BaseException] = []
    second_started = threading.Event()

    def second_writer():
        try:
            second_started.set()
            second.execute(
                """SELECT fact_record_statement(p_tenant => %s, p_product => %s, p_field => 'material',
                       p_value => 'Glass', p_source_system => 'erp', p_source_name => 'ERP',
                       p_source_record => 'ERP export, invented row 2')""", (tenant, product))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    try:
        with first.transaction():
            first.execute(
                """SELECT fact_record_statement(p_tenant => %s, p_product => %s, p_field => 'material',
                       p_value => 'Steel', p_source_system => 'scm', p_source_name => 'SCM',
                       p_source_record => 'SKU API, invented row 1')""", (tenant, product))
            thread = threading.Thread(target=second_writer)
            thread.start()
            second_started.wait()
            time.sleep(0.5)  # the second writer is now inside its call, behind the first transaction
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert errors == []

        statements = first.execute(
            "SELECT source_system, value FROM product_source_statements WHERE product_id = %s ORDER BY id",
            (product,)).fetchall()
        active = first.execute(
            "SELECT count(*) AS n FROM product_active_values WHERE product_id = %s AND field_key = 'material'",
            (product,)).fetchone()["n"]
        versions = first.execute(
            "SELECT version FROM product_value_versions WHERE product_id = %s ORDER BY version",
            (product,)).fetchall()
        shown = first.execute(
            "SELECT value_kind FROM fact_display WHERE product_id = %s AND field_key = 'material'",
            (product,)).fetchone()
    finally:
        first.close()
        second.close()

    assert [(s["source_system"], s["value"]) for s in statements] == [("scm", "Steel"), ("erp", "Glass")]
    assert active == 1
    assert [v["version"] for v in versions] == [1, 2, 3]  # two statements and the conflict between them
    assert shown["value_kind"] == "conflicting"
