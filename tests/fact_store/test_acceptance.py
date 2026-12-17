from __future__ import annotations

import psycopg
import pytest
from fact_store_helpers import display, history, record_derived, record_statement


def test_stated_value_creates_source_statement_and_version_1(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        version_id = record_statement(conn, tenant=tenant, product=product, field="battery",
                                      value="LR44 × 2", source_system="scm", source_name="SCM",
                                      source_record="SKU API record FS invented", source_date="2030-01-05")
        statement = conn.execute(
            "SELECT * FROM product_source_statements WHERE product_id = %s AND field_key = 'battery'",
            (product,),
        ).fetchone()
        version = conn.execute("SELECT * FROM product_value_versions WHERE id = %s", (version_id,)).fetchone()
    assert statement["source_system"] == "scm"
    assert statement["source_record"] == "SKU API record FS invented"
    assert str(statement["source_date"]) == "2030-01-05"
    assert statement["value"] == "LR44 × 2"
    assert statement["tenant_id"] == tenant
    assert (version["version"], version["value"], version["value_kind"]) == (1, "LR44 × 2", "value")


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_blank_creates_no_statement_and_no_version(session, make_tenant, make_product, blank):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        version_id = record_statement(conn, tenant=tenant, product=product, field="material", value=blank)
        statements = conn.execute(
            "SELECT count(*) AS n FROM product_source_statements WHERE product_id = %s", (product,)
        ).fetchone()["n"]
        versions = conn.execute(
            "SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s", (product,)
        ).fetchone()["n"]
    assert (version_id, statements, versions) == (None, 0, 0)


def test_changed_value_adds_a_version_and_the_earlier_one_stays_readable(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        first = record_statement(conn, tenant=tenant, product=product, field="material", value="PP",
                                 source_record="SKU API call one", source_date="2030-01-05")
        second = record_statement(conn, tenant=tenant, product=product, field="material", value="ABS",
                                  source_record="SKU API call two", source_date="2030-02-05")
        history = conn.execute(
            """SELECT v.version, v.value, v.supersedes_version_id, s.source_record, s.source_date
                 FROM product_value_versions v
                 JOIN product_value_support sup ON sup.value_version_id = v.id AND sup.role = 'selected'
                 JOIN product_source_statements s ON s.id = sup.source_statement_id
                WHERE v.product_id = %s AND v.field_key = 'material' ORDER BY v.version""",
            (product,),
        ).fetchall()
        shown = display(conn, product, "material")
    assert [(h["version"], h["value"], h["source_record"]) for h in history] == [
        (1, "PP", "SKU API call one"),
        (2, "ABS", "SKU API call two"),
    ]
    assert history[1]["supersedes_version_id"] == first
    assert shown["value"] == "ABS"
    assert second != first


def test_same_value_restated_adds_no_version(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        first = record_statement(conn, tenant=tenant, product=product, field="material", value="PP")
        again = record_statement(conn, tenant=tenant, product=product, field="material", value=" PP ",
                                 source_record="SKU API later call", source_date="2030-03-01")
        versions = conn.execute(
            "SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s", (product,)
        ).fetchone()["n"]
    assert (again, versions) == (first, 1)


def test_battery_none_unknown_and_specification_survive_write_read_and_reopen(
    session, make_tenant, make_product
):
    tenant = make_tenant()
    no_battery, unknown, spec, never_stated = (make_product() for _ in range(4))
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=no_battery, field="battery", value="No", kind="none")
        record_statement(conn, tenant=tenant, product=unknown, field="battery", value="unknown",
                         kind="unknown", state="confirmed", source_system="reviewer",
                         source_name="Reviewer", recorded_by=None)
        record_statement(conn, tenant=tenant, product=spec, field="battery",
                         value="LR1130 × 3, not included")
    with session(tenant) as reopened:
        rows = {p: display(reopened, p, "battery") for p in (no_battery, unknown, spec, never_stated)}
    assert (rows[no_battery]["value_kind"], rows[no_battery]["value"]) == ("none", "No")
    assert rows[unknown]["value_kind"] == "unknown"
    assert (rows[spec]["value_kind"], rows[spec]["value"]) == ("value", "LR1130 × 3, not included")
    assert rows[never_stated] is None  # nothing stated reads as unknown, never as "No"


def test_conflicting_sources_are_stored_as_conflicting_not_as_either_value(
    session, make_tenant, make_product, precedence
):
    tenant = make_tenant()
    product = make_product()
    precedence(tenant, "battery", "scm", 100)
    precedence(tenant, "battery", "erp", 100)
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="battery", value="LR41",
                         source_system="scm", source_name="SCM")
        record_statement(conn, tenant=tenant, product=product, field="battery", value="No", kind="none",
                         source_system="erp", source_name="ERP")
    with session(tenant) as reopened:
        row = display(reopened, product, "battery")
        kinds = {r["value_kind"] for r in reopened.execute(
            "SELECT value_kind FROM product_value_versions WHERE product_id = %s", (product,)).fetchall()}
    assert row["value_kind"] == "conflicting"
    assert "SCM" in row["source_label"] and "ERP" in row["source_label"]
    assert {"value", "none", "conflicting"} <= kinds


def test_zero_battery_quantity_is_kept_not_dropped_as_empty(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        version_id = record_statement(conn, tenant=tenant, product=product, field="battery_quantity", value="0")
        shown = display(conn, product, "battery_quantity")
    assert version_id is not None
    assert shown["value"] == "0"


@pytest.mark.parametrize("observed_first", [True, False])
def test_designated_source_outranks_a_photo_reading(session, make_tenant, make_product, precedence, observed_first):
    tenant = make_tenant()
    product = make_product()
    precedence(tenant, "material", "erp", 100)
    with session(tenant) as conn:
        def observe():
            return record_derived(conn, tenant=tenant, product=product, field="material", value="PE",
                                  state="observed")

        def state():
            return record_statement(conn, tenant=tenant, product=product, field="material",
                                    value="Polyester", source_system="erp", source_name="ERP")

        if observed_first:
            observe()
            stated = state()
        else:
            stated = state()
            observe()
        active = conn.execute(
            "SELECT active_version_id FROM product_active_values WHERE product_id = %s AND field_key = 'material'",
            (product,),
        ).fetchone()["active_version_id"]
        observed_kept = conn.execute(
            "SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s AND state = 'observed'",
            (product,),
        ).fetchone()["n"]
        shown = display(conn, product, "material")
    assert active == stated
    assert observed_kept == 1  # the photo reading is kept, just not active
    assert (shown["value"], shown["source_label"]) == ("Polyester", "ERP")


def test_inferred_value_never_overwrites_a_stated_one(session, make_tenant, make_product):
    tenant = make_tenant()
    product, neighbour = make_product(), make_product()
    with session(tenant) as conn:
        neighbour_version = record_statement(conn, tenant=tenant, product=neighbour, field="intended_age",
                                             value="14+")
        stated = record_statement(conn, tenant=tenant, product=product, field="intended_age", value="8+")
        record_derived(conn, tenant=tenant, product=product, field="intended_age", value="14+",
                       state="inferred", basis_summary="same maker and category as a neighbour",
                       support_version_ids=[neighbour_version])
        active = conn.execute(
            "SELECT active_version_id FROM product_active_values WHERE product_id = %s "
            "AND field_key = 'intended_age'", (product,),
        ).fetchone()["active_version_id"]
        inferred = conn.execute(
            """SELECT sup.supporting_version_id FROM product_value_versions v
                 JOIN product_value_support sup ON sup.value_version_id = v.id
                WHERE v.product_id = %s AND v.state = 'inferred'""", (product,),
        ).fetchone()
    assert active == stated
    assert inferred["supporting_version_id"] == neighbour_version  # what it was inferred from


def test_inferred_value_fills_a_field_nothing_states(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        record_derived(conn, tenant=tenant, product=product, field="intended_age", value="8+",
                       state="inferred", basis_summary="invented basis")
        shown = display(conn, product, "intended_age")
    assert shown["value"] == "8+"


@pytest.mark.parametrize("field", ["manufacturer", "model", "origin_country", "certificate_number", "weight"])
def test_identity_fields_are_never_stored_as_observed_from_an_image(session, make_tenant, make_product, field):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn, pytest.raises(psycopg.errors.RaiseException):
        record_derived(conn, tenant=tenant, product=product, field=field, value="read off the box",
                       state="observed")


def test_user_facing_read_returns_value_and_source_label_but_never_the_state(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="battery", value="LR44",
                         source_system="scm", source_name="SCM")
        record_statement(conn, tenant=tenant, product=product, field="hs_code", value="9503.00",
                         source_system="file", source_name="invented-product-list.xlsx",
                         source_record="invented-product-list.xlsx, sheet 1, row 4, column F")
        record_derived(conn, tenant=tenant, product=product, field="material", value="Felt", state="observed")
        record_statement(conn, tenant=tenant, product=product, field="intended_use", value="Keyring",
                         state="confirmed", source_system="reviewer", source_name="Reviewer")
        columns = [c.name for c in conn.execute("SELECT * FROM fact_display LIMIT 0").description]
        tenant_name = conn.execute("SELECT name FROM tenants WHERE id = %s", (tenant,)).fetchone()["name"]
        labels = {r["field_key"]: r["source_label"] for r in display(conn, product)}
    assert set(columns) == {"tenant_id", "product_id", "field_key", "value", "value_kind", "source_label"}
    assert labels == {
        "battery": "SCM",
        "hs_code": f"Uploaded by {tenant_name} user: invented-product-list.xlsx",
        "material": "Rulebook DB",
        "intended_use": "Rulebook DB",
    }


# --- 10.5: tenants do not see each other's facts ----------------------------------------------

def test_two_tenants_hold_the_same_product_code_without_seeing_each_other(session, make_tenant, make_product):
    first, second = make_tenant(), make_tenant()
    product = make_product("FS-SHARED", tenant=first)
    theirs = make_product("FS-SHARED", tenant=second)
    with session(first) as conn:
        record_statement(conn, tenant=first, product=product, field="material", value="Glass")
    with session(second) as conn:
        assert display(conn, product) == []
        assert conn.execute("SELECT count(*) AS n FROM product_source_statements").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM products WHERE id = %s", (product,)).fetchone()["n"] == 0
        record_statement(conn, tenant=second, product=theirs, field="material", value="Steel")
        assert display(conn, theirs, "material")["value"] == "Steel"
    with session(first) as conn:
        assert display(conn, product, "material")["value"] == "Glass"


def test_a_tenant_cannot_write_into_another_tenants_rows(session, make_tenant, make_product):
    first, second = make_tenant(), make_tenant()
    product = make_product()
    with session(second) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # RLS check
        record_statement(conn, tenant=first, product=product, field="material", value="Glass")


def test_a_session_without_a_tenant_fails_closed(test_db, admin, make_tenant):
    make_tenant()
    assert admin.execute("SELECT to_regclass('product_source_statements') AS t").fetchone()["t"] is not None
    with psycopg.connect(dbname=test_db, autocommit=True) as conn:
        conn.execute("SET ROLE jupiter_sample_app")
        with pytest.raises(psycopg.Error):
            conn.execute("SELECT count(*) FROM product_source_statements").fetchone()


def test_derived_value_stores_confidence_and_basis_kind(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        version_id = record_derived(conn, tenant=tenant, product=product, field="material", value="Felt",
                                    state="inferred", basis_kind="same_model_or_line", confidence=0.8)
        version = conn.execute(
            "SELECT basis_kind, confidence FROM product_value_versions WHERE id = %s", (version_id,)
        ).fetchone()
        shown = display(conn, product, "material")
    assert (version["basis_kind"], float(version["confidence"])) == ("same_model_or_line", 0.8)
    assert "confidence" not in shown and "basis_kind" not in shown


def test_derived_value_without_a_confidence_is_allowed(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        version_id = record_derived(conn, tenant=tenant, product=product, field="material", value="Felt",
                                    state="observed", basis_kind="product_image", confidence=None)
        confidence = conn.execute(
            "SELECT confidence FROM product_value_versions WHERE id = %s", (version_id,)
        ).fetchone()["confidence"]
    assert confidence is None


@pytest.mark.parametrize(("basis_kind", "confidence"), [("gut_feeling", 0.5), ("comparable_product", 1.5),
                                                        ("comparable_product", -0.1)])
def test_derived_value_refuses_an_unlisted_basis_kind_or_a_confidence_outside_0_to_1(
    session, make_tenant, make_product, basis_kind, confidence
):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn, pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.RaiseException)):
        record_derived(conn, tenant=tenant, product=product, field="material", value="Felt",
                       state="inferred", basis_kind=basis_kind, confidence=confidence)


# Three waves: the inference wave reads facts and photo observations, so it outranks a photo reading.

@pytest.mark.parametrize("inferred_first", [True, False])
def test_inferred_value_outranks_an_observation_in_either_order(session, make_tenant, make_product, inferred_first):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        def infer():
            return record_derived(conn, tenant=tenant, product=product, field="material", value="Polyester",
                                  state="inferred", basis_kind="combined", confidence=0.9)

        def observe():
            return record_derived(conn, tenant=tenant, product=product, field="material", value="PE",
                                  state="observed", basis_kind="product_image", confidence=0.6,
                                  processing_version="invented-photo-reader-2")

        if inferred_first:
            inferred = infer()
            observe()
        else:
            observe()
            inferred = infer()
        active = conn.execute(
            "SELECT active_version_id FROM product_active_values WHERE product_id = %s AND field_key = 'material'",
            (product,),
        ).fetchone()["active_version_id"]
        versions = conn.execute(
            "SELECT count(*) AS n FROM product_value_versions WHERE product_id = %s", (product,)
        ).fetchone()["n"]
    assert active == inferred
    assert versions == 2  # the later or earlier observation is kept, not active


# A reviewer's value sticks: the baseline showed reviewed decisions overwritten by a later scan.

def test_a_confirmed_value_is_not_displaced_by_a_later_source_statement(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="battery", value="LR41",
                         source_system="scm", source_name="SCM", source_record="SKU API call one")
        confirmed = record_statement(conn, tenant=tenant, product=product, field="battery", value="No",
                                     kind="none", state="confirmed", source_system="reviewer",
                                     source_name="Reviewer", source_record="Workspace review")
        later = record_statement(conn, tenant=tenant, product=product, field="battery", value="LR44",
                                 source_system="scm", source_name="SCM", source_record="SKU API call two",
                                 source_date="2030-06-01")
        active = conn.execute(
            "SELECT active_version_id FROM product_active_values WHERE product_id = %s AND field_key = 'battery'",
            (product,),
        ).fetchone()["active_version_id"]
        stored = conn.execute("SELECT value FROM product_value_versions WHERE id = %s", (later,)).fetchone()
    with session(tenant) as reopened:
        shown = display(reopened, product, "battery")
    assert active == confirmed
    assert stored["value"] == "LR44"  # the later statement is kept
    assert (shown["value_kind"], shown["value"]) == ("none", "No")


def test_user_facing_history_lists_every_version_newest_first_without_the_state(session, make_tenant, make_product):
    tenant = make_tenant()
    product = make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="material", value="PP",
                         source_system="scm", source_name="SCM", source_record="SKU API call one",
                         source_date="2030-01-05")
        record_statement(conn, tenant=tenant, product=product, field="material", value="ABS",
                         source_system="scm", source_name="SCM", source_record="SKU API call two",
                         source_date="2030-02-05")
        record_derived(conn, tenant=tenant, product=product, field="material", value="PE", state="observed")
        rows = history(conn, product, "material")
        columns = [c.name for c in conn.execute(
            "SELECT * FROM fact_history(p_product => %s, p_field => %s) LIMIT 0", (product, "material")
        ).description]
    assert set(columns) == {"version", "value", "value_kind", "source_label", "source_record", "source_date",
                            "recorded_at", "is_active"}
    assert [(r["version"], r["value"], r["source_label"]) for r in rows] == [
        (3, "PE", "Rulebook DB"),
        (2, "ABS", "SCM"),
        (1, "PP", "SCM"),
    ]
    assert (rows[1]["source_record"], str(rows[1]["source_date"])) == ("SKU API call two", "2030-02-05")
    assert [r["is_active"] for r in rows] == [False, True, False]


def test_history_of_another_tenant_is_empty(session, make_tenant, make_product):
    first, second = make_tenant(), make_tenant()
    product = make_product()
    with session(first) as conn:
        record_statement(conn, tenant=first, product=product, field="material", value="PP")
    with session(second) as conn:
        assert history(conn, product, "material") == []
