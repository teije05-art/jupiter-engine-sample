# Jupiter Engine · Code sample

**For demonstration only.** This is a small, anonymised extract from Jupiter’s private Engine repository. We adapted selected components to run together with fictional product records, generated images and simulated service responses. The full application, customer data, credentials and production configuration are excluded.

**The next shipment has the same product code. Does the old test report still describe it?**

A retailer’s product feed now says metal. The earlier assessment relied on plastic. Opening that assessment should still show plastic, the source row that said it, and the requirement the team checked. The new record should show metal.

[Run the example](tests/image_ontology/test_product_review.py) · [Follow the evidence](db/relationships.sql#L638) · [See what a photo can change](src/photo_record/photo-record.ts#L170)

The Engine is under development. This example uses a fictional requirement to show what changed and what the earlier decision relied on. Deciding whether a certificate covers the new shipment requires a separate check of scope, dates and applicable rules.

## Try it locally

Use Python 3.12 with uv, Node.js 22.18 or newer, and PostgreSQL 17 with `initdb` and `pg_ctl` on your path. Run as a regular user on macOS or Linux.

```sh
uv run --python 3.12 --locked pytest -q -s tests/image_ontology/test_product_review.py
```

The test creates a temporary PostgreSQL cluster on a private Unix socket and removes it on exit. The first install downloads dependencies. The scenarios need no retailer accounts, model credentials or existing database.

### What changes when a photo disagrees?

The source says plastic. The test passes controlled readings through the Python scanner, opens the saved observations and current fact, and sends them to the TypeScript comparison used for product review.

| First reading | Second reading | Result |
| --- | --- | --- |
| Plastic | Plastic | Matches the record |
| Metal | Metal | Flag the difference |
| Metal | Plastic | Leave the comparison open |
| Metal | Unavailable | Leave the comparison open |

All four cases reopen the record in a fresh session. The source still says plastic. A different retailer cannot read that product’s facts or observations. The fifth case changes the **source itself**, then follows the earlier assessment back to its original evidence.

## Where the decisions happen

- **Can we trust the reply?** [Three readers](src/source_pull/connectors) handle the catalogue, inspections and label history. A missing list is a failed call. An explicit empty list or null can mean there is no record. [Failure tests](tests/source_pull/test_response_contract.py) read the database after malformed replies and mismatched product codes.
- **Which value did we use?** [The fact store](db/fact_store.sql#L422) keeps source statements, selects a current value and preserves [earlier versions](db/fact_store.sql#L921). A material field that says “same as the previous product” supplies no material.
- **What can we tell from a photo?** [The scanner](src/image_ontology/scanner.py#L364) records the image, the reading and how it was confirmed. [The comparison](src/photo_record/photo-record.ts#L170) distinguishes a contradiction, an additional observation, agreement and insufficient evidence. A visible battery compartment and a recorded battery are different claims.
- **Which products need another look?** [Relationship tests](tests/relationships/test_relationships.py#L33) follow a product to a requirement and its source passage, then work backwards from a changed passage to affected products. A similar product supplies no automatic proof. [A refresh preserves accepted and rejected matches](tests/relationships/test_rebuild.py).

## How to check a change

```sh
uv run --python 3.12 --locked pytest -q
uv run --locked ruff check
npm ci --ignore-scripts
npm run check
npm test
```

[Scoring](src/image_ontology/scoring.py#L31) separates accuracy on visible traits from the ability to recognise when an answer is impossible. [Regression cases](tests/image_ontology/test_image_acceptance.py#L36) distinguish a failed read from an invisible detail. An extra check on [printed origin](tests/image_ontology/test_image_acceptance.py#L481) measures how often a named country is right.

The tests use generated images, scripted model outputs and simulated network replies. They check how the system handles evidence. They do not measure live model accuracy. The cross-language example supplies a small material dictionary and connects the components directly. Retailer field names have been adapted. Customer records, the deployed application, spreadsheet import, separate ERP integrations and production configuration are excluded.
