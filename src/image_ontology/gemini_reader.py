"""Gemini readers on Vertex AI. Imported only by the batch script, never by the scanner.

Authentication is the machine's Application Default Credentials; the project and location come from the
environment (``GCP_PROJECT_ID``, ``VERTEX_LOCATION_GEMINI``). Every response reports its token use under
``_usage`` so the spend guard can price it.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time

from google import genai
from google.genai import errors, types

from .reader import ReadFailed, ReadRequest
from .spend import SpendGuard

SYSTEM = """\
You inspect one product photo and report only what is visible in it. You receive no product name, code or
facts, and you must not guess them. Answer with one JSON object and nothing else.

For every field, choose only from the allowed values listed for it and copy a value exactly as written.
When the photo does not show the answer, give "not visible". Never infer from cuteness, colour, style or
general impression. A photo shows appearance, not composition: report what a surface looks like, not
what it is made of. Printed text is copied exactly as printed, in its own language."""

FIELD_GUIDE = {
    "material_appearance": "list: the materials the visible product surfaces look like (appearance only)",
    "battery_cue": "list: battery cues actually visible (a battery compartment, a battery or cell, a printed "
                   "battery marking); [] or \"not visible\" when none is visible",
    "power_cue": "list: visible power cues (cable or plug, charging port, power switch)",
    "light_cue": "list: visible light cues (an LED or bulb, a light-emitting part)",
    "sound_cue": "list: visible sound cues (a speaker grille, a printed sound marking)",
    "age_cue": "list: visible age cues (a printed age mark, a small-parts warning, a toy form)",
    "small_parts_cue": "list: small parts visible on the product itself (small loose pieces, small attached "
                       "parts, small detachable components); a printed warning is not one of these, it is an "
                       "age cue",
    "printed_text": "list of objects {\"text\": exact text printed on the product or its packaging, "
                    "\"location\": where it appears, \"legible\": true or false}; [] when there is none",
    "identity": "one value: a listed character only when it is clearly shown with at least two distinctive "
                "markings; \"unidentified\" for a character that is not listed; \"not visible\" when no "
                "character is shown",
    "components": "list: visible components",
    "possible_use_cues": "list: visible cues of how the product is used",
    "contact_cues": "list: visible surfaces designed to touch food or drink",
}


PRINTED_KINDS = ("origin", "age", "warning", "mark", "battery")


def _bullets(values: list[str]) -> str:
    return "\n".join(f"- {v}" for v in values) if values else "- (free text)"


def build_prompt(request: ReadRequest) -> str:
    allowed = request.allowed_values
    if request.step == "form_category":
        return (
            "Step: image quality, product form and top-level category.\n"
            'Return {"image_quality": ..., "product_form": ..., "category": ...}.\n\n'
            f"Allowed image_quality:\n{_bullets(allowed.get('image_quality', []))}\n\n"
            f"Allowed product_form:\n{_bullets(allowed.get('product_form', []))}\n\n"
            "Allowed category (the retailer's own top-level categories):\n"
            f"{_bullets(allowed.get('category', []))}"
        )
    if request.step == "printed_battery":
        return (
            "Step: printed text and battery cues only.\n"
            'Return {"printed_text": [...], "battery_cue": [...], "power_cue": [...]}.\n\n'
            "printed_text: list of objects {\"text\": the exact text as printed on the product or its packaging, "
            "\"kind\": one of " + ", ".join(PRINTED_KINDS) + ", \"location\": where it appears, "
            "\"legible\": true or false}. Copy only text of these kinds: origin (country of origin, \"made in\"), "
            "age (an age marking or age warning), warning (any other warning or caution), mark (a certification, "
            "safety or recycling mark and the text beside it), battery (any statement about batteries: type, "
            "included, required, rechargeable). Leave out brand names, product names and decoration. [] when "
            "none is printed.\n\n"
            "battery_cue: list of battery cues actually visible: a battery compartment, a battery or cell "
            "(a retail pack of batteries counts), a printed battery marking.\n"
            f"Allowed battery_cue:\n{_bullets(allowed.get('battery_cue', []))}\n\n"
            "power_cue: list of visible power cues.\n"
            f"Allowed power_cue:\n{_bullets(allowed.get('power_cue', []))}"
        )
    if request.step.startswith("category_level_"):
        return (
            "Step: the next, more specific category. The category above it is already chosen; pick the "
            "subcategory this product belongs to.\n"
            'Return {"category": ...}.\n\n'
            f"Allowed category:\n{_bullets(allowed.get('category', []))}"
        )
    lines = ["Step: visible attributes. Return one JSON object with exactly these keys.", ""]
    for key, values in allowed.items():
        lines.append(f"{key}: {FIELD_GUIDE.get(key, 'list')}")
        if key != "printed_text":
            lines.append(f"Allowed {key}:\n{_bullets(values)}")
        lines.append("")
    return "\n".join(lines)


class GeminiReader:
    """One model at one temperature. ``guard`` is checked before and charged after every call."""

    def __init__(self, model_name: str, *, temperature: float, guard: SpendGuard,
                 estimate: tuple[int, int] = (2_500, 1_500), client=None, max_attempts: int = 8,
                 sleep=time.sleep):
        self.model_name = model_name
        self.temperature = temperature
        self.guard = guard
        self.estimate = estimate
        self.max_attempts = max_attempts
        self.sleep = sleep
        self.usd = 0.0  # this reader's own spend
        self._lock = threading.Lock()
        self.client = client or genai.Client(
            vertexai=True,
            project=os.environ.get("GCP_PROJECT_ID", ""),
            location=os.environ.get("VERTEX_LOCATION_GEMINI", "global"),
        )
        if model_name.startswith("gemini-2.5-pro"):
            thinking = types.ThinkingConfig(thinking_budget=128)
        elif model_name.startswith("gemini-2.5"):
            thinking = types.ThinkingConfig(thinking_budget=0)
        else:
            thinking = types.ThinkingConfig(thinking_level="low")
        self.config = types.GenerateContentConfig(
            system_instruction=SYSTEM,
            temperature=temperature,
            response_mime_type="application/json",
            thinking_config=thinking,
            max_output_tokens=4096,
        )

    def read(self, request: ReadRequest) -> dict:
        self.guard.check(self.model_name, input_tokens=self.estimate[0], output_tokens=self.estimate[1])
        contents = [types.Part.from_bytes(data=request.image_bytes, mime_type=request.mime_type),
                    build_prompt(request)]
        last = None
        for attempt in range(self.max_attempts):
            try:
                response = self.client.models.generate_content(model=self.model_name, contents=contents,
                                                               config=self.config)
                break
            except errors.APIError as exc:
                last = exc
                code = getattr(exc, "code", None)
                if code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_attempts:
                    # A rate limit backs off longer (2, 4, 8 ... up to 60 s); a server error retries sooner.
                    wait = min(60, 2 ** (attempt + 1)) if code == 429 else 2 ** attempt
                    self.sleep(wait + random.random())
                    continue
                raise ReadFailed(f"api error {getattr(exc, 'code', '')}: {exc}"[:400]) from exc
        else:
            raise ReadFailed(f"api error after retries: {last}"[:400])
        usage = response.usage_metadata
        input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0) + int(
            getattr(usage, "thoughts_token_count", 0) or 0)
        cost = self.guard.record(self.model_name, input_tokens=input_tokens, output_tokens=output_tokens)
        with self._lock:
            self.usd += cost
        text = (response.text or "").strip()
        if not text:
            raise ReadFailed("empty response")
        try:
            answer = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReadFailed(f"malformed JSON: {text[:120]}") from exc
        if not isinstance(answer, dict):
            raise ReadFailed("answer is not an object")
        answer["_usage"] = {"input_tokens": input_tokens, "output_tokens": output_tokens}
        return answer
