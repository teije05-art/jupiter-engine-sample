from __future__ import annotations

_JURISDICTION = "Inventia"


def passage(admin, locator, text, *, effective_from="2030-01-01", replaces=None, document="Invented Safety Act"):
    return admin.execute(
        "SELECT legal_record_passage(p_jurisdiction => %s, p_authority => 'Invented Ministry', "
        "p_document_type => 'act', p_document_title => %s, p_locator => %s, p_text => %s, p_language => 'en', "
        "p_official_url => 'https://law.invalid/doc', p_effective_from => %s::date, p_replaces => %s) AS id",
        (_JURISDICTION, document, locator, text, effective_from, replaces)).fetchone()["id"]


def requirement(admin, key, passages, *, kind="test", effective_from="2030-01-01", replaces=None):
    return admin.execute(
        "SELECT legal_record_requirement(p_key => %s, p_title => %s, p_kind => %s, p_jurisdiction => %s, "
        "p_passages => %s::int[], p_effective_from => %s::date, p_replaces => %s) AS id",
        (key, f"Invented requirement {key}", kind, _JURISDICTION, list(passages), effective_from, replaces),
    ).fetchone()["id"]


def position(conn, tenant, product, market="INV", *, basis=("decision", "invented-decision-1"),
             created_by=("reviewer", "7"), run=None):
    return conn.execute(
        "SELECT rel_link_position(p_tenant => %s, p_product => %s, p_market => %s, p_direction => 'export', "
        "p_basis_kind => %s, p_basis_ref => %s, p_created_by_kind => %s, p_created_by => %s, p_run => %s) AS id",
        (tenant, product, market, basis[0], basis[1], created_by[0], created_by[1], run)).fetchone()["id"]


def assessment(conn, tenant, position_id, requirement_id, outcome="applies", *,
               basis=("decision", "invented-decision-2"), created_by=("reviewer", "7"), run=None):
    return conn.execute(
        "SELECT rel_link_assessment(p_tenant => %s, p_position => %s, p_requirement => %s, p_outcome => %s, "
        "p_basis_kind => %s, p_basis_ref => %s, p_created_by_kind => %s, p_created_by => %s, p_run => %s) AS id",
        (tenant, position_id, requirement_id, outcome, basis[0], basis[1], created_by[0], created_by[1], run),
    ).fetchone()["id"]


def evidence(conn, tenant, assessment_id, kind, ref, *, created_by=("pipeline", "invented-run"), run=None):
    return conn.execute(
        "SELECT rel_link_evidence(p_tenant => %s, p_assessment => %s, p_evidence_kind => %s, p_evidence_ref => %s, "
        "p_created_by_kind => %s, p_created_by => %s, p_run => %s) AS id",
        (tenant, assessment_id, kind, str(ref), created_by[0], created_by[1], run)).fetchone()["id"]


def pair(conn, tenant, product, other, *, meaning="classification_comparable",
         reason="same invented use and material", score=0.82, basis=("similarity", "score 0.82"), context=None,
         created_by=("pipeline", "invented-similarity"), run=None):

    return conn.execute(
        "SELECT rel_link_pair(p_tenant => %s, p_product => %s, p_other => %s, p_meaning => %s, p_reason => %s, "
        "p_score => %s, p_basis_kind => %s, p_basis_ref => %s, p_context => %s, p_created_by_kind => %s, "
        "p_created_by => %s, p_run => %s) AS id",
        (tenant, product, other, meaning, reason, score, basis[0], basis[1], context, created_by[0], created_by[1],
         run)).fetchone()["id"]


def decide_pair(conn, tenant, link, status, user):
    """The reviewer selects or rejects a shown comparable."""
    return conn.execute(
        "SELECT rel_decide_pair(p_tenant => %s, p_link => %s, p_status => %s, p_user => %s) AS id",
        (tenant, link, status, user)).fetchone()["id"]


def decision(conn, tenant, product, kind, ref, *, basis, created_by=("reviewer", "7"), run=None):
    return conn.execute(
        "SELECT rel_link_decision(p_tenant => %s, p_product => %s, p_decision_kind => %s, p_decision_ref => %s, "
        "p_basis_kind => %s, p_basis_ref => %s, p_created_by_kind => %s, p_created_by => %s, p_run => %s) AS id",
        (tenant, product, kind, ref, basis[0], basis[1], created_by[0], created_by[1], run)).fetchone()["id"]


def current_links(conn, product):
    """Every current link of one product, as (table, id) pairs, from the history view."""
    return sorted((r["link_table"], r["link_id"]) for r in conn.execute(
        "SELECT link_table, link_id FROM rel_history(%s) WHERE valid_to IS NULL", (product,)))
