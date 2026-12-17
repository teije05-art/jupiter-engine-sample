"""productFeed: the SKU master, by product code or as a feed by page.

Commercial fields (price, sales, inventory) are removed before the response is kept. Weight 0 means not
measured and is not stored. The whole battery object is per-product facts; an all-null object is no
record, not "no battery". Nothing here is ever a manufacturer.
"""
from __future__ import annotations

from source_pull.connector import ParsedFact, RawResponse
from source_pull.connectors._base import EndpointConnector, text

MAX_PAGE_SIZE = 1000


def _battery(name, qty) -> str | None:
    name = text(name)
    if name is None:
        return None
    return name if qty is None or text(qty) is None else f"{name} × {qty}"


class SkuListConnector(EndpointConnector):
    endpoint = "productFeed"
    source_system = "scm"
    carries = frozenset({"category_path", "origin_country", "hs_code", "weight", "dimensions", "barcode",
                         "material", "battery", "battery_second", "battery_included", "battery_charger"})
    record_key = "data"
    stripped = ("listPrice", "averageSales", "inventory", "salePrice")

    def fetch_page(self, page: int, page_size: int = MAX_PAGE_SIZE) -> RawResponse:
        if not 1 <= int(page_size) <= MAX_PAGE_SIZE:
            raise ValueError(f"PAGE_SIZE is 1 to {MAX_PAGE_SIZE}")
        return self._get({"PAGE": int(page), "PAGE_SIZE": int(page_size)})

    def codes(self, raw: RawResponse) -> list[str]:
        return [text(row.get("productCode")) for row in self._records(raw.body or {}) if isinstance(row, dict)]

    def parse(self, raw: RawResponse) -> list[ParsedFact]:
        facts: list[ParsedFact] = []
        for i, row in enumerate(self._records(raw.body or {})):
            if not isinstance(row, dict):
                continue
            code = text(row.get("productCode"))
            info = row.get("productInfo") or {}
            origin = row.get("origin") or {}
            category = row.get("category") or {}
            battery = row.get("battery") or {}
            weight = info.get("weight")
            candidates = [
                ("category_path", category.get("path"), "category.path"),
                ("origin_country", origin.get("countryName"), "origin.countryName"),
                ("hs_code", info.get("hsCode"), "productInfo.hsCode"),
                ("weight", None if weight in (0, 0.0, "0") else weight, "productInfo.weight"),
                ("dimensions", info.get("size"), "productInfo.size"),
                ("barcode", row.get("barcode"), "barcode"),
                ("material", info.get("mainMaterial"), "productInfo.mainMaterial"),
                ("battery", _battery(battery.get("batteryName"), battery.get("batteryQty")),
                 "battery.batteryName"),
                ("battery_second", _battery(battery.get("batteryName_2"), battery.get("batteryQty_2")),
                 "battery.batteryName_2"),
                ("battery_included", battery.get("batteryIncluded"), "battery.batteryIncluded"),
                ("battery_charger", battery.get("chargerName"), "battery.chargerName"),
            ]
            for field, value, path in candidates:
                if (value := text(value)) is not None:
                    facts.append(ParsedFact(field=field, value=value, path=f"data[{i}].{path}", code=code))
        return facts
