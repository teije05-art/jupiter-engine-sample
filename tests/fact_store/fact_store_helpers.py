"""Calls into the fact store's SQL interface, shared by the acceptance tests."""
from __future__ import annotations


def record_statement(conn, *, tenant, product, field, value, kind="value", state="stated",
                     source_system="scm", source_name="SCM", source_record="SKU API, invented record",
                     source_date="2030-01-05", run=None, recorded_by=None):
    """Write one sourced value. Returns the value version id, or None for a blank."""
    return conn.execute(
        """SELECT fact_record_statement(
                p_tenant => %s, p_product => %s, p_field => %s, p_value => %s, p_kind => %s,
                p_state => %s, p_source_system => %s, p_source_name => %s,
                p_source_record => %s, p_source_date => %s::date, p_run => %s,
                p_recorded_by => %s) AS version_id""",
        (tenant, product, field, value, kind, state, source_system, source_name,
         source_record, source_date, run, recorded_by),
    ).fetchone()["version_id"]


DEFAULT_BASIS = {"observed": "product_image", "inferred": "comparable_product"}


def record_derived(conn, *, tenant, product, field, value, kind="value", state="observed",
                   processing_version="invented-photo-reader-1", basis_summary="invented basis",
                   support_version_ids=None, support_statement_ids=None, confidence=None,
                   basis_kind=None):


    return conn.execute(
        """SELECT fact_record_derived(
                p_tenant => %s, p_product => %s, p_field => %s, p_value => %s, p_kind => %s,
                p_state => %s, p_processing_version => %s, p_basis_summary => %s,
                p_basis_kind => %s, p_confidence => %s,
                p_support_version_ids => %s, p_support_statement_ids => %s) AS version_id""",
        (tenant, product, field, value, kind, state, processing_version, basis_summary,
         basis_kind or DEFAULT_BASIS.get(state, "combined"), confidence,
         support_version_ids, support_statement_ids),
    ).fetchone()["version_id"]


def display(conn, product, field=None):
    """The user-facing read: one row per field."""
    rows = conn.execute(
        "SELECT * FROM fact_display WHERE product_id = %s ORDER BY field_key", (product,)
    ).fetchall()
    if field is None:
        return rows
    matches = [r for r in rows if r["field_key"] == field]
    return matches[0] if matches else None


def history(conn, product, field):
    """The user-facing history read: every version of one field, newest first."""
    return conn.execute(
        "SELECT * FROM fact_history(p_product => %s, p_field => %s)", (product, field)
    ).fetchall()
