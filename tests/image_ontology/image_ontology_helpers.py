"""Shared pieces for the image ontology acceptance tests: a fake reader and module loading.

The tests use these interfaces:

- ``image_ontology.reader``: ``ReadRequest`` (image bytes, MIME type, step, prompt version, allowed values)
  and ``ReadFailed``; any object with ``model_name`` and ``read(request) -> dict`` is a reader.
- ``image_ontology.scanner``: ``ScanSettings`` and ``scan_product(conn, *, tenant, product, reader, run_key,
  settings) -> ScanOutcome`` with ``status``, ``images_read``, ``reads_failed`` and ``observations``.
- ``image_ontology.value_lists``: ``ValueList`` and ``snap(value_list, answer) -> Snapped``.
- ``image_ontology.identities``: ``load_identities(conn, tenant)``.
- ``image_ontology.scoring``: ``score_trait(pairs)`` and the markers ``NOT_DETERMINABLE``, ``NOT_VISIBLE``,
  ``FAILED`` and ``REFUSED``.
- ``image_ontology.promote``: ``promote_product(conn, *, tenant, product, processing_version)``.
- ``image_ontology.scoring`` also: ``score_precision(pairs)`` and ``silver_label(a, b)``.
- ``image_ontology.sampling``: ``draw_even(products, *, per_category, seed)`` returning product ids.
- ``image_ontology.spend``: ``SpendGuard(limit_usd, prices)`` with ``check``, ``record`` and ``spent_usd``;
  ``SpendLimitReached``.
"""
from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Any

import pytest

STEP_FORM = "form_category"          # quality, product form and the level-1 category
STEP_LEVEL_2 = "category_level_2"     # the walk down the retailer's tree, one level per call
STEP_LEVEL_3 = "category_level_3"
STEP_ATTRIBUTES = "attributes"
CORE_ATTRIBUTES = {"material_appearance", "battery_cue", "power_cue", "light_cue", "sound_cue", "age_cue",
                   "small_parts_cue", "printed_text"}
NOT_VISIBLE_ANSWER = "not visible"


def module(name: str):
    """Import ``image_ontology.<name>``, failing (not erroring) with the piece that is missing."""
    try:
        return importlib.import_module(f"image_ontology.{name}")
    except ModuleNotFoundError as exc:
        pytest.fail(f"image_ontology.{name} is not built yet ({exc.name} missing)")


Answer = dict[str, Any]


class FakeReader:
    """Stands in for the Gemini reader. No network.

    ``answers`` maps a step to an answer, or to a function of the request returning one. A value that is an
    exception instance is raised, which is how a failed read is simulated. Every request is kept.
    """

    model_name = "invented-vision-model-1"

    def __init__(self, answers: dict[str, Answer | Callable[[Any], Answer] | Exception]):
        self.answers = answers
        self.requests: list[Any] = []

    def read(self, request) -> Answer:
        self.requests.append(request)
        # A lower level of the category walk that a test does not script is answered "not visible".
        answer = self.answers.get(request.step, {"category": NOT_VISIBLE_ANSWER})
        if isinstance(answer, Exception):
            raise answer
        return answer(request) if callable(answer) else answer


def form_answer(category="cat.drinkware", form="form.cup", quality="clear") -> Answer:
    # "confidence" is the model's own claim; the design says it is never stored.
    return {"image_quality": quality, "product_form": form, "category": category, "confidence": 0.99}


def attribute_answer(**fields) -> Answer:
    base: Answer = {"material_appearance": ["look.plastic"], "printed_text": [], "identity": NOT_VISIBLE_ANSWER,
                    "confidence": 0.99}
    base.update(fields)
    return base


def scan(conn, *, tenant, product, reader, run_key, prompt_version="invented-prompt-1",
         processing_version="invented-processing-1"):
    scanner = module("scanner")
    settings = scanner.ScanSettings(prompt_version=prompt_version, processing_version=processing_version)
    return scanner.scan_product(conn, tenant=tenant, product=product, reader=reader, run_key=run_key,
                                settings=settings)


def current_observations(conn, product, field=None):
    rows = conn.execute(
        "SELECT * FROM image_observations_current WHERE product_id = %s ORDER BY image_id, field_key, value",
        (product,),
    ).fetchall()
    return [r for r in rows if field is None or r["field_key"] == field]


def generated_image(colour: tuple[int, int, int], size: int = 32, fmt: str = "PNG") -> bytes:
    """A small generated test image; each colour gives a distinct file and fingerprint."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (size, size), colour).save(buffer, format=fmt)
    return buffer.getvalue()
