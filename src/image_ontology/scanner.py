"""The photo wave for one product: read every image, store versioned observations.

The reader is passed in (``reader.ReadRequest`` in, a dict out), so this module imports no model client.
It reads images only: the request never carries a product name, code or stated fact.
"""
from __future__ import annotations

import json
import mimetypes
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .findings import record_findings
from .identities import UNIDENTIFIED, load_identities
from .printed import printed_kind
from .reader import AbortRun, ReadFailed, ReadRequest
from .value_lists import Snapped, ValueList, load_category_attributes, load_value_lists, snap


def normalise_category_path(value: str | None) -> str | None:
    """A category path as the tree writes it: its levels trimmed and joined by " > "; None when empty.

    The tree loader and the scanner both read a stated path through this, so a source that writes the
    separator with other spacing still resolves to the same category.
    """
    parts = [part.strip() for part in str(value or "").split(">")]
    parts = [part for part in parts if part]
    return " > ".join(parts) if parts else None

STEP_FORM = "form_category"
STEP_ATTRIBUTES = "attributes"
STEP_NARROW = "printed_battery"  # the narrow scan: printed text and battery cues, one read per image
NARROW_FIELDS = ("printed_text", "battery_cue", "power_cue")
LEVEL_STEPS = {2: "category_level_2", 3: "category_level_3"}
MAX_LEVEL = 3

IMAGE_QUALITY = ("clear", "usable", "limited", "unusable")
CORE_ATTRIBUTES = ("material_appearance", "battery_cue", "power_cue", "light_cue", "sound_cue", "age_cue",
                   "small_parts_cue", "printed_text")
FREE_TEXT = {"printed_text"}
SINGLE_VALUED = {"identity"}
NOT_VISIBLE = "not visible"


@dataclass(frozen=True)
class ScanSettings:
    prompt_version: str
    processing_version: str
    scope: str = "test"
    # A second reader of the same model (another temperature) confirms a single-image product (runs_agree).
    confirm_reader: Any = None
    # "full": the category walk and the attributes. "narrow": printed text and battery cues only; the confirm
    # reader (a second model) reads an image only when the first read finds a battery cue there.
    mode: str = "full"
    # Narrow mode: what counts as a battery cue, per field: None for any value, else the value codes that do.
    battery_signals: dict[str, frozenset[str] | set[str] | None] | None = None
    retry_failed: bool = False
    finding_rules: Any = None
    load_image: Callable[[str], bytes] = field(default=lambda locator: Path(locator).read_bytes())


@dataclass
class ScanOutcome:
    status: str  # scanned | partial | failed | no_image | image_unavailable | skipped (completed earlier in this run)
    images_read: int = 0
    reads_failed: int = 0
    observations: int = 0
    run_id: int | None = None
    spent_reads: int = 0


@dataclass
class _Answer:
    field_key: str
    snapped: Snapped
    detail: dict | None = None


@dataclass
class _ImageReading:
    image_id: int
    answers: dict[str, list[_Answer]] = field(default_factory=dict)  # field -> answers
    read_ids: dict[str, int] = field(default_factory=dict)  # field -> read that answered it


def _mime(locator: str, content_type: str | None, data: bytes) -> str:
    if content_type:
        return content_type
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return mimetypes.guess_type(locator)[0] or "application/octet-stream"


def _values(raw) -> list:
    """An answer as a list of items. A not-visible answer or an empty list gives []."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [item for item in raw if item not in (None, "")]
    if isinstance(raw, str) and raw.strip().lower().replace("_", " ") in {NOT_VISIBLE, "none", ""}:
        return []
    return [raw]


def _stated_category(conn, tenant: int, product: int) -> str | None:
    """The category the fact store shows for the product (from a source system or a manual entry), or None."""
    row = conn.execute(
        "SELECT v.value FROM product_active_values a JOIN product_value_versions v ON v.id = a.active_version_id"
        " WHERE a.tenant_id = %s AND a.product_id = %s AND a.field_key = 'category_path' AND v.value_kind = 'value'",
        (tenant, product)).fetchone()
    return normalise_category_path(row["value"]) if row else None


class _Run:
    """One product's scan: reads go to the store as they happen; observations wait for confidence."""

    def __init__(self, conn, tenant: int, product: int, reader, settings: ScanSettings, run_id: int,
                 lists: dict[str, ValueList], category_attributes: dict[str, list[str]], identities):
        self.conn, self.tenant, self.product = conn, tenant, product
        self.reader, self.settings, self.run_id = reader, settings, run_id
        self.lists, self.category_attributes = lists, category_attributes
        self.identity_keys = [i.identity_key for i in identities]
        category = lists.get("category", ValueList("category", {}))
        self.category = category
        self.parents = {r["value_code"]: r["parent_code"] for r in conn.execute(
            "SELECT value_code, parent_code FROM image_value_list_items WHERE tenant_id = %s AND list_key = 'category'",
            (tenant,)).fetchall()}
        self.reads_failed = 0
        self.reads_succeeded = 0
        # Under an active category mapping the stated category selects the extra traits.
        self.mapping_active = conn.execute(
            "SELECT 1 FROM image_category_mapping_versions WHERE tenant_id = %s AND status = 'active'",
            (tenant,)).fetchone() is not None
        self.stated_category = _stated_category(conn, tenant, product) if self.mapping_active else None

    def _extra_attributes(self, walked: str | None) -> list[str]:
        """The extra traits step 2 asks beyond the core set.

        Under an active category mapping they come from the category the source system states, never from
        the photo's own walk; a product with no stated category is asked the core set only. A stated category
        the tree does not know yet takes its nearest parent's. Without an active mapping the tenant's own
        unversioned lists apply, by the walk's category, as before.
        """
        if not self.mapping_active:
            return self.category_attributes.get(walked or "", [])
        code = self.stated_category
        while code and code not in self.parents and " > " in code:
            code = code.rsplit(" > ", 1)[0]
        return self.category_attributes.get(code or "", [])

    # ── reads ──

    def _children(self, parent: str | None) -> dict[str, str]:
        return {code: label for code, label in self.category.items.items() if self.parents.get(code) == parent}

    def _call(self, reader, image_id: int | None, step: str, data: bytes, mime: str,
              allowed: dict[str, list[str]], record: bool = True) -> tuple[dict | None, int | None]:
        request = ReadRequest(image_bytes=data, mime_type=mime, step=step,
                              prompt_version=self.settings.prompt_version, allowed_values=allowed)
        started = time.monotonic()
        usage = {}
        try:
            answer = reader.read(request)
            if not isinstance(answer, dict) or not any(k for k in answer if k not in ("confidence", "_usage")):
                raise ReadFailed("empty answer")
            usage = answer.pop("_usage", {}) if isinstance(answer.get("_usage"), dict) else {}
            status, reason = "succeeded", None
        except AbortRun:
            raise
        except ReadFailed as exc:
            answer, status, reason = None, "failed", str(exc) or "read failed"
        except Exception as exc:  # any reader error is a failed read, never a success  # noqa: BLE001
            answer, status, reason = None, "failed", f"{type(exc).__name__}: {exc}"[:500]
        latency = int((time.monotonic() - started) * 1000)
        if not record:
            return answer, None
        read_id = self.conn.execute(
            "SELECT image_record_read(p_tenant => %s, p_run => %s, p_image => %s, p_step => %s, p_status => %s,"
            " p_failure_reason => %s, p_raw => %s::jsonb, p_latency_ms => %s, p_input_tokens => %s,"
            " p_output_tokens => %s) AS id",
            (self.tenant, self.run_id, image_id, step, status, reason,
             json.dumps(answer, ensure_ascii=False) if answer is not None else None, latency,
             usage.get("input_tokens"), usage.get("output_tokens")),
        ).fetchone()["id"]
        if status == "failed":
            self.reads_failed += 1
        else:
            self.reads_succeeded += 1
        return answer, read_id

    def read_image(self, reader, image_id: int, data: bytes, mime: str, record: bool = True) -> _ImageReading:
        reading = _ImageReading(image_id)

        def keep(field_key: str, read_id: int | None, answers: list[_Answer]) -> None:
            reading.answers[field_key] = answers
            if read_id is not None:
                reading.read_ids[field_key] = read_id

        top = self._children(None)
        allowed = {"image_quality": list(IMAGE_QUALITY), "product_form": list(self.lists.get(
            "product_form", ValueList("product_form", {})).items), "category": list(top)}
        answer, read_id = self._call(reader, image_id, STEP_FORM, data, mime, allowed, record)
        if answer is None:
            return reading
        quality = snap(ValueList("image_quality", {q: q for q in IMAGE_QUALITY}), answer.get("image_quality"))
        keep("image_quality", read_id, [_Answer("image_quality", quality)])
        keep("product_form", read_id, [_Answer("product_form", snap(
            self.lists.get("product_form", ValueList("product_form", {})), answer.get("product_form")))])
        level_list = ValueList("category", top, self.category.retailer_terms)
        level_answer = snap(level_list, answer.get("category"))
        keep("category_level_1", read_id, [_Answer("category_level_1", level_answer)])

        deepest = level_answer.value
        level = 2
        while deepest and level <= MAX_LEVEL:
            children = self._children(deepest)
            if not children:
                break
            answer_n, read_n = self._call(reader, image_id, LEVEL_STEPS[level], data, mime,
                                          {"category": list(children)}, record)
            if answer_n is None:
                break
            snapped = snap(ValueList("category", children, self.category.retailer_terms), answer_n.get("category"))
            keep(f"category_level_{level}", read_n, [_Answer(f"category_level_{level}", snapped)])
            if snapped.answer_kind != "value":
                break
            deepest = snapped.value
            level += 1

        extras = self._extra_attributes(deepest)
        keys = list(CORE_ATTRIBUTES) + [k for k in extras if k not in CORE_ATTRIBUTES]
        if quality.value == "unusable":
            for key in keys:
                keep(key, read_id, [_Answer(key, Snapped("not_visible", None, "image unusable"))])
            return reading
        allowed = {}
        for key in keys:
            if key == "identity":
                allowed[key] = list(self.identity_keys)
            elif key in FREE_TEXT:
                allowed[key] = []
            else:
                allowed[key] = list(self.lists.get(key, ValueList(key, {})).items)
        answer, read_id = self._call(reader, image_id, STEP_ATTRIBUTES, data, mime, allowed, record)
        if answer is None:
            return reading
        for key in keys:
            keep(key, read_id, self._parse(key, answer.get(key)))
        return reading

    def read_narrow(self, reader, image_id: int, data: bytes, mime: str, record: bool = True) -> _ImageReading:
        """One read of one image for printed text and battery cues; nothing else is asked."""
        reading = _ImageReading(image_id)
        allowed = {key: [] if key in FREE_TEXT else list(self.lists.get(key, ValueList(key, {})).items)
                   for key in NARROW_FIELDS}
        answer, read_id = self._call(reader, image_id, STEP_NARROW, data, mime, allowed, record)
        if answer is None:
            return reading
        for key in NARROW_FIELDS:
            reading.answers[key] = self._parse(key, answer.get(key))
            if key == "printed_text":
                for item in reading.answers[key]:
                    _rule_kind(item)
            if read_id is not None:
                reading.read_ids[key] = read_id
        return reading

    def _parse(self, key: str, raw) -> list[_Answer]:
        items = _values(raw)
        if key in FREE_TEXT:
            out = []
            for item in items:
                text = item.get("text") if isinstance(item, dict) else str(item)
                if text and str(text).strip():
                    detail = ({k: item.get(k) for k in ("location", "legible", "kind") if k in item}
                              if isinstance(item, dict) else None)
                    out.append(_Answer(key, Snapped("value", str(text).strip(), str(text)), detail))
            return out or [_Answer(key, Snapped("not_visible", None, "" if raw is None else str(raw)))]
        if key == "identity":
            identity_list = ValueList("identity", {k: k for k in self.identity_keys})
            if not items:
                return [_Answer(key, Snapped("not_visible", None, "" if raw is None else str(raw)))]
            snapped = snap(identity_list, items[0])
            if snapped.answer_kind == "refused":  # an unlisted identity is "unidentified", never a new name
                snapped = Snapped("value", UNIDENTIFIED, snapped.original_text)
            return [_Answer(key, snapped)]
        value_list = self.lists.get(key, ValueList(key, {}))
        if not items:
            return [_Answer(key, Snapped("not_visible", None, "" if raw is None else str(raw)))]
        out, seen = [], set()
        for item in items:
            snapped = snap(value_list, item)
            marker = (snapped.answer_kind, snapped.value, snapped.original_text if snapped.value is None else "")
            if marker not in seen:
                seen.add(marker)
                out.append(_Answer(key, snapped))
        return out


def _rule_kind(answer: _Answer) -> None:
    """Origin only for a manufacture statement; an origin read without one is stored as design or brand."""
    if answer.snapped.answer_kind != "value" or not answer.detail or "kind" not in answer.detail:
        return
    kind = printed_kind(answer.snapped.value, answer.detail["kind"])
    if kind != answer.detail["kind"]:
        answer.detail = dict(answer.detail, kind=kind, kind_read=answer.detail["kind"])


def _value_set(answers: list[_Answer]) -> set:
    return {(a.snapped.answer_kind, a.snapped.value) for a in answers if a.snapped.answer_kind != "refused"}


def _battery_found(reading: _ImageReading, signals: dict) -> bool:
    for key, codes in signals.items():
        for answer in reading.answers.get(key, []):
            if answer.snapped.answer_kind == "value" and (codes is None or answer.snapped.value in codes):
                return True
    return False


# The photo read's cue lists as engine data: what a photo shows, never a legal conclusion,
# and no retailer data. A scan adds the values a retailer lacks, never changing a row
# the retailer holds; there is no migration for them (the timestamp given for one stays unused).
ENGINE_CUE_LIST_VERSION = "engine-cues-1"
ENGINE_CUE_LISTS = {
    "age_cue": ("printed age mark", "small-parts warning", "toy form"),
    "battery_cue": ("battery compartment", "battery marking printed", "battery or cell visible"),
    "power_cue": ("cable or plug", "charging port", "power switch"),
    "light_cue": ("LED or bulb visible", "light-emitting part"),
    "sound_cue": ("sound marking printed", "speaker grille"),
    "small_parts_cue": ("small loose pieces", "small attached parts", "small detachable components"),
}


def add_engine_cue_lists(conn, tenant: int) -> int:
    """Add the engine cue values ``tenant`` lacks; return how many. A connection that may not write the lists (a
    read-only app role) leaves them as they are: the run's owner adds them."""
    if not conn.execute("SELECT has_table_privilege(current_user, 'image_value_list_items', 'INSERT') AS ok"
                        ).fetchone()["ok"]:
        return 0
    added = 0
    for list_key, values in ENGINE_CUE_LISTS.items():
        for value in values:
            added += conn.execute(
                "INSERT INTO image_value_list_items (tenant_id, list_key, value_code, label, list_version)"
                " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (tenant_id, list_key, value_code) DO NOTHING",
                (tenant, list_key, value, value, ENGINE_CUE_LIST_VERSION),
            ).rowcount
    return added


# The runs whose retailer already had its engine cue values checked in this process: once per run, not per product.
_CUE_LISTS_CHECKED: set[tuple[int, int]] = set()


def scan_product(conn, *, tenant: int, product: int, reader, run_key: str, settings: ScanSettings) -> ScanOutcome:
    lists = load_value_lists(conn, tenant)
    category_version = lists.get("category").list_version if "category" in lists else None
    run_id = conn.execute(
        "SELECT image_start_run(p_tenant => %s, p_run_key => %s, p_model => %s, p_prompt_version => %s,"
        " p_processing_version => %s, p_scope => %s, p_value_list_version => %s) AS id",
        (tenant, run_key, reader.model_name, settings.prompt_version, settings.processing_version, settings.scope,
         category_version),
    ).fetchone()["id"]
    if (tenant, run_id) not in _CUE_LISTS_CHECKED:
        _CUE_LISTS_CHECKED.add((tenant, run_id))
        if add_engine_cue_lists(conn, tenant):
            lists = load_value_lists(conn, tenant)
    # One run row for the whole run; a product already completed in it is skipped without reading (restart).
    if not conn.execute("SELECT image_start_product(p_tenant => %s, p_run => %s, p_product => %s,"
                        " p_retry_failed => %s) AS go",
                        (tenant, run_id, product, settings.retry_failed)).fetchone()["go"]:
        return ScanOutcome(status="skipped", run_id=run_id)
    images = conn.execute(
        "SELECT id, storage_locator, content_type FROM product_images WHERE product_id = %s AND assignment = 'ready'"
        " ORDER BY id", (product,),
    ).fetchall()
    if not images:
        state = conn.execute("SELECT state FROM image_product_state WHERE product_id = %s", (product,)).fetchone()
        status = state["state"] if state and state["state"] == "image_unavailable" else "no_image"
        _finish_product(conn, tenant, run_id, product, status, 0)
        return ScanOutcome(status=status, run_id=run_id)

    run = _Run(conn, tenant, product, reader, settings, run_id, lists, load_category_attributes(conn, tenant),
               load_identities(conn, tenant))
    narrow = settings.mode == "narrow"
    signals = settings.battery_signals or {"battery_cue": None}
    readings: list[_ImageReading] = []
    confirmations: dict[int, _ImageReading] = {}
    second: dict[int, _ImageReading | None] = {}  # narrow: the second model's read of an image with a battery cue
    for image in images:
        try:
            data = settings.load_image(image["storage_locator"])
        except OSError as exc:
            conn.execute(
                "SELECT image_record_read(p_tenant => %s, p_run => %s, p_image => %s, p_step => %s,"
                " p_status => 'failed', p_failure_reason => %s, p_raw => NULL) AS id",
                (tenant, run_id, image["id"], STEP_FORM, f"image not readable: {exc}"[:500]),
            )
            run.reads_failed += 1
            continue
        mime = _mime(image["storage_locator"], image["content_type"], data)
        if narrow:
            reading = run.read_narrow(reader, image["id"], data, mime)
            readings.append(reading)
            if settings.confirm_reader is not None and _battery_found(reading, signals):
                confirm = run.read_narrow(settings.confirm_reader, image["id"], data, mime, record=False)
                second[image["id"]] = confirm if confirm.answers else None
            continue
        readings.append(run.read_image(reader, image["id"], data, mime))
        if settings.confirm_reader is not None and len(images) == 1:
            confirmations[image["id"]] = run.read_image(settings.confirm_reader, image["id"], data, mime, record=False)

    # Confidence from agreement, never the model's own.
    answered: dict[str, list[_ImageReading]] = defaultdict(list)
    for reading in readings:
        for key in reading.answers:
            answered[key].append(reading)
    stored = 0
    for reading in readings:
        for key, answers in reading.answers.items():
            peers = answered[key]
            checked = narrow and key in signals and reading.image_id in second
            for answer in answers:
                kind, value = answer.snapped.answer_kind, answer.snapped.value
                detail = answer.detail
                if checked:
                    other = second[reading.image_id]
                    detail = dict(detail or {}, confirm_model=settings.confirm_reader.model_name)
                    if other is None:
                        detail["confirm_failed"] = True
                    else:
                        detail["confirm_found"] = _battery_found(other, signals)
                        detail["confirm_values"] = sorted(
                            a.snapped.value for a in other.answers.get(key, []) if a.snapped.value)
                if kind == "refused":
                    confidence, basis = None, None
                elif checked and second[reading.image_id] is not None:
                    other = _value_set(second[reading.image_id].answers.get(key, []))
                    confidence, basis = (1.0 if (kind, value) in other else 0.5), "models_agree"
                elif len(peers) >= 2:
                    agree = sum(1 for peer in peers if (kind, value) in _value_set(peer.answers[key]))
                    confidence, basis = agree / len(peers), "views_agree"
                elif reading.image_id in confirmations and key in confirmations[reading.image_id].answers:
                    other = _value_set(confirmations[reading.image_id].answers[key])
                    confidence, basis = (1.0 if (kind, value) in other else 0.5), "runs_agree"
                else:
                    confidence, basis = 0.5, "single_read"
                conn.execute(
                    "SELECT image_record_observation(p_tenant => %s, p_read => %s, p_field => %s, p_answer_kind => %s,"
                    " p_value => %s, p_original_text => %s, p_confidence => %s, p_confidence_basis => %s,"
                    " p_detail => %s::jsonb)",
                    (tenant, reading.read_ids[key], key, kind, value, answer.snapped.original_text, confidence, basis,
                     json.dumps(detail, ensure_ascii=False) if detail else None),
                )
                stored += 1

    if run.reads_failed and not run.reads_succeeded:
        status = "failed"
    elif run.reads_failed:
        status = "partial"
    else:
        status = "scanned"
    if narrow and settings.finding_rules is not None and status != "failed":
        record_findings(conn, tenant=tenant, product=product, processing_version=settings.processing_version,
                        rules=settings.finding_rules)
    _finish_product(conn, tenant, run_id, product, status, len(images))
    return ScanOutcome(status=status, images_read=len(readings), reads_failed=run.reads_failed,
                       observations=stored, run_id=run_id)


def _finish_product(conn, tenant: int, run_id: int, product: int, outcome: str, images: int) -> None:
    conn.execute("SELECT image_finish_product(p_tenant => %s, p_run => %s, p_product => %s, p_outcome => %s,"
                 " p_images => %s)", (tenant, run_id, product, outcome, images))


def finish_run(conn, *, tenant: int, run_id: int) -> None:
    """Mark the whole run completed, once every product has been scanned (or skipped as already done)."""
    conn.execute("SELECT image_finish_run(p_tenant => %s, p_run => %s)", (tenant, run_id))
