from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .observations import version_observations, version_products
from .printed import battery_evidence, manufacture_country

RULES_VERSION = "material-v1"


@dataclass(frozen=True)
class FindingRules:
    countries: Mapping[str, Sequence[str]]
    cell_codes: frozenset[str]
    marking_codes: frozenset[str]
    port_codes: frozenset[str]
    rules_version: str = RULES_VERSION


def _norm(spelling: str) -> str:
    return re.sub(r"\s+", " ", spelling or "").strip().upper()


def canonical_countries(spellings: Iterable[str], aliases: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """One entry per country: its canonical name mapped to all its spellings, the canonical name first.

    ``aliases`` maps a canonical name to its other spellings. A spelling in ``spellings`` (such as the store's
    values) that is a known spelling joins that country; an unknown one is a country of its own.
    """
    index = {_norm(word): canon for canon, alts in aliases.items() for word in [canon, *alts]}
    out: dict[str, list[str]] = {canon: [canon, *alts] for canon, alts in aliases.items()}
    for spelling in spellings:
        if not _norm(spelling):
            continue
        canon = index.get(_norm(spelling))
        if canon is None:
            canon = spelling.strip()
            index[_norm(spelling)] = canon
            out.setdefault(canon, [canon])
        if _norm(spelling) not in {_norm(w) for w in out[canon]}:
            out[canon].append(spelling.strip())
    return {canon: out[canon] for canon in sorted(out, key=lambda c: (-len(c), c))}


def _second_model(cue_rows: list[dict]) -> str:
    details = [r["detail"] or {} for r in cue_rows]
    if any(d.get("confirm_found") for d in details):
        return "agrees"
    if any("confirm_found" in d for d in details):
        return "disagrees"
    if any(d.get("confirm_failed") for d in details):
        return "failed"
    return "not_read"


def product_finding(rows: list[dict], rules: FindingRules) -> dict:
    """The finding for one product from its current value observations (field_key, value, detail, image_id)."""
    texts = [r for r in rows if r["field_key"] == "printed_text"]
    cues = {k: [r["value"] for r in rows if r["field_key"] == k] for k in ("battery_cue", "power_cue")}
    evidence = battery_evidence(cues, [r["value"] for r in texts], cell_codes=set(rules.cell_codes),
                                marking_codes=set(rules.marking_codes), port_codes=set(rules.port_codes))
    country = statement = None
    image = None
    for row in texts:
        country = manufacture_country(row["value"], rules.countries)
        if country:
            statement, image = row["value"], row["image_id"]
            break
    cue_rows = [r for r in rows if r["field_key"] == "battery_cue"]
    second = _second_model(cue_rows) if evidence == "battery" else None
    if image is None:
        evidence_rows = cue_rows or texts or rows
        image = evidence_rows[0]["image_id"] if evidence_rows else None
    spellings = list(dict.fromkeys([country, *rules.countries.get(country, [])])) if country else None
    return {"printed_country": country, "printed_statement": statement, "country_spellings": spellings,
            "battery_evidence": evidence, "second_model": second, "image_id": image}


def record_findings(conn, *, tenant: int, product: int, processing_version: str, rules: FindingRules) -> str:
    """Store the product's finding for one processing version: "written", "updated" or "unchanged"."""
    # The version's own reads: a later run of another version must not blank this version's finding on a rescore.
    rows = version_observations(conn, tenant=tenant, processing_versions=[processing_version], answer_kind="value",
                                product=product)
    finding = product_finding(rows, rules)
    values = (finding["printed_country"], finding["printed_statement"], finding["country_spellings"],
              finding["battery_evidence"], finding["second_model"], finding["image_id"], rules.rules_version)
    existing = conn.execute(
        "SELECT printed_country, printed_statement, country_spellings, battery_evidence, second_model, image_id,"
        " rules_version"
        " FROM image_product_findings WHERE tenant_id = %s AND product_id = %s AND processing_version = %s",
        (tenant, product, processing_version)).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO image_product_findings (tenant_id, product_id, processing_version, printed_country,"
            " printed_statement, country_spellings, battery_evidence, second_model, image_id, rules_version)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", (tenant, product, processing_version, *values))
        return "written"
    if tuple(existing.values()) == values:
        return "unchanged"
    conn.execute(
        "UPDATE image_product_findings SET printed_country = %s, printed_statement = %s, country_spellings = %s,"
        " battery_evidence = %s,"
        " second_model = %s, image_id = %s, rules_version = %s, updated_at = now()"
        " WHERE tenant_id = %s AND product_id = %s AND processing_version = %s",
        (*values, tenant, product, processing_version))
    return "updated"


def record_findings_for_version(conn, *, tenant: int, processing_version: str, rules: FindingRules) -> Counter:
    products = version_products(conn, tenant=tenant, processing_versions=[processing_version])
    return Counter(record_findings(conn, tenant=tenant, product=product, processing_version=processing_version,
                                   rules=rules) for product in products)
