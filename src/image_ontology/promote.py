"""Promote photo observations into the fact store as observed values.

Only through the fact store's derived write: never a source statement, never ``product_facts``.
"""
from __future__ import annotations


def promote_product(conn, *, tenant: int, product: int, processing_version: str) -> list[dict]:
    return conn.execute(
        "SELECT * FROM image_promote(p_tenant => %s, p_product => %s, p_processing_version => %s)",
        (tenant, product, processing_version),
    ).fetchall()
