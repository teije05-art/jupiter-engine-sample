from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from fakes import (
    RecordingTransport,
    code,
    history_body,
    history_record,
    inspection_body,
    inspection_item,
    sku_page,
    sku_row,
)

KEY = "invented-key"
URLS = {
    "productFeed": "https://sku.configured.invalid/api/list",
    "inspectionRecords": "https://inspection.configured.invalid/api/inspection",
    "labelHistory": "https://history.configured.invalid/api/history",
}


def _connector(endpoint, transport):
    from source_pull.connectors.inspection_records import InspectionConnector
    from source_pull.connectors.label_history import LabelHistoryConnector
    from source_pull.connectors.product_feed import SkuListConnector

    cls = {"productFeed": SkuListConnector, "inspectionRecords": InspectionConnector,
           "labelHistory": LabelHistoryConnector}[endpoint]
    return cls(base_url=URLS[endpoint], api_key=KEY, transport=transport)


def _facts(connector, raw):
    return {f.field: f for f in connector.parse(raw)}


# --- configuration, host, request shape ---------------------------------------------------------

@pytest.mark.parametrize("endpoint", sorted(URLS))
def test_a_connector_calls_only_its_configured_url_with_the_key_header_and_an_eight_character_code(endpoint):
    transport = RecordingTransport([(200, {}, {"success": True, "data": []})])
    _connector(endpoint, transport).fetch(code(42))
    (request,) = transport.requests
    sent, configured = urlsplit(request["url"]), urlsplit(URLS[endpoint])
    assert (sent.scheme, sent.netloc, sent.path) == (configured.scheme, configured.netloc, configured.path)
    assert request["headers"]["Authorization-Key"] == KEY
    assert request["params"] == {"PRODUCT_CODE": code(42)}
    assert len(request["params"]["PRODUCT_CODE"]) == 8 and request["params"]["PRODUCT_CODE"].startswith("0")


def test_configuration_names_a_missing_variable_and_never_falls_back_to_a_built_in_host():
    from source_pull.config import MissingSetting, connectors_from_env

    env = {"SCM_API_KEY": KEY, "SCM_SKU_API_BASE_URL": URLS["productFeed"],
           "SCM_LABEL_HISTORY_API_URL": URLS["labelHistory"]}
    with pytest.raises(MissingSetting) as missing:
        connectors_from_env(env, transport=RecordingTransport([(200, {}, {})]))
    assert missing.value.variable == "SCM_INSPECTION_API_BASE_URL"
    assert KEY not in str(missing.value)

    with pytest.raises(MissingSetting) as no_key:
        connectors_from_env({**env, "SCM_INSPECTION_API_BASE_URL": URLS["inspectionRecords"],
                             "SCM_API_KEY": ""}, transport=RecordingTransport([(200, {}, {})]))
    assert no_key.value.variable == "SCM_API_KEY"

    full = {**env, "SCM_INSPECTION_API_BASE_URL": URLS["inspectionRecords"]}
    connectors = connectors_from_env(full, transport=RecordingTransport([(200, {}, {})]))
    assert {name: c.base_url for name, c in connectors.items()} == URLS


def test_the_feed_is_asked_by_page_and_never_above_a_thousand_rows():
    transport = RecordingTransport([(200, {}, sku_page([], page=2))])
    connector = _connector("productFeed", transport)
    connector.fetch_page(2, 1000)
    assert {k: str(v) for k, v in transport.requests[0]["params"].items()} == {"PAGE": "2", "PAGE_SIZE": "1000"}
    with pytest.raises(ValueError):
        connector.fetch_page(1, 1001)


# --- productFeed ----------------------------------------------------------------------------------

def test_the_sku_reader_reads_product_material_and_the_whole_battery_object():
    battery = {"batteryName": "AA", "batteryQty": 3, "batteryName_2": "LR44", "batteryQty_2": 0,
               "batteryIncluded": "N", "chargerName": "Invented Charger"}
    transport = RecordingTransport([(200, {}, sku_page([sku_row("SP-A", battery=battery, weight=0)]))])
    connector = _connector("productFeed", transport)
    facts = _facts(connector, connector.fetch("SP-A"))
    assert {field: f.value for field, f in facts.items()} == {
        "material": "Invented Felt",
        "battery": "AA × 3",
        "battery_second": "LR44 × 0",  # a zero quantity is what the source says, so it is kept
        "battery_included": "N",
        "battery_charger": "Invented Charger",
        "origin_country": "INVENTIA",
        "hs_code": "0000.00-0000",
        "dimensions": "10*20*30",
        "barcode": "0000000000000",
        "category_path": "Invented > Toys > Small > Small",
    }  # weight 0 means not measured: not stored; no manufacturer from this endpoint
    assert facts["material"].path == "data[0].productInfo.mainMaterial"
    assert facts["battery_second"].path == "data[0].battery.batteryName_2"


def test_an_empty_battery_object_is_no_record_not_no_battery():
    transport = RecordingTransport([(200, {}, sku_page([sku_row("SP-B")]))])
    connector = _connector("productFeed", transport)
    fields = set(_facts(connector, connector.fetch("SP-B")))
    assert not {f for f in fields if f.startswith("battery")}


def test_commercial_fields_are_stripped_from_the_kept_response():
    transport = RecordingTransport([(200, {}, sku_page([sku_row("SP-C")]))])
    raw = _connector("productFeed", transport).fetch("SP-C")
    row = raw.body["data"][0]
    assert not {"listPrice", "averageSales", "inventory"} & set(row)
    assert raw.stripped_keys == ["averageSales", "inventory", "listPrice"]
    assert row["productInfo"]["mainMaterial"] == "Invented Felt"  # everything else is kept as received


def test_a_sku_answer_without_rows_is_empty():
    transport = RecordingTransport([(200, {}, {"success": True, "pagination": {"hasNext": False}, "data": []})])
    assert _connector("productFeed", transport).fetch("SP-D").outcome == "empty"


# --- inspectionRecords ---------------------------------------------------------------------------

def test_the_inspection_reader_reads_every_act_texture_and_age_and_never_the_vendor():
    inspections = [
        {"inspectionAct": "어린이제품", "inspectionGroup": "Invented", "inspectionContent": "Invented||INVENTED-CERT-1||",
         "inspectionUrl": "https://configured.invalid/print"},
        {"inspectionAct": "전자파", "inspectionGroup": None, "inspectionContent": "Invented||INVENTED-REPORT-2||",
         "inspectionUrl": "https://configured.invalid/print"},
    ]
    body = inspection_body("SP-E", items=[inspection_item("SP-E", texture="Invented Resin", inspections=inspections)])
    transport = RecordingTransport([(200, {}, body)])
    connector = _connector("inspectionRecords", transport)
    raw = connector.fetch("SP-E")
    facts = _facts(connector, raw)
    assert raw.outcome == "answered"  # no "success" key on a successful answer, and that is not a failure
    assert raw.body == body  # every item and every nested inspection is kept
    assert {field: f.value for field, f in facts.items()} == {
        "scm_inspection_act": "어린이제품; 전자파",
        "material": "Invented Resin",
        "intended_age": "8세 이상",
    }
    values = {f.value for f in facts.values()}
    assert "Invented Vendor Co" not in values and "Invented Importer" not in values
    assert facts["material"].path == "items[0].surfaceMaterial"


def test_an_inspection_without_texture_states_no_material():
    transport = RecordingTransport([(200, {}, inspection_body("SP-F"))])
    connector = _connector("inspectionRecords", transport)
    assert "material" not in _facts(connector, connector.fetch("SP-F"))


@pytest.mark.parametrize(("status", "headers", "body", "outcome", "retry_after"), [
    (200, {}, {"success": False, "message": "no data"}, "failed", None),
    (200, {}, {"productCode": "SP-G", "items": []}, "empty", None),
    (200, {}, {"success": False, "message": "Rate limit exceeded", "retry_after": 20}, "failed", 20),
    (429, {"Retry-After": "30"}, "", "failed", 30),
    (503, {}, "", "failed", None),
    (200, {}, "<html>not json</html>", "failed", None),
], ids=["no-qualifying-record", "no-items", "rate-limit-in-body", "http-429", "http-503", "unparseable"])
def test_inspection_outcomes(status, headers, body, outcome, retry_after):
    transport = RecordingTransport([(status, headers, body)])
    raw = _connector("inspectionRecords", transport).fetch("SP-G")
    assert raw.outcome == outcome
    assert (raw.retry_after is None) == (retry_after is None)
    if retry_after is not None:
        assert raw.retry_after >= retry_after


# --- labelHistory ------------------------------------------------------------------------------

def test_history_keeps_every_record_in_idx_order_and_final_approval_is_not_latest():
    records = [history_record(30, status="F"), history_record(10, status="F"), history_record(40, status="R",
                                                                                             final=None)]
    transport = RecordingTransport([(200, {}, history_body(records))])
    connector = _connector("labelHistory", transport)
    raw = connector.fetch("SP-H")
    kept = connector.records(raw)
    assert [r["seq"] for r in kept] == [10, 30, 40]
    assert kept[-1]["approvalStatus"] == "R"  # the latest record is not a final approval
    assert connector.parse(raw) == []  # history states no product fact
    assert all(r["artworkFiles"].startswith("https://") for r in kept)  # links recorded as links
    assert len(transport.requests) == 1  # and never fetched
