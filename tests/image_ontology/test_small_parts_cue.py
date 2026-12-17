"""A small-parts value the photo read can set: its own field, distinct from the printed
warning in age_cue, asked in the attributes step. What the photo shows, not a legal conclusion. No database."""
from __future__ import annotations

import psycopg
from image_ontology_helpers import STEP_ATTRIBUTES, STEP_FORM, FakeReader, attribute_answer, form_answer, module
from psycopg.rows import dict_row

SMALL_PARTS = ["small loose pieces", "small attached parts", "small detachable components"]


def test_the_scan_reads_small_parts_as_a_core_attribute():
    scanner = module("scanner")
    assert "small_parts_cue" in scanner.CORE_ATTRIBUTES
    assert "age_cue" in scanner.CORE_ATTRIBUTES


def test_the_question_asks_what_the_product_shows_not_what_is_printed():
    reader = module("gemini_reader")
    guide = reader.FIELD_GUIDE["small_parts_cue"]
    assert "visible" in guide and "product itself" in guide
    assert "printed" in guide  # it says a printed warning belongs elsewhere
    for word in ("choking", "hazard", "child", "years", "months"):
        assert word not in guide.lower(), word
    request = module("reader").ReadRequest(
        image_bytes=b"", mime_type="image/jpeg", step="attributes", prompt_version="small-parts-1",
        allowed_values={"age_cue": ["printed age mark", "small-parts warning", "toy form"],
                        "small_parts_cue": SMALL_PARTS},
    )
    prompt = reader.build_prompt(request)
    assert f"small_parts_cue: {guide}" in prompt
    for value in SMALL_PARTS:
        assert f"- {value}" in prompt


# The engine's cue lists, added by the scan itself: only missing rows, never one the
# retailer holds, and nothing on a second run. A connection that may not write lists leaves them as they are.

CUE_KEYS = ("age_cue", "battery_cue", "power_cue", "light_cue", "sound_cue", "small_parts_cue")


def _cue_rows(admin, tenant):
    return {(r["list_key"], r["value_code"]): (r["label"], r["list_version"]) for r in admin.execute(
        "SELECT list_key, value_code, label, list_version FROM image_value_list_items"
        " WHERE tenant_id = %s AND list_key = ANY(%s)", (tenant, list(CUE_KEYS))).fetchall()}


def _scan_as_owner(test_db, tenant, product, run_key):
    scanner = module("scanner")
    reader = FakeReader({STEP_FORM: form_answer(category="cat.toys"), STEP_ATTRIBUTES: attribute_answer()})
    with psycopg.connect(dbname=test_db, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("SELECT set_config('jupiter.tenant_id', %s, false)", (str(tenant),))
        settings = scanner.ScanSettings(prompt_version="invented-prompt-1", processing_version="invented-cues-1")
        return scanner.scan_product(conn, tenant=tenant, product=product, reader=reader, run_key=run_key,
                                    settings=settings)


def test_a_scan_adds_the_engine_cue_values_a_retailer_lacks_and_never_changes_its_own(
        test_db, admin, make_tenant, make_product, configure_tenant, add_image):
    scanner = module("scanner")
    tenant = make_tenant()
    configure_tenant(tenant)
    admin.execute("INSERT INTO image_value_list_items (tenant_id, list_key, value_code, label, list_version)"
                  " VALUES (%s, 'age_cue', 'toy form', 'The retailer''s own label', 'own-lists-1')", (tenant,))
    before = _cue_rows(admin, tenant)
    product = make_product(tenant=tenant)
    add_image(tenant, product, (200, 30, 30))

    _scan_as_owner(test_db, tenant, product, "io-cues-1")
    after = _cue_rows(admin, tenant)
    engine = {(k, v) for k, values in scanner.ENGINE_CUE_LISTS.items() for v in values}
    assert engine <= set(after), "every engine cue value is there after a scan"
    for key, row in before.items():
        assert after[key] == row, f"{key} is the retailer's own and stays as it was"
    added = set(after) - set(before)
    assert added == engine - set(before)
    assert {after[k][1] for k in added} == {scanner.ENGINE_CUE_LIST_VERSION}

    _scan_as_owner(test_db, tenant, product, "io-cues-2")
    assert _cue_rows(admin, tenant) == after, "a second run adds nothing"


def test_the_cue_lists_are_added_once_per_scan_run_not_once_per_product(
        test_db, make_tenant, make_product, configure_tenant, add_image, monkeypatch):
    scanner = module("scanner")
    tenant = make_tenant()
    configure_tenant(tenant)
    products = [make_product(tenant=tenant) for _ in range(3)]
    for n, product in enumerate(products):
        add_image(tenant, product, (40 * n, 90, 160))
    calls = []
    real = scanner.add_engine_cue_lists
    monkeypatch.setattr(scanner, "add_engine_cue_lists", lambda conn, t: calls.append(t) or real(conn, t))
    for product in products:
        _scan_as_owner(test_db, tenant, product, "io-cues-once")
    assert calls == [tenant]
