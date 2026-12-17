"""Retailer identities (characters, brands) come from per-tenant configuration, never from code."""
from __future__ import annotations

from dataclasses import dataclass, field

UNIDENTIFIED = "unidentified"


@dataclass(frozen=True)
class Identity:
    identity_key: str
    display_name: str
    visual_description: str = ""
    aliases: tuple[str, ...] = field(default_factory=tuple)


def load_identities(conn, tenant: int) -> list[Identity]:
    rows = conn.execute(
        "SELECT identity_key, display_name, coalesce(visual_description, '') AS visual_description,"
        " coalesce(aliases, '{}') AS aliases FROM image_identities WHERE tenant_id = %s ORDER BY identity_key",
        (tenant,),
    ).fetchall()
    return [Identity(r["identity_key"], r["display_name"], r["visual_description"], tuple(r["aliases"]))
            for r in rows]
