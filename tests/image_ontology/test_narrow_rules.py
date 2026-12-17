from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace

from image_ontology_helpers import NOT_VISIBLE_ANSWER, FakeReader, current_observations, module

STEP_NARROW = "printed_battery"
RED = (200, 30, 30)
COUNTRIES = {"INVENTIA": ["인벤시아", "因文"], "OTHERLAND": ["REPUBLIC OF OTHERLAND"]}
CODES = {"cell": {"battery.cell", "battery.compartment"}, "marking": {"battery.marking"},
         "port": {"power.charging"}}


def narrow_answer(**fields) -> dict:
    base = {"printed_text": [], "battery_cue": NOT_VISIBLE_ANSWER, "power_cue": NOT_VISIBLE_ANSWER}
    base.update(fields)
    return base


def settings(scanner, **extra):
    return scanner.ScanSettings(prompt_version="invented-narrow-prompt-2", processing_version="invented-narrow-2",
                                mode="narrow", battery_signals={"battery_cue": None}, **extra)


def test_origin_counts_only_a_manufacture_statement():
    printed = module("printed")
    def country(text):
        return printed.manufacture_country(text, COUNTRIES)

    assert country("MADE IN INVENTIA") == "INVENTIA"
    assert country("Made by Acme Works in Otherland") == "OTHERLAND"
    assert country("원산지: 인벤시아") == "INVENTIA"
    assert country("제조국 : 인벤시아") == "INVENTIA"
    assert country("Country of origin: Republic of Otherland") == "OTHERLAND"
    assert country("原産国：因文") == "INVENTIA"
    assert country("Designed in Inventia") is None
    assert country("DESIGNED BY ACME IN INVENTIA") is None
    assert country("INVENTIA") is None
    assert country("I love Inventia") is None
    assert country("R&D OTHERLAND") is None
    assert country("MADE IN") is None

    assert printed.printed_kind("MADE IN INVENTIA", "origin") == "origin"
    assert printed.printed_kind("MADE IN INVENTIA", "mark") == "origin"
    assert printed.printed_kind("Designed in Inventia", "origin") == "design"
    assert printed.printed_kind("R&D OTHERLAND", "origin") == "design"
    assert printed.printed_kind("INVENTIA SEOUL", "origin") == "brand"
    assert printed.printed_kind("3+", "age") == "age"


def test_the_narrow_scan_stores_a_country_without_a_manufacture_statement_as_brand_or_design(
        make_tenant, make_product, configure_tenant, add_image, session):
    scanner = module("scanner")
    tenant = make_tenant()
    configure_tenant(tenant)
    product = make_product()
    add_image(tenant, product, RED)
    reader = FakeReader({STEP_NARROW: narrow_answer(printed_text=[
        {"text": "Designed in Inventia", "kind": "origin"}, {"text": "INVENTIA", "kind": "origin"},
        {"text": "Made in Otherland", "kind": "origin"}])})

    with session(tenant) as conn:
        scanner.scan_product(conn, tenant=tenant, product=product, reader=reader, run_key="io-rules-kind",
                             settings=settings(scanner))
        printed = current_observations(conn, product, "printed_text")

    assert {(o["value"], o["detail"]["kind"], o["detail"].get("kind_read")) for o in printed} == {
        ("Designed in Inventia", "design", "origin"), ("INVENTIA", "brand", "origin"),
        ("Made in Otherland", "origin", None)}


def test_a_charging_port_or_the_word_charging_alone_is_a_power_cue_not_a_battery_cue():
    printed = module("printed")

    def evidence(battery=(), power=(), texts=()):
        return printed.battery_evidence({"battery_cue": list(battery), "power_cue": list(power)}, list(texts),
                                        cell_codes=CODES["cell"], marking_codes=CODES["marking"],
                                        port_codes=CODES["port"])

    assert evidence(power=["power.charging"]) == "power"
    assert evidence(battery=["battery.marking"], texts=["Easy USB-C Charging"]) == "power"
    assert evidence(battery=["battery.marking"], texts=["C타입 충전"]) == "power"
    assert evidence(battery=["battery.marking"], texts=["RECHARGEABLE"]) == "battery"
    assert evidence(battery=["battery.marking"], texts=["충전식"]) == "battery"
    assert evidence(battery=["battery.marking"], texts=["AAA건전지 미포함"]) == "battery"
    assert evidence(texts=["Batteries not included"]) == "battery"
    assert evidence(battery=["battery.compartment"], power=["power.charging"]) == "battery"
    assert evidence(battery=["battery.cell"]) == "battery"
    assert evidence(battery=["battery.marking"]) == "undetermined"  # a printed symbol, or text not copied
    assert evidence(texts=["-Cell Phone-"]) == "none"
    assert evidence() == "none"


def test_a_charging_port_alone_asks_no_second_model(make_tenant, make_product, configure_tenant, add_image,
                                                     session, admin):
    scanner = module("scanner")
    tenant = make_tenant()
    configure_tenant(tenant)
    admin.execute("INSERT INTO image_value_list_items (tenant_id, list_key, value_code, label, list_version)"
                  " VALUES (%s, 'power_cue', 'power.charging', 'Charging port', 'invented-lists-1')", (tenant,))
    product = make_product()
    add_image(tenant, product, RED)
    second = FakeReader({STEP_NARROW: narrow_answer(power_cue=["power.charging"])})

    with session(tenant) as conn:
        scanner.scan_product(conn, tenant=tenant, product=product,
                             reader=FakeReader({STEP_NARROW: narrow_answer(power_cue=["power.charging"])}),
                             run_key="io-rules-port", settings=settings(scanner, confirm_reader=second))

    assert second.requests == []


def test_a_rerun_retries_a_failed_product_and_the_run_still_reconciles(
        make_tenant, make_product, configure_tenant, add_image, session):
    scanner, reader_module = module("scanner"), module("reader")
    tenant = make_tenant()
    configure_tenant(tenant)
    product = make_product()
    add_image(tenant, product, RED)

    with session(tenant) as conn:
        first = scanner.scan_product(conn, tenant=tenant, product=product,
                                     reader=FakeReader({STEP_NARROW: reader_module.ReadFailed("429")}),
                                     run_key="io-rules-retry", settings=settings(scanner))
        plain = FakeReader({STEP_NARROW: narrow_answer()})
        skipped = scanner.scan_product(conn, tenant=tenant, product=product, reader=plain,
                                       run_key="io-rules-retry", settings=settings(scanner))
        retried = scanner.scan_product(conn, tenant=tenant, product=product,
                                       reader=FakeReader({STEP_NARROW: narrow_answer()}),
                                       run_key="io-rules-retry", settings=settings(scanner, retry_failed=True))
        again = scanner.scan_product(conn, tenant=tenant, product=product, reader=plain,
                                     run_key="io-rules-retry", settings=settings(scanner, retry_failed=True))
        progress = conn.execute("SELECT status, outcome, attempts FROM image_scan_run_products WHERE run_id = %s",
                                (first.run_id,)).fetchall()
        check = conn.execute("SELECT * FROM image_scan_run_reconciliation WHERE run_id = %s",
                             (first.run_id,)).fetchone()

    assert first.status == "failed"
    assert skipped.status == "skipped" and plain.requests == []  # without retry_failed a failed product stays done
    assert retried.status == "scanned" and retried.run_id == first.run_id
    assert again.status == "skipped"  # a retried product that succeeded is not read a third time
    assert [(r["status"], r["outcome"], r["attempts"]) for r in progress] == [("completed", "scanned", 2)]
    assert check["products_completed"] == 1 and check["images"] == 1
    assert check["reads_recorded"] == 2  # the failed read stays on record
    assert check["reconciles"] is True


class _RateLimitedClient:
    """A stand-in model client: answers 429 a set number of times, then succeeds. No network."""

    def __init__(self, failures: int):
        from google.genai import errors
        self.failures = failures
        self.calls = 0
        self.error = lambda: errors.APIError(429, {"error": {"code": 429, "message": "Resource exhausted"}})
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, **_):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error()
        usage = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, thoughts_token_count=0)
        return SimpleNamespace(text='{"printed_text": []}', usage_metadata=usage)


def test_a_rate_limit_answer_is_retried_with_growing_backoff():
    gemini, reader_module, spend = module("gemini_reader"), module("reader"), module("spend")
    guard = spend.SpendGuard(limit_usd=1.0, prices={"invented-model": (1.0, 1.0)})
    request = reader_module.ReadRequest(image_bytes=b"x", mime_type="image/png", step=STEP_NARROW,
                                        prompt_version="p", allowed_values={})

    waits: list[float] = []
    client = _RateLimitedClient(failures=5)
    reader = gemini.GeminiReader("invented-model", temperature=0.0, guard=guard, client=client,
                                 sleep=waits.append)
    assert reader.read(request)["printed_text"] == []
    assert client.calls == 6 and len(waits) == 5
    assert all(later > earlier for earlier, later in pairwise(waits))

    stubborn = _RateLimitedClient(failures=100)
    reader = gemini.GeminiReader("invented-model", temperature=0.0, guard=guard, client=stubborn,
                                 sleep=lambda _: None)
    try:
        reader.read(request)
    except reader_module.ReadFailed as exc:
        assert "429" in str(exc)
    else:
        raise AssertionError("a rate limit that never clears must end as a failed read")
