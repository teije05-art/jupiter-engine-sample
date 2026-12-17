"""The model call, behind an interface. Importing this module loads no model client and opens no socket.

A reader is any object with ``model_name`` and ``read(request: ReadRequest) -> dict``. It raises
``ReadFailed`` when the model gives no usable answer. The Gemini reader lives in ``gemini_reader`` and is
imported only by the batch script.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class ReadRequest:
    """Everything a reader receives: the image and the question. Never a product name, code or fact."""

    image_bytes: bytes
    mime_type: str
    step: str
    prompt_version: str
    allowed_values: dict[str, list[str]]


class ReadFailed(Exception):
    """The model gave no usable answer (timeout, blocked, malformed or empty)."""


class AbortRun(Exception):
    """Stops the whole run (for example the spend limit). Never recorded as a failed read."""


class VisionReader(Protocol):
    model_name: str

    def read(self, request: ReadRequest) -> dict[str, Any]: ...
