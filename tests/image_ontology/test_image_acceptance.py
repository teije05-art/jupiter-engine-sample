"""Acceptance tests for product photo readings.

Invented products, generated images and a fake reader only: no retailer data, no network, no model call.
Run from the root with uv run pytest -q tests/image_ontology
"""
from __future__ import annotations

import dataclasses
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from image_ontology_helpers import (
    CORE_ATTRIBUTES,
    NOT_VISIBLE_ANSWER,
    STEP_ATTRIBUTES,
    STEP_FORM,
    STEP_LEVEL_2,
    FakeReader,
    attribute_answer,
    current_observations,
    form_answer,
    generated_image,
    module,
    scan,
)

RED, GREEN, BLUE = (200, 30, 30), (30, 200, 30), (30, 30, 200)


# ── Pure pieces: scorer, value lists, reader interface ────────────────────


def test_three_part_scorer_gives_the_right_numbers_on_an_invented_answer_set():
    scoring = module("scoring")
    nd, nv, failed, refused = scoring.NOT_DETERMINABLE, scoring.NOT_VISIBLE, scoring.FAILED, scoring.REFUSED
    pairs = [  # (truth, prediction)
        ("A", "A"),        # determinable, right
        ("A", "B"),        # determinable, wrong value
        ("B", nv),         # determinable, model said not visible: wrong
        (nd, nv),          # not determinable, recognised
        (nd, "A"),         # not determinable, model guessed
        ("B", refused),    # out-of-list answer: wrong
        ("A", failed),     # failed read: wrong, never skipped
    ]
    score = scoring.score_trait(pairs)
    assert score.n == 7
    assert score.overall == pytest.approx(2 / 7)
    assert score.not_determinable_recognition == pytest.approx(1 / 2)
    assert score.correct_when_determinable == pytest.approx(1 / 5)


def test_an_answer_outside_the_allowed_list_is_mapped_or_refused_never_kept_as_is():
    value_lists = module("value_lists")
    category = value_lists.ValueList(
        list_key="category",
        items={"cat.drinkware": "Drinkware", "cat.lighting": "Lighting"},
        retailer_terms={"컵": "cat.drinkware"},
    )
    exact = value_lists.snap(category, "cat.drinkware")
    assert (exact.answer_kind, exact.value) == ("value", "cat.drinkware")

    label = value_lists.snap(category, "  DRINKWARE ")
    assert (label.answer_kind, label.value, label.original_text) == ("value", "cat.drinkware", "  DRINKWARE ")

    retailer = value_lists.snap(category, "컵")
    assert (retailer.answer_kind, retailer.value, retailer.original_text) == ("value", "cat.drinkware", "컵")

    outside = value_lists.snap(category, "Spaceship")
    assert outside.answer_kind == "refused"
    assert outside.value is None
    assert outside.original_text == "Spaceship"

    unseen = value_lists.snap(category, NOT_VISIBLE_ANSWER)
    assert (unseen.answer_kind, unseen.value) == ("not_visible", None)


def test_the_model_call_is_behind_an_interface_so_tests_run_with_no_network():
    reader = module("reader")
    module("scanner")
    fields = {f.name for f in dataclasses.fields(reader.ReadRequest)}
    assert fields == {"image_bytes", "mime_type", "step", "prompt_version", "allowed_values"}

    probe = """
import socket, sys
def refuse(*a, **k):
    raise OSError("network used during import")
socket.socket.connect = refuse
socket.create_connection = refuse
import image_ontology.reader, image_ontology.scanner
loaded = [m for m in ("google.genai", "langchain_google_genai", "vertexai", "google.cloud.aiplatform")
          if m in sys.modules]
assert not loaded, loaded
"""
    src = Path(__file__).resolve().parents[2] / "src"
    result = subprocess.run([sys.executable, "-c", probe], cwd=src, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr[-800:]


# ── Stored observations ───────────────────────────────────────────────────


def test_an_observation_is_stored_with_image_field_value_confidence_model_and_prompt_version(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    image = add_image(tenant, product, RED)
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer()})

    with session(tenant) as conn:
        outcome = scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-store",
                       prompt_version="invented-prompt-7", processing_version="invented-processing-7")
        assert outcome.status == "scanned"
        rows = current_observations(conn, product, "category_level_1")

    assert len(rows) == 1
    row = rows[0]
    assert row["image_id"] == image
    assert (row["answer_kind"], row["value"]) == ("value", "cat.drinkware")
    assert row["confidence"] is not None and 0 <= row["confidence"] <= 1
    assert row["confidence_basis"] in {"views_agree", "runs_agree", "support_check", "single_read"}
    assert row["model_name"] == FakeReader.model_name
    assert row["prompt_version"] == "invented-prompt-7"
    assert row["processing_version"] == "invented-processing-7"
    assert row["version"] == 1
    assert row["read_id"] is not None


def test_not_visible_is_a_stored_answer_distinct_from_a_value_and_from_a_failed_read(
        make_tenant, make_product, configure_tenant, add_image, session):
    reader_mod = module("reader")
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    seen = add_image(tenant, product, RED)
    broken = add_image(tenant, product, GREEN)
    red_bytes = generated_image(RED)

    def attributes(request):
        if request.image_bytes != red_bytes:
            raise reader_mod.ReadFailed("invented timeout")
        return attribute_answer(battery_cue=NOT_VISIBLE_ANSWER, light_cue=["light.led"])

    reader = FakeReader({STEP_FORM: form_answer(category="cat.lighting", form="form.lamp"),
                         STEP_ATTRIBUTES: attributes})
    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-not-visible")
        battery = current_observations(conn, product, "battery_cue")
        light = current_observations(conn, product, "light_cue")
        reads = conn.execute(
            "SELECT image_id, step, status FROM image_reads WHERE product_id = %s", (product,)
        ).fetchall()

    assert [(r["image_id"], r["answer_kind"], r["value"]) for r in battery] == [(seen, "not_visible", None)]
    assert [(r["image_id"], r["answer_kind"], r["value"]) for r in light] == [(seen, "value", "light.led")]
    assert {"image_id": broken, "step": STEP_ATTRIBUTES, "status": "failed"} in reads
    assert {"image_id": seen, "step": STEP_ATTRIBUTES, "status": "succeeded"} in reads


def test_a_failed_read_is_recorded_as_failed_never_as_success(
        make_tenant, make_product, configure_tenant, add_image, session):
    reader_mod = module("reader")
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    image = add_image(tenant, product, RED)
    empty_product = make_product()
    empty_image = add_image(tenant, empty_product, BLUE)

    timeout = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: reader_mod.ReadFailed("invented timeout")})
    empty = FakeReader({STEP_FORM: {}, STEP_ATTRIBUTES: attribute_answer()})
    with session(tenant) as conn:
        outcome = scan(conn, tenant=tenant, product=product, reader=timeout, run_key="io-run-failed")
        empty_outcome = scan(conn, tenant=tenant, product=empty_product, reader=empty, run_key="io-run-empty")
        failed = conn.execute(
            "SELECT image_id, step, status, failure_reason FROM image_reads WHERE status = 'failed'"
            " AND image_id = ANY(%s)", ([image, empty_image],)
        ).fetchall()
        attribute_rows = conn.execute(
            "SELECT count(*) AS n FROM product_image_observations o JOIN image_reads r ON r.id = o.read_id"
            " WHERE r.image_id = %s AND r.step = %s", (image, STEP_ATTRIBUTES)
        ).fetchone()["n"]
        empty_rows = current_observations(conn, empty_product)
        run = conn.execute(
            "SELECT reads_failed, status FROM image_scan_runs WHERE run_key = 'io-run-failed'"
        ).fetchone()

    assert outcome.reads_failed == 1 and outcome.status == "partial"
    assert empty_outcome.reads_failed >= 1 and empty_outcome.status in {"partial", "failed"}
    by_image = {r["image_id"]: r for r in failed}
    assert "invented timeout" in by_image[image]["failure_reason"]
    assert by_image[empty_image]["failure_reason"]  # an empty answer is a failure with a reason
    assert attribute_rows == 0
    assert empty_rows == []
    assert run["reads_failed"] == 1

    # The store itself refuses an observation on a failed read.
    with session(tenant) as conn:
        run_id = conn.execute(
            "SELECT image_start_run(p_tenant => %s, p_run_key => 'io-run-guard', p_model => 'invented',"
            " p_prompt_version => 'p', p_processing_version => 'v', p_scope => 'sample') AS id", (tenant,)
        ).fetchone()["id"]
        read_id = conn.execute(
            "SELECT image_record_read(p_tenant => %s, p_run => %s, p_image => %s, p_step => %s,"
            " p_status => 'failed', p_failure_reason => 'invented', p_raw => NULL) AS id",
            (tenant, run_id, image, STEP_FORM),
        ).fetchone()["id"]
        with pytest.raises(psycopg.Error):
            conn.execute(
                "SELECT image_record_observation(p_tenant => %s, p_read => %s, p_field => 'category',"
                " p_answer_kind => 'value', p_value => 'cat.drinkware', p_original_text => 'Drinkware',"
                " p_confidence => 1.0, p_confidence_basis => 'single_read')", (tenant, read_id),
            )


def test_a_rescan_adds_a_version_and_the_earlier_one_stays_readable(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    image = add_image(tenant, product, RED)
    first = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer(material_appearance=["look.plastic"])})
    second = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer(material_appearance=["look.metal"])})

    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=first, run_key="io-run-v1",
             prompt_version="invented-prompt-1", processing_version="invented-processing-1")
        before = conn.execute(
            "SELECT * FROM image_observation_history(p_image => %s, p_field => 'material_appearance')", (image,)
        ).fetchall()
        scan(conn, tenant=tenant, product=product, reader=second, run_key="io-run-v2",
             prompt_version="invented-prompt-2", processing_version="invented-processing-2")
        current = current_observations(conn, product, "material_appearance")
        history = conn.execute(
            "SELECT * FROM image_observation_history(p_image => %s, p_field => 'material_appearance')", (image,)
        ).fetchall()

    assert [(r["version"], r["value"]) for r in current] == [(2, "look.metal")]
    assert [(r["version"], r["value"], r["prompt_version"]) for r in history] == [
        (2, "look.metal", "invented-prompt-2"),
        (1, "look.plastic", "invented-prompt-1"),
    ]
    old = next(r for r in history if r["version"] == 1)
    assert old["id"] == before[0]["id"] and old["created_at"] == before[0]["created_at"]


def test_every_image_of_a_product_is_read(make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    images = {add_image(tenant, product, colour) for colour in (RED, GREEN, BLUE)}
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer()})

    with session(tenant) as conn:
        outcome = scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-views")
        rows = current_observations(conn, product, "category_level_1")

    assert outcome.images_read == 3
    assert len(reader.requests) == 6  # two steps per image
    assert {r["image_id"] for r in rows} == images


def test_a_product_with_no_image_is_a_valid_state_not_an_error(make_tenant, make_product, configure_tenant, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer()})

    with session(tenant) as conn:
        outcome = scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-no-image")
        state = conn.execute(
            "SELECT state FROM image_product_state WHERE product_id = %s", (product,)
        ).fetchone()
        reads = conn.execute("SELECT count(*) AS n FROM image_reads WHERE product_id = %s", (product,)).fetchone()

    assert outcome.status == "no_image"
    assert (outcome.images_read, outcome.reads_failed) == (0, 0)
    assert reader.requests == []
    assert state["state"] == "no_image"
    assert reads["n"] == 0


def test_an_out_of_list_answer_from_a_scan_is_never_stored_as_is(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    add_image(tenant, product, RED)
    reader = FakeReader({STEP_FORM: form_answer(category="cat.drinkware", form="Spaceship"),
                         STEP_ATTRIBUTES: attribute_answer(material_appearance=["Moon rock", "look.metal"])})

    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-out-of-list")
        rows = current_observations(conn, product)
        stored_values = {r["value"] for r in rows}

    assert "Spaceship" not in stored_values and "Moon rock" not in stored_values
    form = [r for r in rows if r["field_key"] == "product_form"]
    assert [(r["answer_kind"], r["value"], r["original_text"]) for r in form] == [("refused", None, "Spaceship")]
    material = {(r["answer_kind"], r["value"]) for r in rows if r["field_key"] == "material_appearance"}
    assert material == {("refused", None), ("value", "look.metal")}


def test_material_is_only_appearance_and_printed_text_is_its_own_observation(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    add_image(tenant, product, RED)
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer(
        printed_text=[{"text": "MADE IN TESTLAND", "location": "box base", "legible": True}],
        material="polypropylene",  # composition: a photo cannot show it
    )})

    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-text")
        rows = current_observations(conn, product)
        image = rows[0]["image_id"]
        read = rows[0]["read_id"]
        text = [r for r in rows if r["field_key"] == "printed_text"]
        with pytest.raises(psycopg.Error):
            conn.execute(
                "SELECT image_record_observation(p_tenant => %s, p_read => %s, p_field => 'material',"
                " p_answer_kind => 'value', p_value => 'polypropylene', p_original_text => 'polypropylene',"
                " p_confidence => 1.0, p_confidence_basis => 'single_read')", (tenant, read),
            )

    assert [(r["image_id"], r["value"], r["detail"]["legible"]) for r in text] == [(image, "MADE IN TESTLAND", True)]
    assert not [r for r in rows if r["field_key"] in {"material", "origin", "origin_country"}]


def test_confidence_is_derived_from_agreement_never_the_models_own(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    add_image(tenant, product, RED)
    add_image(tenant, product, GREEN)
    red_bytes = generated_image(RED)

    def attributes(request):
        look = "look.plastic" if request.image_bytes == red_bytes else "look.metal"
        return attribute_answer(material_appearance=[look])

    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attributes})
    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-confidence")
        rows = current_observations(conn, product)

    material = [r for r in rows if r["field_key"] == "material_appearance"]
    category = [r for r in rows if r["field_key"] == "category_level_1"]
    assert {(r["value"], r["confidence"], r["confidence_basis"]) for r in material} == {
        ("look.plastic", 0.5, "views_agree"), ("look.metal", 0.5, "views_agree")}
    assert {(r["confidence"], r["confidence_basis"]) for r in category} == {(1.0, "views_agree")}
    assert all(r["confidence"] != 0.99 for r in rows)


# ── Independence, configuration and the fact store ────────────────────────


def test_the_photo_wave_reads_images_only(make_tenant, make_product, configure_tenant, add_image, admin, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    add_image(tenant, product, RED)
    sku, name = admin.execute("SELECT sku, name FROM products WHERE id = %s", (product,)).fetchone().values()
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer()})

    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-independent")

    assert reader.requests
    for request in reader.requests:
        assert {f.name for f in dataclasses.fields(request)} == {
            "image_bytes", "mime_type", "step", "prompt_version", "allowed_values"}
        text = repr({k: v for k, v in dataclasses.asdict(request).items() if k != "image_bytes"})
        assert sku not in text and name not in text


def test_the_identity_list_comes_from_tenant_configuration(
        make_tenant, make_product, configure_tenant, add_image, session):
    identities = module("identities")
    fox_tenant, owl_tenant = make_tenant(), make_tenant()
    configure_tenant(fox_tenant, identities=("invented-fox",))
    configure_tenant(owl_tenant, identities=("invented-owl",))
    stored = {}
    for tenant in (fox_tenant, owl_tenant):
        product = make_product(tenant=tenant)
        add_image(tenant, product, BLUE)
        reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer(identity="invented-owl")})
        with session(tenant) as conn:
            loaded = [i.identity_key for i in identities.load_identities(conn, tenant)]
            scan(conn, tenant=tenant, product=product, reader=reader, run_key=f"io-run-identity-{tenant}")
            stored[tenant] = [r["value"] for r in current_observations(conn, product, "identity")]
        offered = reader.requests[-1].allowed_values["identity"]
        assert set(loaded) <= set(offered)
        assert ("invented-owl" in offered) == (tenant == owl_tenant)

    assert stored == {fox_tenant: ["unidentified"], owl_tenant: ["invented-owl"]}


def test_a_tenant_never_reads_another_tenants_observations(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, other = make_tenant(), make_tenant()
    configure_tenant(tenant)
    product = make_product()
    add_image(tenant, product, RED)
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer()})
    with session(tenant) as conn:
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-tenant")
        assert current_observations(conn, product)
    with session(other) as conn:
        assert current_observations(conn, product) == []
        assert conn.execute("SELECT count(*) AS n FROM product_images WHERE product_id = %s",
                            (product,)).fetchone()["n"] == 0


def test_an_observation_never_becomes_or_overwrites_a_stated_fact(
        make_tenant, make_product, configure_tenant, add_image, admin, session):
    promote = module("promote")
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    add_image(tenant, product, RED)
    reader = FakeReader({STEP_FORM: form_answer(category="cat.drinkware"), STEP_ATTRIBUTES: attribute_answer()})

    with session(tenant) as conn:
        conn.execute(
            """SELECT fact_record_statement(
                    p_tenant => %s, p_product => %s, p_field => 'category', p_value => 'cat.lighting',
                    p_kind => 'value', p_state => 'stated', p_source_system => 'scm', p_source_name => 'SCM',
                    p_source_record => 'invented record', p_source_date => '2030-01-05'::date, p_run => NULL,
                    p_recorded_by => NULL)""",
            (tenant, product),
        )
        statements_before = conn.execute(
            "SELECT count(*) AS n FROM product_source_statements WHERE product_id = %s", (product,)
        ).fetchone()["n"]
        scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-promote")
        promote.promote_product(conn, tenant=tenant, product=product, processing_version="invented-processing-1")
        shown = conn.execute(
            "SELECT value FROM fact_display WHERE product_id = %s AND field_key = 'category'", (product,)
        ).fetchone()
        statements_after = conn.execute(
            "SELECT count(*) AS n FROM product_source_statements WHERE product_id = %s", (product,)
        ).fetchone()["n"]
        observed = conn.execute(
            """SELECT v.id, v.value, sup.image_observation_id
                 FROM product_value_versions v
                 JOIN product_value_support sup ON sup.value_version_id = v.id
                WHERE v.product_id = %s AND v.field_key = 'category' AND v.state = 'observed'""",
            (product,),
        ).fetchall()
        observation_ids = {r["id"] for r in current_observations(conn, product, "category_level_1")}

    legacy = admin.execute("SELECT count(*) AS n FROM product_facts WHERE product_id = %s", (product,)).fetchone()
    assert shown["value"] == "cat.lighting"
    assert statements_after == statements_before
    assert legacy["n"] == 0
    assert observed and {r["value"] for r in observed} == {"cat.drinkware"}
    assert {r["image_observation_id"] for r in observed} <= observation_ids


# ── unavailable photos, origin precision, silver labels, sample draw, spend stop ──


def test_a_recorded_photo_missing_from_our_copy_is_its_own_state(
        make_tenant, make_product, configure_tenant, admin, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    admin.execute(
        "INSERT INTO product_assets (product_id, asset_type, storage_path) VALUES (%s, 'photo', %s)",
        (product, "invented/path/not-in-copy.jpg"),
    )
    reader = FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer()})

    with session(tenant) as conn:
        outcome = scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-unavailable")
        state = conn.execute(
            "SELECT state FROM image_product_state WHERE product_id = %s", (product,)
        ).fetchone()

    assert outcome.status == "image_unavailable"
    assert (outcome.images_read, outcome.reads_failed) == (0, 0)
    assert reader.requests == []
    assert state["state"] == "image_unavailable"


def test_printed_origin_is_scored_as_precision_only():
    scoring = module("scoring")
    pairs = [  # (stated origin, country named in read text or None)
        ("Testland", "Testland"),
        ("Testland", "Otherland"),
        ("Otherland", None),        # no origin text read: not counted
        ("Thirdland", "thirdland"),  # case does not matter
    ]
    score = scoring.score_precision(pairs)
    assert score.predicted == 3
    assert score.precision == pytest.approx(2 / 3)


def test_a_silver_label_needs_both_silver_models_to_agree():
    scoring = module("scoring")
    nd, nv = scoring.NOT_DETERMINABLE, scoring.NOT_VISIBLE
    assert scoring.silver_label(nv, nv) == nd
    assert scoring.silver_label("look.metal", "look.metal") == "look.metal"
    assert scoring.silver_label("look.metal", "look.plastic") is None
    assert scoring.silver_label("look.metal", nv) is None
    assert scoring.silver_label(scoring.FAILED, scoring.FAILED) is None
    assert scoring.silver_label(scoring.REFUSED, nv) is None


def test_the_even_sample_spreads_across_categories_and_is_reproducible():
    sampling = module("sampling")
    catalogue = (
        [{"id": f"a-{i}", "large": "A", "middle": f"A{i % 4}"} for i in range(100)]
        + [{"id": f"b-{i}", "large": "B", "middle": "B0"} for i in range(10)]
        + [{"id": f"c-{i}", "large": "C", "middle": "C0"} for i in range(2)]
    )
    first = sampling.draw_even(catalogue, per_category=15, seed=7)
    again = sampling.draw_even(catalogue, per_category=15, seed=7)
    other = sampling.draw_even(catalogue, per_category=15, seed=8)

    by_id = {p["id"]: p for p in catalogue}
    large = [by_id[i]["large"] for i in first]
    assert (large.count("A"), large.count("B"), large.count("C")) == (15, 10, 2)
    middles_a = [by_id[i]["middle"] for i in first if by_id[i]["large"] == "A"]
    assert sorted(middles_a.count(m) for m in ("A0", "A1", "A2", "A3")) == [3, 4, 4, 4]
    assert len(set(first)) == len(first)
    assert first == again
    assert first != other


def test_the_run_stops_before_estimated_spend_passes_the_limit():
    spend = module("spend")
    guard = spend.SpendGuard(limit_usd=1.0, prices={"invented-model": (0.75, 3.75)})
    guard.check("invented-model", input_tokens=100_000, output_tokens=100_000)
    guard.record("invented-model", input_tokens=100_000, output_tokens=100_000)
    guard.check("invented-model", input_tokens=100_000, output_tokens=100_000)
    guard.record("invented-model", input_tokens=100_000, output_tokens=100_000)
    assert guard.spent_usd == pytest.approx(0.90)
    with pytest.raises(spend.SpendLimitReached):
        guard.check("invented-model", input_tokens=100_000, output_tokens=100_000)
    with pytest.raises(KeyError):
        guard.check("unpriced-model", input_tokens=1, output_tokens=1)


# ── the retailer's own category tree, read top down; the core attribute set ──


def test_the_category_is_read_top_down_in_the_retailers_own_tree(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant = make_tenant()
    configure_tenant(tenant)
    right, off_branch = make_product(), make_product()
    add_image(tenant, right, RED)
    add_image(tenant, off_branch, GREEN)
    red_bytes = generated_image(RED)

    def level_2(request):
        return {"category": "Desk lamp" if request.image_bytes == red_bytes else "cat.drinkware"}

    reader = FakeReader({STEP_FORM: form_answer(category="cat.lighting", form="form.lamp"),
                         STEP_LEVEL_2: level_2, STEP_ATTRIBUTES: attribute_answer()})
    with session(tenant) as conn:
        for product in (right, off_branch):
            scan(conn, tenant=tenant, product=product, reader=reader, run_key=f"io-run-walk-{product}")
        right_rows = {r["field_key"]: (r["answer_kind"], r["value"]) for r in current_observations(conn, right)
                      if r["field_key"].startswith("category_level_")}
        off_rows = {r["field_key"]: (r["answer_kind"], r["value"], r["original_text"])
                    for r in current_observations(conn, off_branch) if r["field_key"].startswith("category_level_")}

    level_2_requests = [r for r in reader.requests if r.step == STEP_LEVEL_2]
    assert level_2_requests and all(r.allowed_values["category"] == ["cat.lighting.desk"] for r in level_2_requests)
    level_1_requests = [r for r in reader.requests if r.step == STEP_FORM]
    assert "cat.lighting.desk" not in level_1_requests[0].allowed_values["category"]
    assert right_rows == {"category_level_1": ("value", "cat.lighting"),
                          "category_level_2": ("value", "cat.lighting.desk")}
    assert off_rows["category_level_1"] == ("value", "cat.lighting", "cat.lighting")
    assert off_rows["category_level_2"] == ("refused", None, "cat.drinkware")  # not a child of the level above


def test_step_two_always_asks_the_core_set_and_a_category_without_extras_still_reads(
        make_tenant, make_product, configure_tenant, add_image, session):
    tenant, product = make_tenant(), make_product()
    configure_tenant(tenant)
    add_image(tenant, product, BLUE)
    reader = FakeReader({STEP_FORM: form_answer(category="cat.toys", form="form.cup"),
                         STEP_ATTRIBUTES: attribute_answer(battery_cue=["battery.compartment"])})
    with session(tenant) as conn:
        outcome = scan(conn, tenant=tenant, product=product, reader=reader, run_key="io-run-core-set")
        battery = current_observations(conn, product, "battery_cue")

    attributes = [r for r in reader.requests if r.step == STEP_ATTRIBUTES]
    assert len(attributes) == 1
    assert CORE_ATTRIBUTES <= set(attributes[0].allowed_values)
    assert "identity" not in attributes[0].allowed_values  # "cat.toys" has no extra attributes configured
    assert outcome.status == "scanned"
    assert [(r["answer_kind"], r["value"]) for r in battery] == [("value", "battery.compartment")]
