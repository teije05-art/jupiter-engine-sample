"""Controlled value lists and snapping answers to them after the call."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

NOT_VISIBLE_WORDS = {"not visible", "not_visible", "notvisible", "none visible", "cannot see", "unknown", "n/a"}


@dataclass(frozen=True)
class ValueList:
    list_key: str
    items: dict[str, str]  # value code -> label
    retailer_terms: dict[str, str] = field(default_factory=dict)  # retailer wording -> value code
    list_version: str = ""


@dataclass(frozen=True)
class Snapped:
    answer_kind: str  # value | not_visible | refused
    value: str | None
    original_text: str


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    return re.sub(r"[\s\-_/.,:;]+", "", text)


def snap(value_list: ValueList, answer) -> Snapped:
    original = "" if answer is None else str(answer)
    key = normalise(original)
    if not key or key in {normalise(w) for w in NOT_VISIBLE_WORDS}:
        return Snapped("not_visible", None, original)
    if original.strip() in value_list.items:
        return Snapped("value", original.strip(), original)
    for code, label in value_list.items.items():
        if key == normalise(code) or key == normalise(label):
            return Snapped("value", code, original)
    for term, code in value_list.retailer_terms.items():
        if key == normalise(term) and code in value_list.items:
            return Snapped("value", code, original)
    return Snapped("refused", None, original)


def load_value_lists(conn, tenant: int) -> dict[str, ValueList]:
    items: dict[str, dict[str, str]] = {}
    versions: dict[str, str] = {}
    for row in conn.execute(
        "SELECT list_key, value_code, label, list_version FROM image_value_list_items WHERE tenant_id = %s"
        " ORDER BY list_key, value_code", (tenant,)
    ).fetchall():
        items.setdefault(row["list_key"], {})[row["value_code"]] = row["label"]
        versions[row["list_key"]] = row["list_version"]
    terms: dict[str, dict[str, str]] = {}
    for row in conn.execute(
        "SELECT list_key, retailer_term, value_code FROM image_retailer_terms WHERE tenant_id = %s", (tenant,)
    ).fetchall():
        terms.setdefault(row["list_key"], {})[row["retailer_term"]] = row["value_code"]
    return {key: ValueList(key, vals, terms.get(key, {}), versions.get(key, "")) for key, vals in items.items()}


def load_category_attributes(conn, tenant: int) -> dict[str, list[str]]:
    """The extra attributes each category is asked.

    Under an active category mapping: the rows of the tenant's active trait list, if that list was derived
    from the active mapping version; a proposed or retired list, or one made for another mapping version, is
    never asked. Rows written without a version are the tenant's own configuration: they apply while there is
    no active mapping version, or (with a mapping version of their own) no active trait list.
    """
    out: dict[str, list[str]] = {}
    for row in conn.execute(
        "WITH mapping AS (SELECT v.mapping_version FROM image_category_mapping_versions v"
        "  WHERE v.tenant_id = %(t)s AND v.status = 'active'),"
        " traits AS (SELECT l.trait_list_version FROM image_category_trait_lists l, mapping m"
        "  WHERE l.tenant_id = %(t)s AND l.status = 'active' AND l.mapping_version = m.mapping_version)"
        " SELECT a.category_code, a.attribute_key FROM image_category_attributes a WHERE a.tenant_id = %(t)s"
        " AND a.mapping_version = COALESCE((SELECT mapping_version FROM mapping), 'unversioned')"
        " AND a.trait_list_version = COALESCE((SELECT trait_list_version FROM traits), 'unversioned')"
        " ORDER BY a.category_code, a.attribute_key", {"t": tenant}
    ).fetchall():
        out.setdefault(row["category_code"], []).append(row["attribute_key"])
    return out
