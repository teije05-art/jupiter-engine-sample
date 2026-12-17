from __future__ import annotations

import pytest
from fact_store_helpers import display, record_statement
from fakes import FakeClock, RecordingTransport, code, inspection_body, inspection_item, sku_page, sku_row
from test_connectors import KEY, URLS


def _inspection(answers):
    from source_pull.connectors.inspection_records import InspectionConnector

    return InspectionConnector(base_url=URLS["inspectionRecords"], api_key=KEY,
                               transport=RecordingTransport(answers))


def _sku(answers):
    from source_pull.connectors.product_feed import SkuListConnector

    return SkuListConnector(base_url=URLS["productFeed"], api_key=KEY, transport=RecordingTransport(answers))


def _limiter():
    from source_pull.rate_limit import RateLimiter

    clock = FakeClock()
    return RateLimiter(clock=clock.time, sleep=clock.sleep)


NOT_A_MATERIAL = [
    ("-", "no letters"),
    ("—", "no letters"),
    ("100%", "no letters"),
    ("이전코드와 동일", "refers to another code"),
    ("전코드와동일", "refers to another code"),
    ("기존과 동일", "refers to another code"),
    (f"{code(91)} 동일", "refers to another code"),
    (f"{code(91)},{code(92)} 동일", "refers to another code"),
    (f"Same as {code(93)}", "refers to another code"),
    ("검사내용참조", "refers to the inspection"),
    ("식검내용", "refers to the inspection"),
    ("검사1참조", "refers to the inspection"),
    ("See inspection contents", "refers to the inspection"),
    ("이전코드 내용참조", "refers to another code"),
    ("이전코드 참고", "refers to another code"),
    ("참고코드와 동일", "refers to another code"),
]


@pytest.mark.parametrize(("texture", "reason"), NOT_A_MATERIAL)
def test_an_inspection_texture_that_names_no_material_is_set_aside(texture, reason):
    connector = _inspection([(200, {}, inspection_body("SP-M", items=[inspection_item("SP-M", texture=texture)]))])
    raw = connector.fetch("SP-M")
    assert "material" not in {f.field for f in connector.parse(raw)}
    assert connector.set_aside(raw) == [("material", reason)]
    assert raw.body["items"][0]["surfaceMaterial"] == texture  # the raw response is kept as received


@pytest.mark.parametrize("texture", ["면 100%", "폴리에스터 65%, 면 35%", "Invented Resin", "PP, 스틸", "내용물: 면",
                                     "Seersucker"])
def test_an_inspection_texture_that_names_a_material_is_read(texture):
    connector = _inspection([(200, {}, inspection_body("SP-N", items=[inspection_item("SP-N", texture=texture)]))])
    raw = connector.fetch("SP-N")
    assert {f.field: f.value for f in connector.parse(raw)}["material"] == texture
    assert connector.set_aside(raw) == []


def test_a_set_aside_texture_does_not_hide_a_real_one_in_another_record():
    items = [inspection_item("SP-O", texture="이전코드와 동일"), inspection_item("SP-O", idx=2, texture="Invented Felt")]
    connector = _inspection([(200, {}, inspection_body("SP-O", items=items))])
    raw = connector.fetch("SP-O")
    assert {f.field: f.value for f in connector.parse(raw)}["material"] == "Invented Felt"
    assert connector.set_aside(raw) == [("material", "refers to another code")]


def test_the_sku_master_ranks_above_the_inspection_for_material(session, make_tenant, make_product):
    from source_pull.pull import ensure_source_precedence, run_pull

    tenant, product = make_tenant(), make_product()
    sku_code = code(81)
    limiter = _limiter()
    with session(tenant) as conn:
        ensure_source_precedence(conn, tenant)
        run_pull(conn, tenant_id=tenant, products=[(product, sku_code)], limiter=limiter,
                 connector=_sku([(200, {}, sku_page([sku_row(sku_code, material="Invented Felt")]))]))
        run_pull(conn, tenant_id=tenant, products=[(product, sku_code)], limiter=limiter,
                 connector=_inspection([(200, {}, inspection_body(sku_code, items=[
                     inspection_item(sku_code, texture="인벤티드 펠트")]))]))
        shown = display(conn, product, "material")
        stated = conn.execute("SELECT source_system FROM product_source_statements WHERE product_id = %s "
                              "AND field_key = 'material' ORDER BY id", (product,)).fetchall()
    assert (shown["value"], shown["value_kind"]) == ("Invented Felt", "value")
    assert [r["source_system"] for r in stated] == ["scm", "scm_inspection"]  # both kept


def test_a_tenant_that_already_ranks_material_keeps_its_own_order(session, make_tenant, make_product, precedence):
    from source_pull.pull import ensure_source_precedence, run_pull

    tenant, product = make_tenant(), make_product()
    precedence(tenant, "material", "scm_inspection", 50)
    sku_code = code(82)
    limiter = _limiter()
    with session(tenant) as conn:
        ensure_source_precedence(conn, tenant)
        ranks = conn.execute("SELECT source_system, rank FROM fact_source_precedence WHERE tenant_id = %s",
                             (tenant,)).fetchall()
        assert [(r["source_system"], r["rank"]) for r in ranks] == [("scm_inspection", 50)]
        run_pull(conn, tenant_id=tenant, products=[(product, sku_code)], limiter=limiter,
                 connector=_sku([(200, {}, sku_page([sku_row(sku_code, material="Invented Felt")]))]))
        run_pull(conn, tenant_id=tenant, products=[(product, sku_code)], limiter=limiter,
                 connector=_inspection([(200, {}, inspection_body(sku_code, items=[
                     inspection_item(sku_code, texture="인벤티드 펠트")]))]))
        shown = display(conn, product, "material")
    assert shown["value"] == "인벤티드 펠트"


@pytest.mark.parametrize(("first", "second"), [
    ("Plastic, Metal", "plastic metal"),
    ("Plastic + Metal", "PLASTIC/METAL"),
    ("Invented-Felt", "invented felt."),
    ("면 100%", "면100"),
])
def test_material_differing_only_in_case_spaces_or_punctuation_is_one_value(
        session, make_tenant, make_product, first, second):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="material", value=first,
                         source_system="scm", source_name="SCM")
        record_statement(conn, tenant=tenant, product=product, field="material", value=second,
                         source_system="erp", source_name="ERP")
        shown = display(conn, product, "material")
        again = conn.execute(
            "SELECT outcome FROM fact_write_statement(p_tenant => %s, p_product => %s, p_field => 'material', "
            "p_value => %s, p_kind => 'value', p_state => 'stated', p_source_system => 'scm', "
            "p_source_name => 'SCM', p_source_record => 'invented', p_source_date => NULL, p_run => NULL)",
            (tenant, product, second)).fetchone()["outcome"]
    assert shown["value_kind"] == "value"
    assert again == "unchanged"


def test_a_different_word_is_still_a_different_material(session, make_tenant, make_product):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="material", value="Invented Felt",
                         source_system="scm", source_name="SCM")
        record_statement(conn, tenant=tenant, product=product, field="material", value="Invented Wool",
                         source_system="erp", source_name="ERP")
        shown = display(conn, product, "material")
    assert shown["value_kind"] == "conflicting"


def test_punctuation_still_counts_outside_material(session, make_tenant, make_product):
    tenant, product = make_tenant(), make_product()
    with session(tenant) as conn:
        record_statement(conn, tenant=tenant, product=product, field="weight", value="1.5",
                         source_system="scm", source_name="SCM")
        record_statement(conn, tenant=tenant, product=product, field="weight", value="15",
                         source_system="erp", source_name="ERP")
        shown = display(conn, product, "weight")
    assert shown["value_kind"] == "conflicting"
