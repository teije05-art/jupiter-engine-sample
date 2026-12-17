from __future__ import annotations

import pytest
from image_ontology_helpers import generated_image

_counter = iter(range(1, 1_000_000))


@pytest.fixture
def add_image(session, tmp_path):
    """Write a generated image to disk and register it for a product, as the app. Returns the image id.

    ``image_register`` reads the file, fingerprints it (sha256) and records its type and size.
    """

    def add(tenant: int, product: int, colour: tuple[int, int, int]) -> int:
        path = tmp_path / f"img-{next(_counter)}.png"
        path.write_bytes(generated_image(colour))
        with session(tenant) as conn:
            return conn.execute(
                "SELECT image_register(p_tenant => %s, p_product => %s, p_locator => %s, p_origin => 'upload',"
                " p_sha256 => encode(sha256(%s::bytea), 'hex'), p_content_type => 'image/png')"
                " AS image_id",
                (tenant, product, str(path), path.read_bytes()),
            ).fetchone()["image_id"]

    return add


# An invented tenant configuration: two categories, their attributes and allowed values, one retailer term
# and one identity. Nothing here is retailer data.
INVENTED_LISTS = {
    "category": {"cat.drinkware": "Drinkware", "cat.lighting": "Lighting", "cat.toys": "Toys",
                 "cat.lighting.desk": "Desk lamp"},
    "product_form": {"form.cup": "Cup", "form.lamp": "Lamp"},
    "material_appearance": {"look.plastic": "Plastic-look", "look.metal": "Metal-look"},
    "battery_cue": {"battery.compartment": "Battery compartment visible"},
    "light_cue": {"light.led": "LED visible"},
}
# The retailer's own tree: each category names its parent (top level: none).
INVENTED_PARENTS = {"cat.lighting.desk": "cat.lighting"}
# Extra attributes per category, as derived through each category's standard_ref. "cat.toys" has none, so step 2
# asks it the core set only.
INVENTED_ATTRIBUTES = {
    "cat.drinkware": ["material_appearance", "printed_text", "identity"],
    "cat.lighting": ["material_appearance", "battery_cue", "light_cue", "printed_text", "identity"],
}


@pytest.fixture
def configure_tenant(admin):
    """Seed a tenant's value lists, retailer terms, category attributes and identities."""

    def configure(tenant: int, identities: tuple[str, ...] = ("invented-fox",)) -> None:
        for list_key, items in INVENTED_LISTS.items():
            for code, label in items.items():
                admin.execute(
                    "INSERT INTO image_value_list_items (tenant_id, list_key, value_code, label, parent_code,"
                    " standard_ref, list_version) VALUES (%s, %s, %s, %s, %s, 'invented-standard', 'invented-lists-1')",
                    (tenant, list_key, code, label, INVENTED_PARENTS.get(code) if list_key == "category" else None),
                )
        admin.execute(
            "INSERT INTO image_retailer_terms (tenant_id, list_key, retailer_term, value_code)"
            " VALUES (%s, 'category', '컵', 'cat.drinkware')",
            (tenant,),
        )
        for category, attributes in INVENTED_ATTRIBUTES.items():
            for attribute in attributes:
                admin.execute(
                    "INSERT INTO image_category_attributes (tenant_id, category_code, attribute_key)"
                    " VALUES (%s, %s, %s)",
                    (tenant, category, attribute),
                )
        for key in identities:
            admin.execute(
                "INSERT INTO image_identities (tenant_id, identity_key, display_name, visual_description,"
                " list_version) VALUES (%s, %s, %s, 'an invented character', 'invented-identities-1')",
                (tenant, key, key.replace("-", " ").title()),
            )

    return configure
