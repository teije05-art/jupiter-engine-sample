# Jupiter Engine · Product evidence for retail compliance

Jupiter helps retail teams decide what they need to check before a product can go on sale. When a retailer orders the same product again, the team starts with a practical question. **Can we still rely on the tests we paid for last time?**

A product code can stay the same even when the material changes. The buyer has the latest catalogue. The compliance team has an earlier test report. A new photo might tell a different story. Jupiter brings those records together so the team can see what changed, where each detail came from and which earlier decisions need another look.

> **Demo only.** This is a small, anonymised extract from Jupiter’s private Engine repository. It includes working Python, PostgreSQL and TypeScript code, adapted to run locally with fictional products and simulated inputs. The full application, customer records, credentials and production configuration are excluded.

[Run the example](#run-the-example) · [Read the five scenarios](tests/image_ontology/test_product_review.py) · [Explore the code](#explore-the-code)

## One product, two kinds of change

Imagine a retailer reordering a cup. The catalogue says **plastic**, and the team based its earlier assessment on that entry. A new photo makes the cup look metallic. Is the catalogue wrong, or is that just a finish?

### 1. The photo looks different

The first four scenarios hold the catalogue entry fixed and vary what two readings of the photo say. The comparison uses agreement between readings to decide when to flag a difference.

| First reading | Second reading | What the team sees |
| --- | --- | --- |
| Plastic | Plastic | The photo agrees with the record. |
| Metal | Metal | Check the material. The photo and the record disagree. |
| Metal | Plastic | The readings disagree. Leave the comparison open. |
| Metal | No second reading | There is too little evidence to compare. |

In every case, the recorded material stays **plastic**. A photo can prompt a question. It cannot establish the composition of the cup. The [test](tests/image_ontology/test_product_review.py#L53) reopens the product to check that the source value survived and verifies that a different retailer cannot see the data.

### 2. The catalogue itself changes

Now the next catalogue lists **metal** under the same product code. If the software simply replaced the old value, the earlier assessment would appear to have been made for a metal cup.

The [fifth scenario](tests/image_ontology/test_product_review.py#L87) follows the earlier assessment back to the exact version it used. Here is the output from that test.

```text
Current material: Metal | Earlier assessment: Plastic | Original source retained
```

The team now knows which difference to investigate before reusing the report. The Engine is in development, and this example stops there. It uses a fictional requirement and a supplied decision. A real decision about certificate coverage also needs the report’s scope, validity dates and applicable rules.

## Run the example

This is a command-line demonstration. Use Python 3.12 with [uv](https://docs.astral.sh/uv/), Node.js 22.18 or newer, and PostgreSQL 17 with `initdb` and `pg_ctl` on your path. Run as a regular user on macOS or Linux.

```sh
git clone https://github.com/teije05-art/jupiter-engine-sample.git
cd jupiter-engine-sample
uv run --python 3.12 --locked pytest -q -s tests/image_ontology/test_product_review.py
```

You should see four comparisons, the history check above and five passing tests. The first run downloads dependencies. The example starts a temporary PostgreSQL database on a private Unix socket and removes it afterwards. It needs no existing database, retailer account or model key.

## Explore the code

| Question | Where to look |
| --- | --- |
| What did the retailer send? | [Python readers](src/source_pull/connectors) handle catalogue entries, inspection records and label history. They distinguish a failed request from a valid reply with no records. |
| Which value is current? | PostgreSQL keeps [the current value and its source](db/fact_store.sql#L422) alongside [earlier versions](db/fact_store.sql#L921). |
| When should a photo raise a question? | The [Python scanner](src/image_ontology/scanner.py#L364) records observations. The [TypeScript comparison](src/photo_record/photo-record.ts#L170) distinguishes agreement, contradiction, additional information and uncertainty. |
| Which other products could be affected? | [Relationship tests](tests/relationships/test_relationships.py#L33) trace a product to a requirement and its source passage, then work backwards from a changed passage to the products that used it. |

## How we check for regressions

The examples use generated images, scripted model readings and simulated network replies. The database, version history and comparison logic run for real. A two-term dictionary lets the comparison match the words in the catalogue to the readings from the photo. The tests check how the software handles model output. Measuring live model accuracy requires a separate set of labelled images.

- [Photo evaluation](src/image_ontology/scoring.py#L31) scores visible details separately from cases where the right answer is “can’t tell”. [Tests](tests/image_ontology/test_image_acceptance.py#L131) keep an invisible detail distinct from a failed read.
- [Import tests](tests/source_pull/test_response_contract.py#L98) inspect stored results after a failed page or a reply for the wrong product.
- [Rebuild tests](tests/relationships/test_rebuild.py) check that refreshing suggested matches preserves both accepted and rejected decisions.

Run the full test suites and static checks from the repository root.

```sh
uv run --python 3.12 --locked pytest -q
uv run --locked ruff check
npm ci --ignore-scripts
npm run check
npm test
```
