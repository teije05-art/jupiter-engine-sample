"""The HTTP layer, injected into every connector so tests never touch the network."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    text: str = ""


class TransportError(RuntimeError):
    """No HTTP answer at all (connection refused, timeout). Recorded as a failed call."""


class RequestsTransport:
    """GET over ``requests``. Only the URL a connector was configured with is ever passed in."""

    def __init__(self, session=None):
        import requests

        self._requests = requests
        self._session = session or requests.Session()

    def get(self, url: str, *, params: dict, headers: dict, timeout: float) -> HttpResult:
        try:
            response = self._session.get(url, params=params, headers=headers, timeout=timeout,
                                         allow_redirects=False)
        except self._requests.RequestException as exc:
            # The exception names the request, never its headers, so the key stays out of it.
            raise TransportError(type(exc).__name__) from None
        return HttpResult(status=response.status_code, headers=dict(response.headers), text=response.text)
