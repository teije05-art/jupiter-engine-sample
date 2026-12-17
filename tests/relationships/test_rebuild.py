"""A refreshed list must preserve both positive and negative human decisions."""
import pytest
from rel_helpers import decide_pair, pair


@pytest.mark.parametrize("decision", ["selected", "rejected"])
def test_decisions_survive_a_rebuild(session, make_tenant, make_product, decision):
    tenant, product, chosen, stale = make_tenant(), make_product(), make_product(), make_product()
    with session(tenant) as conn:
        shown = pair(conn, tenant, product, chosen, run="before")
        pair(conn, tenant, product, stale, run="before")
        decide_pair(conn, tenant, shown, decision, 7)
        retired = conn.execute("SELECT rel_retire_unseen(p_tenant => %s, p_product => %s, p_run => 'after', "
                               "p_created_by_kind => 'pipeline') AS n", (tenant, product)).fetchone()["n"]
        assert retired == 1
    with session(tenant) as fresh:
        rows = fresh.execute("SELECT other_product_id, status, decided_by FROM rel_pairs(%s)", (product,)).fetchall()
        assert rows == [{"other_product_id": chosen, "status": decision, "decided_by": 7}]
