from __future__ import annotations

import psycopg
import pytest
from fact_store_helpers import display, record_statement
from rel_helpers import (
    assessment,
    current_links,
    decide_pair,
    decision,
    evidence,
    pair,
    passage,
    position,
    requirement,
)


@pytest.fixture
def legal(admin):
    """Two invented passages and two requirements on them, shared by every tenant."""
    x = passage(admin, "Art. 1(2)", "Invented clause: a toy shall carry a warning.")
    y = passage(admin, "Annex III, table 2", "Invented clause: a cell shall be secured.")
    return {"x": x, "y": y, "r1": requirement(admin, "INV-WARNING", [x]), "r2": requirement(admin, "INV-CELL", [y])}


def _assessed(conn, tenant, product, requirement_id, market="INV"):
    return assessment(conn, tenant, position(conn, tenant, product, market), requirement_id)


# --- the typed path and the change queries ------------------------------------------------------------

def test_the_typed_path_is_returned_for_a_reviewed_product(session, make_tenant, make_product, legal):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        version = record_statement(conn, tenant=tenant, product=product, field="intended_age", value="8+",
                                   state="confirmed", source_system="reviewer", source_name="Reviewer")
        a = _assessed(conn, tenant, product, legal["r1"])
        evidence(conn, tenant, a, "fact_version", version)
        path = conn.execute("SELECT hop, ref FROM rel_product_path(%s) ORDER BY step", (product,)).fetchall()
    assert [r["hop"] for r in path] == ["market_position", "assessment", "requirement", "passage", "evidence"]
    assert path[2]["ref"] == str(legal["r1"]) and path[3]["ref"] == str(legal["x"])
    assert path[4]["ref"] == f"fact_version:{version}"


def test_a_requirement_version_change_returns_exactly_the_products_that_use_it(admin, session, make_tenant,
                                                                               make_product, legal):
    r1_v2 = requirement(admin, "INV-WARNING", [legal["x"]], effective_from="2031-01-01", replaces=legal["r1"])
    tenant = make_tenant()
    p1, p2, p3, p4 = (make_product() for _ in range(4))
    with session(tenant) as conn:
        _assessed(conn, tenant, p1, legal["r1"])
        _assessed(conn, tenant, p2, legal["r1"], market="OTH")
        _assessed(conn, tenant, p3, r1_v2)
        _assessed(conn, tenant, p4, legal["r2"])
        hit = {r["product_id"] for r in conn.execute("SELECT product_id FROM rel_products_for_requirement(%s)",
                                                     (legal["r1"],))}
    assert hit == {p1, p2}


def test_a_changed_passage_returns_exactly_its_products_whatever_their_market(session, make_tenant, make_product,
                                                                             legal):
    tenant = make_tenant()
    p1, p2, p3 = (make_product() for _ in range(3))
    with session(tenant) as conn:
        _assessed(conn, tenant, p1, legal["r1"], market="INV")
        _assessed(conn, tenant, p2, legal["r1"], market="OTH")
        _assessed(conn, tenant, p3, legal["r2"], market="INV")
        hit = {r["product_id"] for r in conn.execute("SELECT product_id FROM rel_products_for_passage(%s)",
                                                     (legal["x"],))}
    assert hit == {p1, p2}


# --- what makes a link a link --------------------------------------------------------------------------

def test_a_link_cannot_be_stored_without_the_evidence_or_decision_that_created_it(session, make_tenant,
                                                                                    make_product, legal):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            position(conn, tenant, product, basis=(None, None))
        p = position(conn, tenant, product)
        with pytest.raises(psycopg.errors.RaiseException):
            assessment(conn, tenant, p, legal["r1"], basis=("decision", " "))
        with pytest.raises(psycopg.errors.NotNullViolation):  # the table refuses it too
            conn.execute("INSERT INTO rel_market_positions (tenant_id, product_id, market_code, direction, "
                         "created_by_kind, created_by) VALUES (%s, %s, 'INV', 'export', 'reviewer', '7')",
                         (tenant, product))


def test_the_same_logical_link_is_never_stored_twice(session, make_tenant, make_product, legal):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        p1 = position(conn, tenant, product)
        p2 = position(conn, tenant, product)
        a1 = assessment(conn, tenant, p1, legal["r1"])
        a2 = assessment(conn, tenant, p1, legal["r1"])
        e1 = evidence(conn, tenant, a1, "certificate", "invented-cert-1")
        e2 = evidence(conn, tenant, a1, "certificate", "invented-cert-1")
        rows = conn.execute("SELECT (SELECT count(*) FROM rel_market_positions WHERE product_id = %s) p, "
                            "(SELECT count(*) FROM rel_assessments WHERE product_id = %s) a, "
                            "(SELECT count(*) FROM rel_assessment_evidence WHERE product_id = %s) e",
                            (product, product, product)).fetchone()
    assert (p1, a1, e1) == (p2, a2, e2)
    assert (rows["p"], rows["a"], rows["e"]) == (1, 1, 1)


def test_a_scoped_rebuild_for_one_product_leaves_every_other_product_unchanged(session, make_tenant, make_product,
                                                                               legal):
    tenant, mine, other = make_tenant(), make_product(), make_product()
    by_pipeline = ("pipeline", "invented-run")
    with session(tenant) as conn:
        for product in (mine, other):
            p = position(conn, tenant, product, created_by=by_pipeline, run="run-1")
            assessment(conn, tenant, p, legal["r1"], created_by=by_pipeline, run="run-1")
        reviewer_link = decision(conn, tenant, mine, "act", "invented-act-1", basis=("reviewer", "7"))
        other_before = current_links(conn, other)
        position(conn, tenant, mine, created_by=by_pipeline, run="run-2")  # the rebuild restates only this
        retired = conn.execute("SELECT rel_retire_unseen(p_tenant => %s, p_product => %s, p_run => 'run-2', "
                               "p_created_by_kind => 'pipeline') AS n", (tenant, mine)).fetchone()["n"]
        mine_after = current_links(conn, mine)
        other_after = current_links(conn, other)
    assert retired == 1  # mine's assessment, which run-2 did not restate
    assert other_after == other_before
    assert ("rel_product_decisions", reviewer_link) in mine_after  # a reviewer's link is outside the scope
    assert not any(table == "rel_assessments" for table, _ in mine_after)


@pytest.mark.parametrize("meaning", ["possible_testing_group", "confirmed_testing_group",
                                     "possible_evidence_reuse", "validated_evidence_coverage"])
@pytest.mark.parametrize("basis", ["similarity", "visual", "category"])
def test_a_similarity_score_alone_never_creates_a_testing_group_or_evidence_link(session, make_tenant, make_product,
                                                                                 meaning, basis):
    tenant, a, b = make_tenant(), make_product(), make_product()
    with session(tenant) as conn:
        with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.CheckViolation)):
            pair(conn, tenant, a, b, meaning=meaning, basis=(basis, "score 0.97"))
        assert pair(conn, tenant, a, b, meaning=meaning, basis=("laboratory_report", "invented-report-1"))


# --- comparables ---------------------------------------------------------------------------------------

def test_a_comparable_carries_its_reason_shared_confirmed_facts_and_differences(session, make_tenant, make_product):
    tenant, mine, other = make_tenant(), make_product(), make_product()
    with session(tenant) as conn:
        for product, origin in ((mine, "INVENTIA"), (other, "ELSEWHERE")):
            record_statement(conn, tenant=tenant, product=product, field="material", value="Felt",
                             state="confirmed", source_system="reviewer", source_name="Reviewer")
            record_statement(conn, tenant=tenant, product=product, field="origin_country", value=origin)
        pair(conn, tenant, mine, other, reason="same invented use; same material")
        (row,) = conn.execute("SELECT * FROM rel_pairs(%s)", (mine,)).fetchall()
    assert (row["other_product_id"], row["meaning"], row["reason"]) == (
        other, "classification_comparable", "same invented use; same material")
    assert row["shared_confirmed"] == ["material"]
    assert {d["field"] for d in row["differences"]} == {"origin_country"}
    assert row["status"] == "shown"


def test_the_reviewers_selection_and_rejection_are_stored_with_their_identity_and_survive_reload(
        session, make_tenant, make_product):
    tenant, mine, b, c = make_tenant(), make_product(), make_product(), make_product()
    with session(tenant) as conn:
        decide_pair(conn, tenant, pair(conn, tenant, mine, b), "selected", 7)
        decide_pair(conn, tenant, pair(conn, tenant, mine, c), "rejected", 8)
    with session(tenant) as fresh:  # a new connection: what the next page load reads
        rows = {r["other_product_id"]: r for r in fresh.execute("SELECT * FROM rel_pairs(%s)", (mine,))}
    assert (rows[b]["status"], rows[b]["decided_by"]) == ("selected", 7)
    assert (rows[c]["status"], rows[c]["decided_by"]) == ("rejected", 8)
    assert rows[b]["decided_at"] is not None


def test_nothing_is_copied_from_a_comparable_into_the_products_own_facts(session, make_tenant, make_product):
    tenant, mine, other = make_tenant(), make_product(), make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=other, field="manufacturer", value="Invented Maker Co",
                         state="confirmed", source_system="reviewer", source_name="Reviewer")
        before = conn.execute("SELECT (SELECT count(*) FROM product_source_statements WHERE product_id = %s) s, "
                              "(SELECT count(*) FROM product_value_versions WHERE product_id = %s) v",
                              (mine, mine)).fetchone()
        decide_pair(conn, tenant, pair(conn, tenant, mine, other), "selected", 7)
        after = conn.execute("SELECT (SELECT count(*) FROM product_source_statements WHERE product_id = %s) s, "
                             "(SELECT count(*) FROM product_value_versions WHERE product_id = %s) v",
                             (mine, mine)).fetchone()
        shown = display(conn, mine, "manufacturer")
    assert after == before
    assert shown is None


# --- history and versions ------------------------------------------------------------------------------

def test_a_superseded_link_stays_readable_in_history_with_its_validity_period(session, make_tenant, make_product,
                                                                              legal):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        p = position(conn, tenant, product)
        first = assessment(conn, tenant, p, legal["r1"], "applies")
        second = assessment(conn, tenant, p, legal["r1"], "does_not_apply", basis=("decision", "invented-later"))
        history = {r["link_id"]: r for r in conn.execute(
            "SELECT * FROM rel_history(%s) WHERE link_table = 'rel_assessments'", (product,))}
    assert first != second
    assert history[first]["valid_to"] is not None and history[first]["valid_to"] == history[second]["valid_from"]
    assert history[second]["valid_to"] is None
    assert (history[first]["detail"], history[second]["detail"]) == ("applies", "does_not_apply")


def test_a_replaced_passage_keeps_its_earlier_version_and_links_to_it_still_resolve(admin, session, make_tenant,
                                                                                    make_product, legal):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        _assessed(conn, tenant, product, legal["r1"])
    newer = passage(admin, "Art. 1(2)", "Invented clause, amended: a toy shall carry two warnings.",
                    effective_from="2031-06-01", replaces=legal["x"])
    rows = {r["id"]: r for r in admin.execute(
        "SELECT id, version, effective_from, effective_to, replaces_passage_id, text_original FROM legal_passages "
        "WHERE id IN (%s, %s)", (legal["x"], newer))}
    assert (rows[legal["x"]]["version"], rows[newer]["version"]) == (1, 2)
    assert rows[newer]["replaces_passage_id"] == legal["x"]
    assert rows[legal["x"]]["effective_to"] == rows[newer]["effective_from"]
    assert rows[legal["x"]]["text_original"] == "Invented clause: a toy shall carry a warning."
    with session(tenant) as conn:
        path = conn.execute("SELECT hop, ref FROM rel_product_path(%s) WHERE hop = 'passage'", (product,)).fetchall()
    assert [r["ref"] for r in path] == [str(legal["x"])]


# --- tenants and deletion ------------------------------------------------------------------------------

def test_one_tenant_never_reads_anothers_links_while_legal_passages_are_shared(session, make_tenant, make_product,
                                                                               legal):
    mine, theirs, product = make_tenant(), make_tenant(), make_product()
    with session(mine) as conn:
        _assessed(conn, mine, product, legal["r1"])
    with session(theirs) as conn:
        seen = conn.execute("SELECT (SELECT count(*) FROM rel_market_positions) p, "
                            "(SELECT count(*) FROM rel_assessments) a, "
                            "(SELECT count(*) FROM rel_products_for_passage(%s)) hits, "
                            "(SELECT count(*) FROM legal_passages WHERE id = %s) passages",
                            (legal["x"], legal["x"])).fetchone()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # legal records are written by the owner only
            conn.execute("INSERT INTO legal_passages (document_id, locator, text_original, language, version, "
                         "effective_from) SELECT document_id, 'Art. 9', 'Invented', 'en', 1, '2030-01-01' "
                         "FROM legal_passages WHERE id = %s", (legal["x"],))
    assert (seen["p"], seen["a"], seen["hits"], seen["passages"]) == (0, 0, 0, 1)


def test_deleting_a_product_removes_its_links_and_leaves_shared_legal_records(admin, session, make_tenant,
                                                                              make_product, legal):
    tenant, product, other = make_tenant(), make_product(), make_product()
    with session(tenant) as conn:
        a = _assessed(conn, tenant, product, legal["r1"])
        evidence(conn, tenant, a, "certificate", "invented-cert-2")
        pair(conn, tenant, product, other)
        pair(conn, tenant, other, product)
        decision(conn, tenant, product, "act", "invented-act-2", basis=("reviewer", "7"))
    admin.execute("DELETE FROM products WHERE id = %s", (product,))
    left = admin.execute(
        "SELECT (SELECT count(*) FROM rel_market_positions WHERE product_id = %(p)s) + "
        "(SELECT count(*) FROM rel_assessments WHERE product_id = %(p)s) + "
        "(SELECT count(*) FROM rel_assessment_evidence WHERE product_id = %(p)s) + "
        "(SELECT count(*) FROM rel_product_pairs WHERE product_id = %(p)s OR other_product_id = %(p)s) + "
        "(SELECT count(*) FROM rel_product_decisions WHERE product_id = %(p)s) AS n, "
        "(SELECT count(*) FROM legal_passages WHERE id = %(x)s) AS passages, "
        "(SELECT count(*) FROM legal_requirements WHERE id = %(r)s) AS requirements",
        {"p": product, "x": legal["x"], "r": legal["r1"]}).fetchone()
    assert (left["n"], left["passages"], left["requirements"]) == (0, 1, 1)


def test_a_product_decision_link_records_its_basis_and_creator(session, make_tenant, make_product):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        link = decision(conn, tenant, product, "act", "invented-act-3", basis=("reviewer", "7"),
                        created_by=("reviewer", "7"))
        (row,) = conn.execute("SELECT * FROM rel_history(%s) WHERE link_id = %s AND "
                              "link_table = 'rel_product_decisions'", (product, link)).fetchall()
    assert (row["basis_kind"], row["basis_ref"], row["created_by_kind"], row["created_by"]) == (
        "reviewer", "7", "reviewer", "7")
