from __future__ import annotations

import pytest
from rel_helpers import assessment, evidence, passage, position, requirement

MIGRATION = ("migration", "product_acts")
PIPELINE = ("pipeline", "invented-run")


@pytest.fixture
def legal(admin):
    x = passage(admin, "Art. 9(1)", "Invented clause: a seat shall be stable.")
    return {"r1": requirement(admin, "INV-STABLE", [x])}


def _decide(conn, tenant, product, outcome, *, by, basis=None):
    kind, who = by
    basis = basis or (("reviewer", who) if kind == "reviewer" else ("decision", "product_acts #1"))
    return conn.execute(
        "SELECT rel_link_decision(p_tenant => %s, p_product => %s, p_decision_kind => 'act', "
        "p_decision_ref => 'act:1', p_basis_kind => %s, p_basis_ref => %s, p_created_by_kind => %s, "
        "p_created_by => %s, p_outcome => %s) AS id",
        (tenant, product, basis[0], basis[1], kind, who, outcome)).fetchone()["id"]


def _rows(conn, table, product):
    return conn.execute(f"SELECT * FROM {table} WHERE product_id = %s ORDER BY id", (product,)).fetchall()


def test_a_reviewer_confirming_a_migrated_act_decision_becomes_its_author(session, make_tenant, make_product):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        carried = _decide(conn, tenant, product, "applies", by=MIGRATION)
        confirmed = _decide(conn, tenant, product, "applies", by=("reviewer", "57"))
        rows = _rows(conn, "rel_product_decisions", product)
    assert confirmed != carried
    assert len(rows) == 2
    old, new = rows
    assert (old["created_by_kind"], old["valid_to"]) == ("migration", new["valid_from"])
    assert (new["created_by_kind"], new["created_by"], new["basis_kind"], new["basis_ref"]) == (
        "reviewer", "57", "reviewer", "57")
    assert (new["outcome"], new["valid_to"]) == ("applies", None)


def test_an_agreeing_reviewer_after_a_reviewer_writes_nothing(session, make_tenant, make_product):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        first = _decide(conn, tenant, product, "applies", by=("reviewer", "57"))
        again = _decide(conn, tenant, product, "applies", by=("reviewer", "57"))
        other = _decide(conn, tenant, product, "applies", by=("reviewer", "58"))
        rows = _rows(conn, "rel_product_decisions", product)
    assert first == again == other
    assert [(r["created_by"], r["valid_to"]) for r in rows] == [("57", None)]


@pytest.mark.parametrize("machine", [MIGRATION, PIPELINE, ("ai", "invented-model")])
def test_a_machine_restatement_never_replaces_a_reviewer_row(session, make_tenant, make_product, legal, machine):
    tenant, product = make_tenant(), make_product()
    reviewer = ("reviewer", "57")
    with session(tenant) as conn:
        d = _decide(conn, tenant, product, "applies", by=reviewer)
        p = position(conn, tenant, product, basis=("reviewer", "57"), created_by=reviewer)
        a = assessment(conn, tenant, p, legal["r1"], basis=("reviewer", "57"), created_by=reviewer)
        e = evidence(conn, tenant, a, "certificate", "invented-cert-9", created_by=reviewer)
        before = {t: _rows(conn, t, product) for t in
                  ("rel_product_decisions", "rel_market_positions", "rel_assessments", "rel_assessment_evidence")}
        assert _decide(conn, tenant, product, "applies", by=machine) == d
        assert position(conn, tenant, product, basis=("decision", "invented"), created_by=machine, run="r-2") == p
        assert assessment(conn, tenant, p, legal["r1"], basis=("decision", "invented"), created_by=machine,
                          run="r-2") == a
        assert evidence(conn, tenant, a, "certificate", "invented-cert-9", created_by=machine, run="r-2") == e
        after = {t: _rows(conn, t, product) for t in before}
    assert after == before  # not even last_seen_run moves on a reviewer row


def test_a_reviewer_taking_over_a_pipeline_position_carries_its_assessments_and_evidence(
        session, make_tenant, make_product, legal):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        p = position(conn, tenant, product, basis=("decision", "invented"), created_by=PIPELINE, run="r-1")
        a = assessment(conn, tenant, p, legal["r1"], basis=("decision", "invented"), created_by=PIPELINE, run="r-1")
        evidence(conn, tenant, a, "certificate", "invented-cert-1", created_by=PIPELINE, run="r-1")
        path_before = [(r["hop"], r["detail"]) for r in conn.execute("SELECT * FROM rel_product_path(%s)", (product,))]
        p2 = position(conn, tenant, product, basis=("reviewer", "57"), created_by=("reviewer", "57"))
        positions = _rows(conn, "rel_market_positions", product)
        assessments = _rows(conn, "rel_assessments", product)
        evidences = _rows(conn, "rel_assessment_evidence", product)
        path_after = [(r["hop"], r["detail"]) for r in conn.execute("SELECT * FROM rel_product_path(%s)", (product,))]
    assert p2 != p
    assert [(r["created_by_kind"], r["valid_to"] is None) for r in positions] == [("pipeline", False),
                                                                                ("reviewer", True)]
    current_a = [r for r in assessments if r["valid_to"] is None]
    assert len(current_a) == 1 and current_a[0]["position_id"] == p2
    assert current_a[0]["created_by_kind"] == "pipeline"  # carried, not restated: its creator stays
    current_e = [r for r in evidences if r["valid_to"] is None]
    assert len(current_e) == 1 and current_e[0]["assessment_id"] == current_a[0]["id"]
    assert path_after == path_before


@pytest.mark.parametrize("machine", [MIGRATION, PIPELINE, ("ai", "invented-model")])
def test_a_reviewer_agreeing_with_a_machine_assessment_or_evidence_becomes_its_author(
        session, make_tenant, make_product, legal, machine):
    tenant, product = make_tenant(), make_product()
    reviewer = ("reviewer", "57")
    with session(tenant) as conn:
        p = position(conn, tenant, product, created_by=reviewer, basis=("reviewer", "57"))
        a = assessment(conn, tenant, p, legal["r1"], basis=("decision", "invented"), created_by=machine)
        evidence(conn, tenant, a, "certificate", "invented-cert-1", created_by=machine)
        a2 = assessment(conn, tenant, p, legal["r1"], basis=("reviewer", "57"), created_by=reviewer)
        e2 = evidence(conn, tenant, a2, "certificate", "invented-cert-1", created_by=reviewer)
        assessments = _rows(conn, "rel_assessments", product)
        evidences = _rows(conn, "rel_assessment_evidence", product)
    assert a2 != a
    assert [(r["created_by_kind"], r["valid_to"] is None) for r in assessments] == [(machine[0], False),
                                                                                  ("reviewer", True)]
    current_e = [r for r in evidences if r["valid_to"] is None]
    assert [(r["id"], r["assessment_id"], r["created_by_kind"], r["created_by"]) for r in current_e] == [
        (e2, a2, "reviewer", "57")]


@pytest.mark.parametrize("machine", [MIGRATION, PIPELINE, ("ai", "invented-model")])
def test_a_machine_disagreeing_with_a_reviewer_row_writes_nothing(session, make_tenant, make_product, legal,
                                                                  machine):


    tenant, product = make_tenant(), make_product()
    reviewer = ("reviewer", "57")
    with session(tenant) as conn:
        d = _decide(conn, tenant, product, "applies", by=reviewer)
        p = position(conn, tenant, product, basis=("reviewer", "57"), created_by=reviewer)
        a = assessment(conn, tenant, p, legal["r1"], "applies", basis=("reviewer", "57"), created_by=reviewer)
        before = {t: _rows(conn, t, product) for t in ("rel_product_decisions", "rel_assessments")}
        assert _decide(conn, tenant, product, "does_not_apply", by=machine) == d
        assert assessment(conn, tenant, p, legal["r1"], "does_not_apply", basis=("decision", "invented"),
                          created_by=machine, run="r-2") == a
        after = {t: _rows(conn, t, product) for t in before}
        # a reviewer may still change a reviewer's outcome
        changed = _decide(conn, tenant, product, "does_not_apply", by=("reviewer", "58"))
    assert after == before
    assert changed != d
