"""Each inspection can contribute a material and age. Keep references to another
record for inspection, but do not use them as a material. Listing a law in a
source record is separate from deciding whether it applies to the product.
"""
from __future__ import annotations

import re

from source_pull.connector import ParsedFact, RawResponse
from source_pull.connectors._base import EndpointConnector, text

NO_LETTERS = "no letters"
REFERS_TO_A_CODE = "refers to another code"
REFERS_TO_THE_INSPECTION = "refers to the inspection"

# A product code (any token holding a digit) and the words that only point at another record: 이전/전/기존
# (previous, existing), 코드 (code), 와/과 (with), 동일/같음/상동 (same), "same as". What is left after
# removing them, if it has no letters, named no material.
_CODE = re.compile(r"[0-9A-Za-z-]*[0-9][0-9A-Za-z-]*")
_REFERENCE_WORDS = re.compile(r"이전|기존|코드|동일|같음|같다|상동|same\s+as|same|\b전|와|과", re.IGNORECASE)
_SAME = re.compile(r"동일|같음|같다|상동|same", re.IGNORECASE)
# The words that point at a record without naming a material: 참조/참고/see/refer (see), 내용/contents (the
# contents of), 검사/식검/inspection (the inspection, the food inspection). A product code reference names the
# previous or existing code, or a code itself; anything else that is only these words points at the inspection.
_POINTER_WORDS = re.compile(r"참조|참고|내용|검사|식검|\b(?:see|refer(?:ence)?|inspection|contents?)\b", re.IGNORECASE)
_CODE_WORDS = re.compile(r"이전|기존|코드|동일|같음|같다|상동|same|[0-9]{4,}", re.IGNORECASE)


def material_set_aside(value: str) -> str | None:
    """Why an inspection ``texture`` is not a material value, or None when it names a material."""
    if not any(ch.isalpha() for ch in value):
        return NO_LETTERS
    if _SAME.search(value):
        rest = _REFERENCE_WORDS.sub(" ", _CODE.sub(" ", value))
        if not any(ch.isalpha() for ch in rest):
            return REFERS_TO_A_CODE
    rest = _POINTER_WORDS.sub(" ", _REFERENCE_WORDS.sub(" ", _CODE.sub(" ", value)))
    if _POINTER_WORDS.search(value) and not any(ch.isalpha() for ch in rest):
        return REFERS_TO_A_CODE if _CODE_WORDS.search(value) else REFERS_TO_THE_INSPECTION
    return None


_SET_ASIDE = {"material": material_set_aside}

_AGE_BANDS = [re.compile(p) for p in (r"^(\d+)\s*\+$", r"^(\d+)\s*세\s*이상$",
                                      r"^(?:for\s+)?ages?\s+(\d+)\s+and\s+(?:up|older|over)$",
                                      r"^(\d+)\s+years?\s+and\s+(?:older|up|over)$", r"^(?:above|over)\s+(\d+)$")]


def age_band(value: str) -> int | None:
    folded = " ".join(value.split()).strip().lower()
    for pattern in _AGE_BANDS:
        if (found := pattern.match(folded)) is not None:
            return int(found.group(1))
    return None


def _one_value(items: list, key: str, field: str | None = None) -> tuple[str, str] | None:
    """The value of ``key`` across items: one value with its path, or all distinct values sorted."""
    keep = _SET_ASIDE.get(field, lambda value: None)
    found = [(i, value) for i, item in enumerate(items) if isinstance(item, dict)
             if (value := text(item.get(key))) is not None and keep(value) is None]
    distinct = sorted({value for _, value in found})
    if not distinct:
        return None
    if field == "intended_age" and len({age_band(value) for value in distinct}) == 1 \
            and age_band(distinct[0]) is not None:
        return found[0][1], f"items[{found[0][0]}].{key}"  # one band in different words: the first record's
    if len(distinct) == 1:
        return distinct[0], f"items[{found[0][0]}].{key}"
    return "; ".join(distinct), f"items[*].{key}"


class InspectionConnector(EndpointConnector):
    endpoint = "inspectionRecords"
    source_system = "scm_inspection"
    carries = frozenset({"scm_inspection_act", "material", "intended_age"})
    record_key = "items"
    no_record_messages = frozenset({"No record for this product."})

    def parse(self, raw: RawResponse) -> list[ParsedFact]:
        items = self._records(raw.body or {})
        facts: list[ParsedFact] = []
        acts = sorted({act for item in items if isinstance(item, dict)
                       for inspection in (item.get("inspections") or []) if isinstance(inspection, dict)
                       if (act := text(inspection.get("inspectionAct"))) is not None})
        if acts:
            facts.append(ParsedFact(field="scm_inspection_act", value="; ".join(acts),
                                    path="items[*].inspections[*].inspectionAct"))
        for field, key in (("material", "surfaceMaterial"), ("intended_age", "userAge")):
            if (found := _one_value(items, key, field)) is not None:
                facts.append(ParsedFact(field=field, value=found[0], path=found[1]))
        return facts

    def set_aside(self, raw: RawResponse) -> list[tuple[str, str]]:
        """(field, reason) for each record value read as no value of that field; distinct, in record order."""
        out: list[tuple[str, str]] = []
        for item in self._records(raw.body or {}):
            if not isinstance(item, dict):
                continue
            value = text(item.get("surfaceMaterial"))
            reason = material_set_aside(value) if value is not None else None
            if reason and ("material", reason) not in out:
                out.append(("material", reason))
        return out
