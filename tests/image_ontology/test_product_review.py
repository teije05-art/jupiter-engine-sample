"""Follow one recorded material from a product feed to the comparison a person would read."""
import json
import subprocess
from pathlib import Path

import pytest
from fact_store_helpers import display
from fakes import FakeClock, RecordingTransport, code, sku_page, sku_row
from image_ontology_helpers import (
    STEP_ATTRIBUTES,
    STEP_FORM,
    FakeReader,
    attribute_answer,
    current_observations,
    form_answer,
)
from test_connectors import _connector
from test_feed_and_limits import _limiter

from image_ontology.scanner import ScanSettings, scan_product
from source_pull.pull import run_pull

ROOT = Path(__file__).resolve().parents[2]


def reading(material):
    return FakeReader({STEP_FORM: form_answer(), STEP_ATTRIBUTES: attribute_answer(material_appearance=[material])})


def compare(observation, fact):
    # The sample supplies a two-term dictionary instead of a retailer's material dictionary.
    script = """
        import {readFileSync} from "node:fs";
        import {comparePhotoWithRecord} from "./src/photo_record/photo-record.ts";
        const {observation, fact} = JSON.parse(readFileSync(0, "utf8"));
        const terms = new Map([["look.plastic","plastic"], ["plastic","plastic"],
                               ["look.metal","metal"], ["metal","metal"]]);
        function classify(text) {
            const value = terms.get(text.toLowerCase());
            return {classes: value ? [value] : [], ambiguous: false};
        }
        console.log(JSON.stringify(comparePhotoWithRecord([observation], [fact], classify)));
    """
    data = {"observation": {"field": observation["field_key"], "value": observation["value"],
                            "confidence": float(observation["confidence"]), "imageId": observation["image_id"],
                            "answerKind": observation["answer_kind"]},
            "fact": {"field": fact["field_key"], "value": fact["value"], "source": fact["source_label"]}}
    result = subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", script],
                            cwd=ROOT, input=json.dumps(data), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize(("first", "second", "expected"), [
    ("look.plastic", "look.plastic", "agrees"),
    ("look.metal", "look.metal", "contradicts"),
    ("look.metal", "look.plastic", "not_compared"),
    ("look.metal", None, "not_compared"),
])
def test_review_material(session, make_tenant, make_product, configure_tenant, add_image, first, second, expected):
    tenant, other = make_tenant(), make_tenant()
    product = make_product(code(15), tenant=tenant)
    configure_tenant(tenant)
    image = add_image(tenant, product, (200, 30, 30))
    reply = sku_page([sku_row(code(15), material="Plastic")])
    source = _connector("productFeed", RecordingTransport([(200, {}, reply)]))

    with session(tenant) as conn:
        run_pull(conn, tenant_id=tenant, connector=source, products=[(product, code(15))], limiter=_limiter(FakeClock()))
        original = display(conn, product, "material")
        assert original["value"] == "Plastic"
        settings = ScanSettings(prompt_version="one", processing_version="one",
                                confirm_reader=reading(second) if second else None)
        scan_product(conn, tenant=tenant, product=product, reader=reading(first), run_key="cup", settings=settings)
        observation, = current_observations(conn, product, "material_appearance")
        line, = compare(observation, display(conn, product, "material"))
        assert (line["state"], line["imageId"], line["recordSource"]) == (expected, image, original["source_label"])
        assert line["record"] == "Plastic"
        print(f"Record: Plastic | First: {first} | Second: {second or 'absent'} | Comparison: {line['state']}")

    with session(tenant) as fresh:
        assert display(fresh, product, "material") == original
    with session(other) as separate:
        assert not display(separate, product)
        assert not current_observations(separate, product)


def test_changed_material_preserves_the_original_basis(admin, session, make_tenant, make_product):
    """The next delivery has a new material. A previous assessment must remain explainable."""
    from fact_store_helpers import history
    from rel_helpers import assessment, evidence, passage, position, requirement

    tenant = make_tenant()
    product = make_product(code(16), tenant=tenant)
    clause = passage(admin, "Section M", "Record the material tested for this product.")
    rule = requirement(admin, "SAMPLE-MATERIAL", [clause])
    replies = [(200, {}, sku_page([sku_row(code(16), material=material)])) for material in ("Plastic", "Metal")]
    source = _connector("productFeed", RecordingTransport(replies))
    with session(tenant) as conn:
        def refresh():
            run_pull(conn, tenant_id=tenant, connector=source, products=[(product, code(16))],
                     limiter=_limiter(FakeClock()))

        refresh()
        version = conn.execute("SELECT active_version_id FROM product_active_values "
                               "WHERE product_id=%s AND field_key='material'", (product,)).fetchone()["active_version_id"]
        # A supplied decision, never inferred from the image or the material alone.
        decision = assessment(conn, tenant, position(conn, tenant, product), rule)
        evidence(conn, tenant, decision, "fact_version", version)
        refresh()

    with session(tenant) as conn:
        assert display(conn, product, "material")["value"] == "Metal"
        current, previous = history(conn, product, "material")
        assert (current["value"], previous["value"]) == ("Metal", "Plastic")
        assert current["source_record"] != previous["source_record"]
        assert previous["source_record"].endswith("data[0].productInfo.mainMaterial")
        path = conn.execute("SELECT hop, ref FROM rel_product_path(%s)", (product,)).fetchall()
        assert {r["hop"]: r["ref"] for r in path}["passage"] == str(clause)
        original = next(row["ref"] for row in path if row["hop"] == "evidence")
        assert original == f"fact_version:{version}"
        assert conn.execute("SELECT value FROM product_value_versions WHERE id=%s", (version,)).fetchone()["value"] == "Plastic"
        print("Current material: Metal | Earlier assessment: Plastic | Original source retained")
