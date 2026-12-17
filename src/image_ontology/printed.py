from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# A manufacture statement, after which the country is named.
_MANUFACTURE = re.compile(
    r"\b(?:made|manufactured|produced|assembled)\s+(?:by\b[^,;\n]{0,40}?\s)?in\b"
    r"|\bproduct\s+of\b|\bcountry\s+of\s+(?:origin|manufacture)\b|\borigin\s*:"
    r"|\bhergestellt\s+in\b|\bfabriqu[ée]\s+en\b|\bhecho\s+en\b"
    r"|제조국가?|원산지|생산국|제조\s*국"
    r"|原産国|原产国|原产地|原產地|産地|产地|產地|生産国|生产国|製造国|制造国",
    re.IGNORECASE,
)
_MATERIAL = (r"(?!\s*의?\s*(?:종이|펄프|원단|직물|천|면|순면|가죽|원목|목재|나무|원사|양모|잉크|소재|원료|재료)(?![가-힣]))"
             r"(?!\s*の?\s*(?:紙|纸|生地|布|革|皮革|綿|棉|木材|インク|墨水|素材|原料))")
# "<country> 製" / "<country>制造" / "<country>산": the statement follows the country.
_SUFFIX = r"\s*(?:製|制造|製造|产|産|산)(?![가-힣])" + _MATERIAL
_DESIGN = re.compile(r"\bdesign(?:ed)?\b|\br\s*&\s*d\b|디자인|기획|设计|設計|デザイン", re.IGNORECASE)

_BATTERY_WORDS = re.compile(
    r"\bbatter(?:y|ies)\b|\bbatt\b|\b(?:button|coin)\s+cells?\b|\balkaline\b"
    r"|\b(?:lr|cr|sr|ag)\d{2,4}(?!\d)"
    r"|\blithium\b|\bli-?(?:ion|po)\b|\blipo\b|\brechargeable\b|\bmah\b"
    r"|건전지|배터리|충전식|충전지|리튬|알카라인|電池|电池|充電式|充电式",
    re.IGNORECASE,
)
# A size token (AA, AAA, 9V, LR44, CR2032 ...) alone is ordinary text ("Grade AA quality"); it counts beside a
# count of cells ("AAA × 3", "2 x AA", "AAA 2개"). Beside battery wording the wording already counts. C and D are
# left to the wording: "D x 4" is as likely a dimension.
_SIZE = r"(?:a{2,4}|9\s?v|(?:lr|cr|sr|ag)\s?\d{2,4})"
_SIZE_COUNT = re.compile(
    rf"\b{_SIZE}\s*[×x*]\s*\d+\b|\b\d+\s*[×x*]\s*{_SIZE}\b|\b{_SIZE}\s*\d+\s*(?:개|ea\b|pcs\b)",
    re.IGNORECASE,
)
_CHARGING_WORDS = re.compile(r"\bcharg(?:e|er|ing)\b|충전|充電|充电", re.IGNORECASE)


def _country_pattern(country: str, aliases: Iterable[str]) -> list[str]:
    out = []
    for word in [country, *aliases]:
        escaped = re.escape(word)
        out.append(rf"(?<![A-Za-z]){escaped}(?![A-Za-z])" if word.isascii() else escaped)
    return out


def manufacture_country(text: str, countries: Mapping[str, Iterable[str]]) -> str | None:
    """The country a manufacture statement in ``text`` names, or None when there is no such statement.

    ``countries`` maps a country to its other printed spellings. The nearest country after the statement wins.
    """
    text = text or ""
    best: tuple[int, str] | None = None
    for statement in _MANUFACTURE.finditer(text):
        tail = text[statement.end():]
        for country, aliases in countries.items():
            for pattern in _country_pattern(country, aliases):
                found = re.search(pattern, tail, re.IGNORECASE)
                if found and found.start() <= 60 and (best is None or found.start() < best[0]):
                    best = (found.start(), country)
        if best:
            return best[1]
    for country, aliases in countries.items():
        for pattern in _country_pattern(country, aliases):
            if re.search(pattern + _SUFFIX, text, re.IGNORECASE):
                return country
    return None


# "<country>산" and "<country>製" with a country's usual Korean or Chinese name (not any word ending in 산).
_COUNTRY_SUFFIX = re.compile(
    r"(?:국|중국|한국|일본|베트남|대만|미국|독일|태국|인도네시아|인도|필리핀|말레이시아|캄보디아|방글라데시|이탈리아|"
    r"프랑스|영국|스페인|터키|멕시코)산(?![가-힣])" + _MATERIAL
    + r"|(?:中国|中國|日本|韓国|韩国|台湾|台灣|越南)(?:製|制造|製造)" + _MATERIAL)


def is_manufacture_statement(text: str) -> bool:
    return bool(_MANUFACTURE.search(text or "")) or bool(_COUNTRY_SUFFIX.search(text or ""))


def printed_kind(text: str, kind_read: str | None) -> str | None:
    """The kind to store: origin only for a manufacture statement; an origin read without one is design or brand."""
    if is_manufacture_statement(text) and re.search(r"[A-Za-z가-힣一-龥]", _MANUFACTURE.sub("", text or "")):
        return "origin"
    if kind_read == "origin":
        return "design" if _DESIGN.search(text or "") else "brand"
    return kind_read


def battery_evidence(cues: Mapping[str, Iterable[str]], texts: Iterable[str], *, cell_codes: set[str],
                     marking_codes: set[str], port_codes: set[str]) -> str:
    """One product's battery evidence: "battery", "power" (charging only), "undetermined" or "none".

    ``cues`` maps battery_cue and power_cue to the values read; ``texts`` is all printed text read.
    A printed battery marking with no stored battery wording is "undetermined": it may be a printed symbol, or
    text the read did not copy, which stored reads cannot tell apart.
    """
    battery = set(cues.get("battery_cue", []))
    power = set(cues.get("power_cue", []))
    texts = [t for t in texts if t]
    if battery & cell_codes or any(_BATTERY_WORDS.search(t) or _SIZE_COUNT.search(t) for t in texts):
        return "battery"
    charging = power & port_codes or any(_CHARGING_WORDS.search(t) for t in texts)
    if battery & marking_codes:
        return "power" if charging else "undetermined"
    return "power" if charging else "none"
