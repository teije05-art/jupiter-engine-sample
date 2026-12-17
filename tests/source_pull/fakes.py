from __future__ import annotations

from datetime import UTC, datetime

CALLED_AT = datetime(2030, 3, 1, 9, 0, tzinfo=UTC)


class ScriptedConnector:
    """A connector whose answers are scripted per product code.

    ``script[code]`` is a list of outcomes, one per call: ("answered", body), ("empty", None) or
    ("failed", "error text"). ``facts(body)`` turns an answered body into (field, value, kind, path)
    tuples; by default every key of the body is a field read from the path of the same name.
    """

    def __init__(self, *, source_system="scm", endpoint="productFeed", carries=("material",), script=None,
                 facts=None):
        self.source_system = source_system
        self.endpoint = endpoint
        self.carries = frozenset(carries)
        self.script = {code: list(outcomes) for code, outcomes in (script or {}).items()}
        self._facts = facts or (lambda body: [(k, v, "value", k) for k, v in body.items()])
        self.calls: list[str] = []

    def fetch_for_product(self, code):
        from source_pull.connector import RawResponse

        self.calls.append(code)
        outcome, payload = self.script[code].pop(0)
        if outcome == "answered":
            return RawResponse(outcome="answered", http_status=200, body=payload, called_at=CALLED_AT, error=None)
        if outcome == "empty":
            return RawResponse(outcome="empty", http_status=200, body={"success": False}, called_at=CALLED_AT,
                               error=None)
        return RawResponse(outcome="failed", http_status=503, body=None, called_at=CALLED_AT, error=payload)

    def parse(self, raw):
        from source_pull.connector import ParsedFact

        return [ParsedFact(field=f, value=v, kind=k, path=p) for f, v, k, p in self._facts(raw.body)]


class FakeClock:
    """Monotonic seconds that only move when the limiter sleeps."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.0)


class RecordingTransport:
    """An HTTP transport that answers from a script and records every request.

    ``answers`` is a list of (status, headers, body) consumed in order; ``body`` is a dict (sent as
    JSON) or a string (sent as is). The last answer repeats when the script runs out. ``clock``, when
    given, stamps each request so tests can check the spacing the limiter enforces.
    """

    def __init__(self, answers, clock=None):
        self.answers = list(answers)
        self.clock = clock
        self.requests: list[dict] = []

    def get(self, url, *, params, headers, timeout):
        import json

        from source_pull.transport import HttpResult

        self.requests.append({"url": url, "params": dict(params), "headers": dict(headers),
                              "at": self.clock.time() if self.clock else None})
        status, response_headers, body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        return HttpResult(status=status, headers=dict(response_headers), text=text)


def code(n: int) -> str:
    """An invented product code: eight characters with leading zeros, built at run time."""
    return str(n).zfill(8)


def sku_row(sku, *, material="Invented Felt", battery=None, weight=0, standards="10*20*30", origin="INVENTIA",
            hs_code="0000.00-0000", category="Invented > Toys > Small > Small", barcode="0000000000000"):
    """One productFeed ``data[]`` row, with the commercial fields the real feed also returns."""
    empty_battery = dict.fromkeys(("batteryCode", "batteryName", "batteryQty", "batteryCode_2", "batteryName_2",
                                   "batteryQty_2", "batteryIncluded", "chargerCode", "chargerName"))
    return {
        "productCode": sku, "skuNameKor": "Invented name", "skuNicknameKor": "Invented", "skuNameEng": "Invented",
        "skuType": {"code": "01", "name": "product"}, "barcode": barcode, "packQTY_1": 1, "shippingUnit": 1,
        "listPrice": 1000, "averageSales": 900, "status": {"code": "0", "name": "active"},
        "category": {"path": category, "largeName": "Toys", "middleName": "Small", "smallName": "Small"},
        "display": {"code": "000", "name": "Invented"},
        "inventory": {"systemQty": 5, "physicalQty": 5},
        "imageUrl": None,
        "productInfo": {"hsCode": hs_code, "weight": weight, "size": standards, "mainMaterial": material,
                        "expirationManaged": "N"},
        "exportInfo": {"exportYnCode": "00"},
        "origin": {"madeCode": "2", "madeName": "abroad", "nationCode": "99", "countryName": origin},
        "battery": {**empty_battery, **(battery or {})},
    }


def sku_page(rows, *, page=1, page_size=1000, total=None, has_next=False):
    return {"success": True,
            "pagination": {"page": page, "pageSize": page_size, "totalCount": total or len(rows),
                           "hasNext": has_next},
            "data": rows}


def inspection_body(product_code, *, items=None):
    """A inspectionRecords answer: no ``success`` key when it succeeds."""
    return {"productCode": product_code, "items": items if items is not None else [inspection_item(product_code)]}


def inspection_item(product_code, *, idx=1, texture=None, use_age="8세 이상", vendor="Invented Vendor Co",
                    inspections=None):
    return {
        "seq": idx, "productCode": product_code, "productName": "Invented", "vendorName": vendor, "importerName": "Invented Importer",
        "originCountry": "Inventia", "surfaceMaterial": texture, "userAge": use_age,
        "warning1": "Invented warning", "warning2": None, "filedir": None,
        "inspections": inspections if inspections is not None else [
            {"inspectionAct": "어린이제품", "inspectionGroup": "Invented middle",
             "inspectionContent": "Invented||INVENTED-CERT-1||", "inspectionUrl": "https://configured.invalid/print"}],
    }


def history_body(records):
    return {"success": True, "data": records}


def history_record(idx, *, status="F", final="2030.01.02", files="https://configured.invalid/files/a.ai"):
    return {"seq": idx, "creationDate": "2030.01.01", "productCode": "invented", "mediumCategory": "G0",
            "approvalStatus": status, "finalApprovalDate": final, "lastUpdatedDate": final,
            "artworkFiles": files, "recordUrl": "https://configured.invalid/prodlist"}
