"""Connectors from untracked configuration. A missing setting stops with its name; no host is built in."""
from __future__ import annotations

import os
from collections.abc import Mapping

URL_VARIABLES = {
    "productFeed": "SCM_SKU_API_BASE_URL",
    "inspectionRecords": "SCM_INSPECTION_API_BASE_URL",
    "labelHistory": "SCM_LABEL_HISTORY_API_URL",
}
KEY_VARIABLE = "SCM_API_KEY"


class MissingSetting(RuntimeError):
    def __init__(self, variable: str):
        super().__init__(f"{variable} is not set in the untracked configuration")
        self.variable = variable


def connectors_from_env(env: Mapping[str, str] | None = None, *, transport=None) -> dict:
    """The three connectors, keyed by endpoint. Never falls back to a default URL."""
    from source_pull.connectors.inspection_records import InspectionConnector
    from source_pull.connectors.label_history import LabelHistoryConnector
    from source_pull.connectors.product_feed import SkuListConnector

    env = os.environ if env is None else env
    urls = {}
    for endpoint, variable in URL_VARIABLES.items():
        value = (env.get(variable) or "").strip()
        if not value:
            raise MissingSetting(variable)
        urls[endpoint] = value
    key = (env.get(KEY_VARIABLE) or "").strip()
    if not key:
        raise MissingSetting(KEY_VARIABLE)
    classes = {"productFeed": SkuListConnector, "inspectionRecords": InspectionConnector,
               "labelHistory": LabelHistoryConnector}
    return {endpoint: classes[endpoint](base_url=urls[endpoint], api_key=key, transport=transport)
            for endpoint in URL_VARIABLES}
