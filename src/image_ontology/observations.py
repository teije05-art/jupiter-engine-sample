"""Each processing version's own reads.

``image_observations_current`` keeps one read per image and field across every processing version: it answers
"what is the latest read of this image". A later run therefore replaces an earlier run's answer there, also
for products both runs read. A check, a score or a rescore of one processing version must not lose its
answers that way: it reads that version's own latest read of each image and field, from the base table.
"""
from __future__ import annotations

from collections.abc import Sequence

# For alias ``o`` of product_image_observations: the row belongs to its processing version's latest read of
# its image and field.
OWN_LATEST = ("o.version = (SELECT max(x.version) FROM product_image_observations x"
              " WHERE x.tenant_id = o.tenant_id AND x.image_id = o.image_id AND x.field_key = o.field_key"
              " AND x.processing_version = o.processing_version)")


COLUMNS = "o.id, o.product_id, o.image_id, o.field_key, o.answer_kind, o.value, o.detail, o.processing_version"


def version_observations(conn, *, tenant: int, processing_versions: Sequence[str],
                         fields: Sequence[str] | None = None, answer_kind: str | None = None,
                         product: int | None = None, columns: str = COLUMNS, order: str = "o.id") -> list[dict]:
    """The observations of the given processing versions, each version's own latest read. ``columns`` and
    ``order`` are written by the caller's code over alias ``o``, never taken from data; the default is the
    columns the checks read, in id order."""
    where = ["o.tenant_id = %s", "o.processing_version = ANY(%s)", OWN_LATEST]
    params: list = [tenant, list(processing_versions)]
    if fields is not None:
        where.append("o.field_key = ANY(%s)")
        params.append(list(fields))
    if answer_kind is not None:
        where.append("o.answer_kind = %s")
        params.append(answer_kind)
    if product is not None:
        where.append("o.product_id = %s")
        params.append(product)
    return conn.execute(
        f"SELECT {columns} FROM product_image_observations o WHERE " + " AND ".join(where) + f" ORDER BY {order}",
        params).fetchall()


def version_field_counts(conn, *, tenant: int, processing_version: str, answer_kind: str) -> list[dict]:
    """How many of one processing version's own reads gave this kind of answer, per field, most first."""
    return conn.execute(
        "SELECT o.field_key, count(*) AS n FROM product_image_observations o WHERE o.tenant_id = %s"
        " AND o.processing_version = %s AND o.answer_kind = %s AND " + OWN_LATEST
        + " GROUP BY 1 ORDER BY 2 DESC, 1", (tenant, processing_version, answer_kind)).fetchall()


def version_products(conn, *, tenant: int, processing_versions: Sequence[str]) -> list[int]:
    """The products the given processing versions hold any observation for."""
    return [r["product_id"] for r in conn.execute(
        "SELECT DISTINCT product_id FROM product_image_observations WHERE tenant_id = %s"
        " AND processing_version = ANY(%s) ORDER BY product_id", (tenant, list(processing_versions)))]
