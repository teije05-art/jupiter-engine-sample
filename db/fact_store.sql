-- ── Blank values ─────────────────────────────────────────────
-- btrim() trims spaces only, so a tab- or newline-only value would be stored.
-- These treat any whitespace, the no-break space and a byte-order mark
-- included, as blank and trim it from the ends of a value.
CREATE OR REPLACE FUNCTION fact_trim(p_value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
  SELECT regexp_replace(p_value, '^[\s ﻿]+|[\s ﻿]+$', '', 'g')
$$;

CREATE OR REPLACE FUNCTION fact_is_blank(p_value text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT p_value IS NULL OR fact_trim(p_value) = ''
$$;

-- ── Tenants ───────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS tenants (
  id serial PRIMARY KEY,
  slug varchar(80) NOT NULL UNIQUE,
  name varchar(160) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- The session's tenant. Raises when the session never set one, so every
-- policy below fails closed instead of returning rows.
CREATE OR REPLACE FUNCTION fact_current_tenant() RETURNS int
LANGUAGE sql STABLE AS $$
  SELECT current_setting('jupiter.tenant_id')::int
$$;

-- ── Load runs ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS source_ingestion_runs (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  source_system varchar(40) NOT NULL,
  source_name varchar(160) NOT NULL,
  source_locator varchar(1024),
  source_fingerprint char(64),
  status varchar(16) NOT NULL DEFAULT 'running',
  rows_read int NOT NULL DEFAULT 0,
  written int NOT NULL DEFAULT 0,
  unchanged int NOT NULL DEFAULT 0,
  rejected int NOT NULL DEFAULT 0,
  failed int NOT NULL DEFAULT 0,
  rejected_reasons jsonb NOT NULL DEFAULT '{}'::jsonb,
  failure_detail text,
  started_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz,
  CONSTRAINT source_ingestion_runs_status_check
    CHECK (status IN ('running', 'completed', 'failed')),
  CONSTRAINT source_ingestion_runs_totals_check
    CHECK (status <> 'completed' OR rows_read = written + unchanged + rejected + failed)
);
CREATE INDEX IF NOT EXISTS source_ingestion_runs_tenant_idx
  ON source_ingestion_runs (tenant_id, source_system, started_at);

-- A source pull counts the products its source had no record for apart from
-- failures: asked = written + unchanged + rejected + failed + empty.
ALTER TABLE source_ingestion_runs ADD COLUMN IF NOT EXISTS empty int NOT NULL DEFAULT 0;
ALTER TABLE source_ingestion_runs DROP CONSTRAINT IF EXISTS source_ingestion_runs_totals_check;
ALTER TABLE source_ingestion_runs ADD CONSTRAINT source_ingestion_runs_totals_check
  CHECK (status <> 'completed' OR rows_read = written + unchanged + rejected + failed + empty);

-- A run holds a session advisory lock (namespace 7243, key = run id) while it
-- works. A run still marked 'running' whose lock nobody holds
-- has crashed.
CREATE OR REPLACE FUNCTION fact_hold_run(p_run bigint) RETURNS void
LANGUAGE sql AS $$ SELECT pg_advisory_lock(7243, p_run::int) $$;

CREATE OR REPLACE FUNCTION fact_release_run(p_run bigint) RETURNS boolean
LANGUAGE sql AS $$ SELECT pg_advisory_unlock(7243, p_run::int) $$;

CREATE OR REPLACE FUNCTION fact_run_state(p_run bigint) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT CASE
           WHEN r.status <> 'running' THEN r.status
           WHEN EXISTS (SELECT 1 FROM pg_locks l
                         WHERE l.locktype = 'advisory' AND l.classid = 7243
                           AND l.objid = p_run::int AND l.objsubid = 2 AND l.granted)
             THEN 'running'
           ELSE 'crashed'
         END
    FROM source_ingestion_runs r WHERE r.id = p_run
$$;

-- ── Source statements: a value as its source gave it ──────────────────────

CREATE TABLE IF NOT EXISTS product_source_statements (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  ingestion_run_id int NOT NULL REFERENCES source_ingestion_runs(id) ON DELETE RESTRICT,
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  field_key varchar(120) NOT NULL,
  source_system varchar(40) NOT NULL,
  source_name varchar(160) NOT NULL,
  source_record text NOT NULL,
  source_date date,
  source_file varchar(1024),
  source_sheet varchar(160),
  source_row int,
  source_column int,
  source_header varchar(240),
  value text NOT NULL,
  value_kind varchar(16) NOT NULL DEFAULT 'value',
  recorded_by int,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT product_source_statements_value_check CHECK (fact_trim(value) <> ''),
  CONSTRAINT product_source_statements_system_check CHECK (source_system IN
    ('scm', 'scm_inspection', 'erp', 'file', 'certificate_register', 'reviewer', 'legacy_record')),
  CONSTRAINT product_source_statements_kind_check
    CHECK (value_kind IN ('value', 'none', 'not_applicable', 'unknown')),
  CONSTRAINT product_source_statements_run_record_uq
    UNIQUE (tenant_id, product_id, field_key, ingestion_run_id, source_record)
);
CREATE INDEX IF NOT EXISTS product_source_statements_lookup_idx
  ON product_source_statements (tenant_id, product_id, field_key, source_system, id);

-- ── Value versions: every value Jupiter has held for a field ─────────────

CREATE TABLE IF NOT EXISTS product_value_versions (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  field_key varchar(120) NOT NULL,
  version int NOT NULL,
  value text NOT NULL,
  normalized_value text NOT NULL,
  value_kind varchar(16) NOT NULL,
  -- How Jupiter holds the value. Internal: never returned by a user-facing read.
  state varchar(16) NOT NULL,
  basis_kind varchar(24),
  confidence numeric(4, 3),
  processing_version varchar(80),
  basis_summary text,
  supersedes_version_id int REFERENCES product_value_versions(id) ON DELETE SET NULL,
  effective_from timestamptz NOT NULL DEFAULT now(),
  effective_to timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT product_value_versions_value_check CHECK (fact_trim(value) <> ''),
  CONSTRAINT product_value_versions_kind_check
    CHECK (value_kind IN ('value', 'none', 'not_applicable', 'unknown', 'conflicting')),
  CONSTRAINT product_value_versions_state_check
    CHECK (state IN ('confirmed', 'stated', 'carried_over', 'inferred', 'observed')),
  CONSTRAINT product_value_versions_basis_check CHECK (basis_kind IS NULL OR basis_kind IN
    ('product_image', 'same_model_or_line', 'comparable_product', 'bounded_external', 'combined')),
  CONSTRAINT product_value_versions_derived_basis_check
    CHECK ((state IN ('observed', 'inferred')) = (basis_kind IS NOT NULL)),
  CONSTRAINT product_value_versions_confidence_check
    CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
  CONSTRAINT product_value_versions_number_uq UNIQUE (tenant_id, product_id, field_key, version)
);

-- The load run that wrote each version, so a run's "written"
-- count can be matched to its rows. Empty for writes outside a run.
ALTER TABLE product_value_versions ADD COLUMN IF NOT EXISTS ingestion_run_id int
  REFERENCES source_ingestion_runs(id) ON DELETE SET NULL;

-- ── Active values: the one version a read shows ───────────────────────────

CREATE TABLE IF NOT EXISTS product_active_values (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  field_key varchar(120) NOT NULL,
  active_version_id int NOT NULL REFERENCES product_value_versions(id) ON DELETE CASCADE,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT product_active_values_field_uq UNIQUE (tenant_id, product_id, field_key)
);

-- ── Support: what a version rests on ──────────────────────────────────────

CREATE TABLE IF NOT EXISTS product_value_support (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  value_version_id int NOT NULL REFERENCES product_value_versions(id) ON DELETE CASCADE,
  source_statement_id int REFERENCES product_source_statements(id) ON DELETE CASCADE,
  supporting_version_id int REFERENCES product_value_versions(id) ON DELETE CASCADE,
  role varchar(24) NOT NULL,
  CONSTRAINT product_value_support_role_check CHECK (role IN
    ('selected', 'supporting', 'conflicting', 'comparable', 'visual', 'official')),
  CONSTRAINT product_value_support_one_basis_check
    CHECK (num_nonnulls(source_statement_id, supporting_version_id) = 1),
  CONSTRAINT product_value_support_uq UNIQUE NULLS NOT DISTINCT
    (value_version_id, source_statement_id, supporting_version_id, role)
);
CREATE INDEX IF NOT EXISTS product_value_support_version_idx
  ON product_value_support (value_version_id);

ALTER TABLE product_value_support ADD COLUMN IF NOT EXISTS image_observation_id bigint;
ALTER TABLE product_value_support DROP CONSTRAINT IF EXISTS product_value_support_one_basis_check;
ALTER TABLE product_value_support ADD CONSTRAINT product_value_support_one_basis_check
  CHECK (num_nonnulls(source_statement_id, supporting_version_id, image_observation_id) = 1);
ALTER TABLE product_value_support DROP CONSTRAINT IF EXISTS product_value_support_uq;
ALTER TABLE product_value_support ADD CONSTRAINT product_value_support_uq UNIQUE NULLS NOT DISTINCT
  (value_version_id, source_statement_id, supporting_version_id, image_observation_id, role);

-- Whitespace-only values are refused by the tables too;
-- re-declared so a database built before this rule gets it.
ALTER TABLE product_source_statements DROP CONSTRAINT IF EXISTS product_source_statements_value_check;
ALTER TABLE product_source_statements ADD CONSTRAINT product_source_statements_value_check
  CHECK (fact_trim(value) <> '');
ALTER TABLE product_value_versions DROP CONSTRAINT IF EXISTS product_value_versions_value_check;
ALTER TABLE product_value_versions ADD CONSTRAINT product_value_versions_value_check
  CHECK (fact_trim(value) <> '');

-- ── Deleting a product removes its store rows ─────────────────────────────
-- products cascades into every store table. The links between store rows
-- follow it: a support row goes with the statement or version it cites, an
-- active value goes with its version, and a version that superseded a deleted
-- one keeps its value with the link cleared. A support row on another product
-- that cited a deleted product's version is removed with it; that product's
-- own value and its basis summary stay. Re-declared here so a database built
-- before this rule gets it too.
ALTER TABLE product_value_support DROP CONSTRAINT IF EXISTS product_value_support_source_statement_id_fkey;
ALTER TABLE product_value_support ADD CONSTRAINT product_value_support_source_statement_id_fkey
  FOREIGN KEY (source_statement_id) REFERENCES product_source_statements(id) ON DELETE CASCADE;
ALTER TABLE product_value_support DROP CONSTRAINT IF EXISTS product_value_support_supporting_version_id_fkey;
ALTER TABLE product_value_support ADD CONSTRAINT product_value_support_supporting_version_id_fkey
  FOREIGN KEY (supporting_version_id) REFERENCES product_value_versions(id) ON DELETE CASCADE;
ALTER TABLE product_value_versions DROP CONSTRAINT IF EXISTS product_value_versions_supersedes_version_id_fkey;
ALTER TABLE product_value_versions ADD CONSTRAINT product_value_versions_supersedes_version_id_fkey
  FOREIGN KEY (supersedes_version_id) REFERENCES product_value_versions(id) ON DELETE SET NULL;
ALTER TABLE product_active_values DROP CONSTRAINT IF EXISTS product_active_values_active_version_id_fkey;
ALTER TABLE product_active_values ADD CONSTRAINT product_active_values_active_version_id_fkey
  FOREIGN KEY (active_version_id) REFERENCES product_value_versions(id) ON DELETE CASCADE;

-- ── Precedence between sources, per tenant and field ('*' for any field) ─

CREATE TABLE IF NOT EXISTS fact_source_precedence (
  tenant_id int NOT NULL REFERENCES tenants(id),
  field_key varchar(120) NOT NULL,
  source_system varchar(40) NOT NULL,
  rank int NOT NULL,
  PRIMARY KEY (tenant_id, field_key, source_system)
);

-- ── Source pull: raw responses and the queue ──
-- Every call to a source endpoint is kept as received, less the commercial
-- keys listed in stripped_keys, before anything is parsed from it. A feed page
-- has no product. Statements cite the row as "<endpoint> response #<id> <path>".

ALTER TABLE product_source_statements DROP CONSTRAINT IF EXISTS product_source_statements_system_check;
ALTER TABLE product_source_statements ADD CONSTRAINT product_source_statements_system_check
  CHECK (source_system IN
    ('scm', 'scm_inspection', 'erp', 'file', 'certificate_register', 'reviewer', 'legacy_record'));

CREATE TABLE IF NOT EXISTS source_raw_responses (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  ingestion_run_id int NOT NULL REFERENCES source_ingestion_runs(id),
  endpoint varchar(80) NOT NULL,
  product_id int REFERENCES products(id) ON DELETE CASCADE,
  code varchar(40),
  page int,
  outcome varchar(16) NOT NULL,
  http_status int,
  body jsonb,
  stripped_keys text[] NOT NULL DEFAULT '{}',
  called_at timestamptz NOT NULL,
  error text,
  retry_after numeric,
  CONSTRAINT source_raw_responses_outcome_check CHECK (outcome IN ('answered', 'empty', 'failed')),
  CONSTRAINT source_raw_responses_subject_check CHECK (num_nonnulls(code, page) = 1)
);
CREATE INDEX IF NOT EXISTS source_raw_responses_run_idx ON source_raw_responses (ingestion_run_id);
CREATE INDEX IF NOT EXISTS source_raw_responses_product_idx ON source_raw_responses (product_id);

-- One row per (run, endpoint, product), or per feed page: resumable work.
CREATE TABLE IF NOT EXISTS source_pull_queue (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  ingestion_run_id int NOT NULL REFERENCES source_ingestion_runs(id),
  endpoint varchar(80) NOT NULL,
  product_id int REFERENCES products(id) ON DELETE CASCADE,
  code varchar(40),
  page int,
  page_size int,
  status varchar(16) NOT NULL DEFAULT 'pending',
  attempts int NOT NULL DEFAULT 0,
  last_error text,
  raw_response_id int REFERENCES source_raw_responses(id) ON DELETE SET NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT source_pull_queue_status_check CHECK (status IN ('pending', 'answered', 'empty', 'failed')),
  CONSTRAINT source_pull_queue_subject_check CHECK (num_nonnulls(product_id, page) = 1)
);
-- not_asked: a product whose code is not a valid SKU code (eight digits) is never
-- sent to an endpoint.
ALTER TABLE source_pull_queue DROP CONSTRAINT IF EXISTS source_pull_queue_status_check;
ALTER TABLE source_pull_queue ADD CONSTRAINT source_pull_queue_status_check
  CHECK (status IN ('pending', 'answered', 'empty', 'failed', 'not_asked'));
CREATE INDEX IF NOT EXISTS source_pull_queue_run_idx ON source_pull_queue (ingestion_run_id);
CREATE INDEX IF NOT EXISTS source_pull_queue_latest_idx
  ON source_pull_queue (tenant_id, endpoint, product_id, id DESC);

-- ── Tenant isolation ──────────────────────────────────────────────────────

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['source_ingestion_runs', 'product_source_statements',
    'product_value_versions', 'product_active_values', 'product_value_support',
    'fact_source_precedence', 'source_raw_responses', 'source_pull_queue']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = fact_current_tenant()) '
                   'WITH CHECK (tenant_id = fact_current_tenant())', t);
  END LOOP;
END $$;

ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON tenants;
CREATE POLICY tenant_isolation ON tenants
  USING (id = fact_current_tenant()) WITH CHECK (id = fact_current_tenant());


-- The retailer's own name for its inspection-record system: the
-- calling retailer's retailer_settings row, null when the row gives none, when the retailer has no row, or when the
-- connection names no retailer (the owner's boot, migrations). Only the row of the retailer the connection names is
-- read. SECURITY DEFINER because the ai-service's role reads facts but has no grant on retailer_settings, which holds
-- the applicant's details; it returns this one column of that one row. A database whose retailer_settings is not
-- built yet (an older store being migrated) reads null.
CREATE OR REPLACE FUNCTION fact_inspection_source_name() RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  v_tenant text := nullif(current_setting('jupiter.tenant_id', true), '');
  v_name text;
BEGIN
  IF v_tenant IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT nullif(btrim(r.inspection_source_name), '') INTO v_name
    FROM public.retailer_settings r
   WHERE r.tenant_id = v_tenant::int;
  RETURN v_name;
EXCEPTION WHEN undefined_table OR undefined_column THEN
  RETURN NULL;
END
$$;

REVOKE EXECUTE ON FUNCTION fact_inspection_source_name() FROM PUBLIC;

-- One statement's label with the inspection source's name given: a reader that labels many rows resolves the name
-- once and passes it (fact_display), instead of looking it up for every row. An inspection-record statement reads
-- that name, or "SCM", today's word, when none is given.
CREATE OR REPLACE FUNCTION fact_statement_label(p_statement_id int, p_scm_name text) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT CASE s.source_system
           WHEN 'scm' THEN coalesce(p_scm_name, 'SCM')
           WHEN 'scm_inspection' THEN coalesce(p_scm_name, 'SCM')
           WHEN 'erp' THEN 'ERP'
           WHEN 'certificate_register' THEN 'Certificate register'
           WHEN 'file' THEN 'Uploaded by ' || t.name || ' user: ' || s.source_name
           ELSE 'Rulebook DB'
         END
    FROM product_source_statements s
    JOIN tenants t ON t.id = s.tenant_id
   WHERE s.id = p_statement_id
$$;

-- One statement's label, the name read for the calling retailer, and only for an inspection-record statement. The
-- same words as the two-argument form; written out rather than calling it, which measured slower per row.
CREATE OR REPLACE FUNCTION fact_statement_label(p_statement_id int) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT CASE s.source_system
           WHEN 'scm' THEN coalesce(fact_inspection_source_name(), 'SCM')
           WHEN 'scm_inspection' THEN coalesce(fact_inspection_source_name(), 'SCM')
           WHEN 'erp' THEN 'ERP'
           WHEN 'certificate_register' THEN 'Certificate register'
           WHEN 'file' THEN 'Uploaded by ' || t.name || ' user: ' || s.source_name
           ELSE 'Rulebook DB'
         END
    FROM product_source_statements s
    JOIN tenants t ON t.id = s.tenant_id
   WHERE s.id = p_statement_id
$$;

CREATE OR REPLACE FUNCTION fact_version_label(p_version_id int, p_scm_name text) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT CASE
           WHEN v.value_kind = 'conflicting' THEN (
             SELECT string_agg(DISTINCT fact_statement_label(sup.source_statement_id, p_scm_name), ', ')
               FROM product_value_support sup
              WHERE sup.value_version_id = v.id AND sup.role = 'conflicting')
           WHEN v.state = 'stated' THEN (
             SELECT fact_statement_label(sup.source_statement_id, p_scm_name)
               FROM product_value_support sup
              WHERE sup.value_version_id = v.id AND sup.role = 'selected'
              LIMIT 1)
           ELSE 'Rulebook DB'
         END
    FROM product_value_versions v
   WHERE v.id = p_version_id
$$;

CREATE OR REPLACE FUNCTION fact_version_label(p_version_id int) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT CASE
           WHEN v.value_kind = 'conflicting' THEN (
             SELECT string_agg(DISTINCT fact_statement_label(sup.source_statement_id), ', ')
               FROM product_value_support sup
              WHERE sup.value_version_id = v.id AND sup.role = 'conflicting')
           WHEN v.state = 'stated' THEN (
             SELECT fact_statement_label(sup.source_statement_id)
               FROM product_value_support sup
              WHERE sup.value_version_id = v.id AND sup.role = 'selected'
              LIMIT 1)
           ELSE 'Rulebook DB'
         END
    FROM product_value_versions v
   WHERE v.id = p_version_id
$$;

-- Current value of every field: value, kind and label, never the state. The inspection source's name is resolved
-- once for the query (OFFSET 0 keeps it a subquery of its own) and passed to every row's label.
CREATE OR REPLACE VIEW fact_display WITH (security_invoker = true) AS
  SELECT a.tenant_id,
         a.product_id,
         a.field_key,
         v.value,
         v.value_kind,
         fact_version_label(v.id, n.scm_name) AS source_label
    FROM product_active_values a
    JOIN product_value_versions v ON v.id = a.active_version_id
    CROSS JOIN (SELECT fact_inspection_source_name() AS scm_name OFFSET 0) n
   WHERE a.tenant_id = fact_current_tenant();

-- ── Writing and resolving ─────────────────────────────────────────────────
-- Ids arrive as bigint so a client's integer type never decides whether the
-- call resolves.

-- Compared in composed form (NFC), so a Korean value delivered decomposed is the
-- same value, not a new version.
CREATE OR REPLACE FUNCTION fact_normalize(p_value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
  SELECT lower(regexp_replace(normalize(fact_trim(p_value), NFC), '[\s\u00a0\ufeff]+', ' ', 'g'))
$$;

-- The age band an intended-age text states (8+, 8세 이상, Ages 8 and up, 8 years and
-- older, above 8), or NULL when it states none.
CREATE OR REPLACE FUNCTION fact_age_band(p_value text) RETURNS int
LANGUAGE sql IMMUTABLE AS $$
  SELECT coalesce(
    substring(lower(fact_trim(p_value)) from '^(\d+)\s*\+$'),
    substring(lower(fact_trim(p_value)) from '^(\d+)\s*세\s*이상$'),
    substring(lower(fact_trim(p_value)) from '^(?:for\s+)?ages?\s+(\d+)\s+and\s+(?:up|older|over)$'),
    substring(lower(fact_trim(p_value)) from '^(\d+)\s+years?\s+and\s+(?:older|up|over)$'),
    substring(lower(fact_trim(p_value)) from '^(?:above|over)\s+(\d+)$'))::int
$$;

CREATE OR REPLACE FUNCTION fact_normalize_field(p_field text, p_value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
           WHEN p_field = 'intended_age' AND fact_age_band(normalize(p_value, NFC)) IS NOT NULL THEN
             fact_age_band(normalize(p_value, NFC))::text || '+'
           WHEN p_field = 'material' THEN
             lower(regexp_replace(normalize(fact_trim(p_value), NFC),
                                  '[[:space:][:punct:]\u00a0\ufeff\u00b7\u2010-\u2015\u2018-\u201f\u2026\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65\u30fb]+',
                                  '', 'g'))
           ELSE fact_normalize(p_value)
         END
$$;

-- Which value wins. A reviewer's value is never displaced by a later source
-- statement; a stated value is never displaced by an observation or an
-- inference; an inference, which reads the stated facts and the
-- photo observations, outranks a photo reading.
CREATE OR REPLACE FUNCTION fact_state_rank(p_state text) RETURNS int
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p_state
           WHEN 'confirmed' THEN 5
           WHEN 'stated' THEN 4
           WHEN 'carried_over' THEN 3
           WHEN 'inferred' THEN 2
           WHEN 'observed' THEN 1
         END
$$;

-- The values competing to be active: each source system's latest statement,
-- and the latest observation and the latest inference.
CREATE OR REPLACE FUNCTION fact_candidates(p_tenant bigint, p_product bigint, p_field text)
RETURNS TABLE (version_id int, statement_id int, state text, rank int, precedence int,
               normalized_value text, value_kind text)
LANGUAGE sql STABLE AS $$
  WITH latest_statements AS (
    SELECT DISTINCT ON (s.source_system)
           sup.value_version_id AS version_id, s.id AS statement_id, s.source_system
      FROM product_source_statements s
      JOIN product_value_support sup ON sup.source_statement_id = s.id AND sup.role = 'selected'
     WHERE s.tenant_id = p_tenant AND s.product_id = p_product AND s.field_key = p_field
     ORDER BY s.source_system, s.id DESC
  ), latest_derived AS (
    SELECT DISTINCT ON (v.state) v.id AS version_id, NULL::int AS statement_id, NULL::varchar AS source_system
      FROM product_value_versions v
     WHERE v.tenant_id = p_tenant AND v.product_id = p_product AND v.field_key = p_field
       AND v.state IN ('observed', 'inferred')
     ORDER BY v.state, v.id DESC
  )
  SELECT c.version_id, c.statement_id, v.state::text, fact_state_rank(v.state),
         coalesce(own.rank, any_field.rank, 0), fact_normalize_field(p_field, v.value), v.value_kind::text
    FROM (SELECT * FROM latest_statements UNION ALL SELECT * FROM latest_derived) c
    JOIN product_value_versions v ON v.id = c.version_id
    LEFT JOIN fact_source_precedence own
      ON own.tenant_id = p_tenant AND own.field_key = p_field AND own.source_system = c.source_system
    LEFT JOIN fact_source_precedence any_field
      ON any_field.tenant_id = p_tenant AND any_field.field_key = '*' AND any_field.source_system = c.source_system
$$;

DROP FUNCTION IF EXISTS fact_new_version(bigint, bigint, text, text, text, text, text, double precision,
  text, text);
CREATE OR REPLACE FUNCTION fact_new_version(
  p_tenant bigint, p_product bigint, p_field text, p_value text, p_kind text, p_state text,
  p_basis_kind text DEFAULT NULL, p_confidence double precision DEFAULT NULL,
  p_processing_version text DEFAULT NULL, p_basis_summary text DEFAULT NULL,
  p_run bigint DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_id int;
BEGIN
  INSERT INTO product_value_versions (tenant_id, product_id, field_key, version, value, normalized_value,
                                      value_kind, state, basis_kind, confidence, processing_version, basis_summary,
                                      ingestion_run_id)
  SELECT p_tenant, p_product, p_field, coalesce(max(version), 0) + 1, fact_trim(p_value), fact_normalize_field(p_field, p_value),
         p_kind, p_state, p_basis_kind, p_confidence, p_processing_version, p_basis_summary, p_run
    FROM product_value_versions
   WHERE tenant_id = p_tenant AND product_id = p_product AND field_key = p_field
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;


CREATE TABLE IF NOT EXISTS fact_projection (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  tenant_id int NOT NULL REFERENCES tenants(id)
);

-- How the app's tenant writes an intended age in product_facts, so a projected
-- value lands in the same Explore facet group as the existing rows: a band
-- format with {n} for the age, and the wording for "not applicable". Unset,
-- the store's value is projected as it is.
ALTER TABLE fact_projection ADD COLUMN IF NOT EXISTS age_band_format text;
ALTER TABLE fact_projection ADD COLUMN IF NOT EXISTS age_not_applicable_text text;

CREATE OR REPLACE FUNCTION fact_set_projection_age_text(p_band_format text, p_not_applicable text)
RETURNS void LANGUAGE sql AS $$
  UPDATE fact_projection SET age_band_format = p_band_format, age_not_applicable_text = p_not_applicable
$$;

CREATE OR REPLACE FUNCTION fact_set_projection_tenant(p_tenant bigint) RETURNS void
LANGUAGE sql AS $$
  INSERT INTO fact_projection (singleton, tenant_id) VALUES (true, p_tenant)
  ON CONFLICT (singleton) DO UPDATE SET tenant_id = EXCLUDED.tenant_id
$$;

-- Store field → product_facts column, for the columns the store owns.
CREATE OR REPLACE FUNCTION fact_projected_column(p_field text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p_field
           WHEN 'material' THEN 'material'
           WHEN 'manufacturer' THEN 'manufacturer'
           WHEN 'model' THEN 'model'
           WHEN 'intended_age' THEN 'intended_age'
           WHEN 'intended_use' THEN 'intended_use'
           WHEN 'power' THEN 'power'
         END
$$;

CREATE OR REPLACE FUNCTION fact_project(p_tenant bigint, p_product bigint, p_field text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_column text := fact_projected_column(p_field);
  v_value text;
  v_kind text;
BEGIN
  IF v_column IS NULL
     OR NOT EXISTS (SELECT 1 FROM fact_projection WHERE tenant_id = p_tenant) THEN
    RETURN;
  END IF;
  -- A stated value or "not applicable" reads as its text; unknown, none and a
  -- conflict leave the column empty, so no reader takes them for a value.
  SELECT CASE WHEN v.value_kind IN ('value', 'not_applicable') THEN v.value END,
         v.value_kind
    INTO v_value, v_kind
    FROM product_active_values a
    JOIN product_value_versions v ON v.id = a.active_version_id
   WHERE a.tenant_id = p_tenant AND a.product_id = p_product AND a.field_key = p_field;
  -- An age goes in the wording the tenant's existing rows use (Explore's facet
  -- groups on the raw text). The store keeps what the source or reviewer said.
  IF p_field = 'intended_age' AND v_value IS NOT NULL THEN
    SELECT CASE
             WHEN v_kind = 'not_applicable' AND p.age_not_applicable_text IS NOT NULL
               THEN p.age_not_applicable_text
             WHEN fact_age_band(v_value) IS NOT NULL AND p.age_band_format IS NOT NULL
               THEN replace(p.age_band_format, '{n}', fact_age_band(v_value)::text)
             ELSE btrim(v_value)
           END INTO v_value
      FROM fact_projection p WHERE p.tenant_id = p_tenant;
  END IF;
  PERFORM set_config('jupiter.fact_projection', 'on', true);
  EXECUTE format(
    'INSERT INTO product_facts (product_id, %1$I) VALUES ($1, $2)
     ON CONFLICT (product_id) DO UPDATE SET %1$I = EXCLUDED.%1$I, updated_at = now()', v_column)
    USING p_product, v_value;
  PERFORM set_config('jupiter.fact_projection', 'off', true);
END $$;

-- Rewrite the store-owned columns of product_facts from the active values of
-- the projected tenant. A column with no active value is cleared:
-- the store is the only source of these columns. Run automatically when a boot
-- first sets the projection tenant (the cutover); run by hand after restoring
-- product_facts, after changing the age wording, or after a superuser wrote
-- around the store. Returns the number of products rewritten.
CREATE OR REPLACE FUNCTION fact_reproject(p_tenant bigint) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  r record;
  f text;
  n int := 0;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM fact_projection WHERE tenant_id = p_tenant) THEN
    RAISE EXCEPTION 'this database does not project tenant %', p_tenant;
  END IF;
  FOR r IN SELECT product_id FROM product_facts
           UNION
           SELECT product_id FROM product_active_values WHERE tenant_id = p_tenant
  LOOP
    FOREACH f IN ARRAY ARRAY['intended_age', 'intended_use', 'manufacturer', 'material', 'model', 'power'] LOOP
      PERFORM fact_project(p_tenant, r.product_id, f);
    END LOOP;
    n := n + 1;
  END LOOP;
  RETURN n;
END $$;

CREATE OR REPLACE FUNCTION fact_guard_product_facts() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  -- The projection itself, and a superuser session (maintenance, test setup,
  -- a restore), pass. An app connection is never a superuser: it is refused.
  IF coalesce(current_setting('jupiter.fact_projection', true), '') = 'on'
     OR current_setting('is_superuser') = 'on' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF num_nonnulls(NEW.material, NEW.manufacturer, NEW.model, NEW.intended_age,
                    NEW.intended_use, NEW.power) > 0 THEN
      RAISE EXCEPTION 'product_facts.% is written through the fact store, not directly',
        'material/manufacturer/model/intended_age/intended_use/power';
    END IF;
  ELSIF NEW.material IS DISTINCT FROM OLD.material
     OR NEW.manufacturer IS DISTINCT FROM OLD.manufacturer
     OR NEW.model IS DISTINCT FROM OLD.model
     OR NEW.intended_age IS DISTINCT FROM OLD.intended_age
     OR NEW.intended_use IS DISTINCT FROM OLD.intended_use
     OR NEW.power IS DISTINCT FROM OLD.power THEN
    RAISE EXCEPTION 'product_facts.% is written through the fact store, not directly',
      'material/manufacturer/model/intended_age/intended_use/power';
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER product_facts_fact_store_guard
  BEFORE INSERT OR UPDATE ON product_facts
  FOR EACH ROW EXECUTE FUNCTION fact_guard_product_facts();

-- Lock order: a writer that touches several fields, or the
-- product_facts row as well, takes every field lock it needs first, once each
-- and in sorted field order, before anything else. The write functions take
-- the same locks again (re-entrant within the transaction), so two writers can
-- never hold field locks, or a field lock and the row, in opposite orders.
CREATE OR REPLACE FUNCTION fact_lock_fields(p_tenant bigint, p_product bigint, p_fields text[])
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
  f text;
BEGIN
  FOR f IN SELECT DISTINCT x FROM unnest(p_fields) x WHERE x IS NOT NULL ORDER BY x LOOP
    PERFORM pg_advisory_xact_lock(hashtext('fact:' || p_tenant || ':' || p_product || ':' || f));
  END LOOP;
END $$;

-- Recompute the active version of one field after a write.
CREATE OR REPLACE FUNCTION fact_resolve(p_tenant bigint, p_product bigint, p_field text) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  r record;
  v_first boolean := true;
  v_top_rank int;
  v_top_precedence int;
  v_winner int;
  v_winner_value text;
  v_winner_kind text;
  v_statements int[] := '{}';
  v_conflict boolean := false;
  v_current int;
BEGIN
  -- The writers hold this lock already; taking it here keeps a direct call safe
  -- too. Two writers to one field queue instead of both reading, then writing.
  PERFORM pg_advisory_xact_lock(hashtext('fact:' || p_tenant || ':' || p_product || ':' || p_field));
  FOR r IN SELECT * FROM fact_candidates(p_tenant, p_product, p_field)
            ORDER BY rank DESC, precedence DESC, version_id DESC
  LOOP
    IF v_first THEN
      v_first := false;
      v_top_rank := r.rank;
      v_top_precedence := r.precedence;
      v_winner := r.version_id;
      v_winner_value := r.normalized_value;
      v_winner_kind := r.value_kind;
      IF r.state = 'stated' THEN v_statements := ARRAY[r.statement_id]; END IF;
    ELSIF r.state = 'stated' AND r.rank = v_top_rank AND r.precedence = v_top_precedence THEN
      v_statements := v_statements || r.statement_id;
      IF r.normalized_value <> v_winner_value OR r.value_kind <> v_winner_kind THEN
        v_conflict := true;
      END IF;
    ELSE
      EXIT;
    END IF;
  END LOOP;
  IF v_first THEN
    RETURN NULL;
  END IF;

  SELECT active_version_id INTO v_current
    FROM product_active_values
   WHERE tenant_id = p_tenant AND product_id = p_product AND field_key = p_field;

  IF v_conflict THEN
    -- Keep the current conflict when it is between the same statements.
    IF v_current IS NOT NULL AND EXISTS (
         SELECT 1 FROM product_value_versions WHERE id = v_current AND value_kind = 'conflicting')
       AND (SELECT array_agg(source_statement_id ORDER BY source_statement_id)
              FROM product_value_support WHERE value_version_id = v_current AND role = 'conflicting')
           = (SELECT array_agg(x ORDER BY x) FROM unnest(v_statements) x) THEN
      v_winner := v_current;
    ELSE
      v_winner := fact_new_version(
        p_tenant, p_product, p_field,
        (SELECT string_agg(DISTINCT btrim(value), ' | ') FROM product_source_statements
          WHERE id = ANY (v_statements)),
        'conflicting', 'stated');
      INSERT INTO product_value_support (tenant_id, value_version_id, source_statement_id, role)
      SELECT p_tenant, v_winner, x, 'conflicting' FROM unnest(v_statements) x;
    END IF;
  END IF;

  IF v_current IS NULL THEN
    INSERT INTO product_active_values (tenant_id, product_id, field_key, active_version_id)
    VALUES (p_tenant, p_product, p_field, v_winner);
  ELSIF v_current <> v_winner THEN
    UPDATE product_active_values SET active_version_id = v_winner, updated_at = now()
     WHERE tenant_id = p_tenant AND product_id = p_product AND field_key = p_field;
    UPDATE product_value_versions SET effective_to = now() WHERE id = v_current;
    UPDATE product_value_versions
       SET supersedes_version_id = coalesce(supersedes_version_id, v_current),
           effective_from = now(), effective_to = NULL
     WHERE id = v_winner;
  END IF;
  IF v_current IS DISTINCT FROM v_winner THEN
    PERFORM fact_project(p_tenant, p_product, p_field);
  END IF;
  RETURN v_winner;
END $$;

CREATE OR REPLACE FUNCTION fact_write_statement(
  p_tenant bigint, p_product bigint, p_field text, p_value text,
  p_kind text DEFAULT 'value', p_state text DEFAULT 'stated', p_source_system text DEFAULT 'scm',
  p_source_name text DEFAULT NULL, p_source_record text DEFAULT NULL, p_source_date date DEFAULT NULL,
  p_run bigint DEFAULT NULL, p_recorded_by bigint DEFAULT NULL
) RETURNS TABLE (version_id int, outcome text)
LANGUAGE plpgsql AS $$
DECLARE
  v_previous record;
  v_run bigint := p_run;
  v_statement int;
  v_version int;
BEGIN
  IF fact_is_blank(p_value) THEN
    RETURN QUERY SELECT NULL::int, 'blank'::text;
    RETURN;
  END IF;
  IF p_state NOT IN ('stated', 'confirmed', 'carried_over') THEN
    RAISE EXCEPTION 'a statement is stated, confirmed or carried_over, not %', p_state;
  END IF;
  IF (p_state = 'confirmed') <> (p_source_system = 'reviewer') THEN
    RAISE EXCEPTION 'a confirmed value comes from a reviewer, and only from a reviewer';
  END IF;
  IF (p_state = 'carried_over') <> (p_source_system = 'legacy_record') THEN
    RAISE EXCEPTION 'a carried-over value comes from the legacy record, and only from it';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('fact:' || p_tenant || ':' || p_product || ':' || p_field));

  SELECT s.value, s.value_kind, sup.value_version_id AS version_id INTO v_previous
    FROM product_source_statements s
    JOIN product_value_support sup ON sup.source_statement_id = s.id AND sup.role = 'selected'
   WHERE s.tenant_id = p_tenant AND s.product_id = p_product AND s.field_key = p_field
     AND s.source_system = p_source_system
   ORDER BY s.id DESC
   LIMIT 1;
  IF FOUND AND fact_normalize_field(p_field, v_previous.value) = fact_normalize_field(p_field, p_value)
     AND v_previous.value_kind = p_kind THEN
    RETURN QUERY SELECT v_previous.version_id::int, 'unchanged'::text;
    RETURN;
  END IF;

  IF v_run IS NULL THEN
    INSERT INTO source_ingestion_runs (tenant_id, source_system, source_name, status, rows_read, written,
                                       completed_at)
    VALUES (p_tenant, p_source_system, coalesce(p_source_name, p_source_system), 'completed', 1, 1, now())
    RETURNING id INTO v_run;
  END IF;
  INSERT INTO product_source_statements (tenant_id, ingestion_run_id, product_id, field_key, source_system,
                                         source_name, source_record, source_date, value, value_kind, recorded_by)
  VALUES (p_tenant, v_run, p_product, p_field, p_source_system, coalesce(p_source_name, p_source_system),
          coalesce(p_source_record, p_source_system), p_source_date, fact_trim(p_value), p_kind, p_recorded_by)
  RETURNING id INTO v_statement;

  v_version := fact_new_version(p_tenant, p_product, p_field, p_value, p_kind, p_state,
                                p_run => v_run);
  INSERT INTO product_value_support (tenant_id, value_version_id, source_statement_id, role)
  VALUES (p_tenant, v_version, v_statement, 'selected');
  PERFORM fact_resolve(p_tenant, p_product, p_field);
  RETURN QUERY SELECT v_version, 'written'::text;
END $$;

CREATE OR REPLACE FUNCTION fact_record_statement(
  p_tenant bigint, p_product bigint, p_field text, p_value text,
  p_kind text DEFAULT 'value', p_state text DEFAULT 'stated', p_source_system text DEFAULT 'scm',
  p_source_name text DEFAULT NULL, p_source_record text DEFAULT NULL, p_source_date date DEFAULT NULL,
  p_run bigint DEFAULT NULL, p_recorded_by bigint DEFAULT NULL
) RETURNS int
LANGUAGE sql AS $$
  SELECT version_id FROM fact_write_statement(p_tenant, p_product, p_field, p_value, p_kind, p_state,
    p_source_system, p_source_name, p_source_record, p_source_date, p_run, p_recorded_by)
$$;

-- Write a value read from an image (observed) or inferred from related
-- records (inferred), with its evidence-ladder rung and confidence.
DROP FUNCTION IF EXISTS fact_write_derived(bigint, bigint, text, text, text, text, text, text, text,
  double precision, bigint[], bigint[]);
CREATE OR REPLACE FUNCTION fact_write_derived(
  p_tenant bigint, p_product bigint, p_field text, p_value text,
  p_kind text DEFAULT 'value', p_state text DEFAULT 'observed',
  p_processing_version text DEFAULT NULL, p_basis_summary text DEFAULT NULL,
  p_basis_kind text DEFAULT NULL, p_confidence double precision DEFAULT NULL,
  p_support_version_ids bigint[] DEFAULT NULL, p_support_statement_ids bigint[] DEFAULT NULL,
  p_run bigint DEFAULT NULL
) RETURNS TABLE (version_id int, outcome text)
LANGUAGE plpgsql AS $$
DECLARE
  v_previous record;
  v_version int;
BEGIN
  IF fact_is_blank(p_value) THEN
    RETURN QUERY SELECT NULL::int, 'blank'::text;
    RETURN;
  END IF;
  IF p_state NOT IN ('observed', 'inferred') THEN
    RAISE EXCEPTION 'a derived value is observed or inferred, not %', p_state;
  END IF;
  IF p_kind NOT IN ('value', 'none', 'not_applicable', 'unknown') THEN
    RAISE EXCEPTION 'value kind % is not written by a caller', p_kind;
  END IF;
  IF p_state = 'observed'
     AND p_field IN ('manufacturer', 'model', 'origin_country', 'certificate_number', 'weight') THEN
    RAISE EXCEPTION '% is never stored as observed from an image (ledger 04.2)', p_field;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('fact:' || p_tenant || ':' || p_product || ':' || p_field));

  -- Compared with the latest reading of this state, whichever processing
  -- version wrote it: repeating an earlier reading after a
  -- different one is a change, and it becomes current again.
  SELECT v.id, fact_normalize_field(p_field, v.value) AS normalized_value, v.value_kind INTO v_previous
    FROM product_value_versions v
   WHERE v.tenant_id = p_tenant AND v.product_id = p_product AND v.field_key = p_field
     AND v.state = p_state
   ORDER BY v.id DESC
   LIMIT 1;
  IF FOUND AND v_previous.normalized_value = fact_normalize_field(p_field, p_value) AND v_previous.value_kind = p_kind THEN
    RETURN QUERY SELECT v_previous.id::int, 'unchanged'::text;
    RETURN;
  END IF;

  v_version := fact_new_version(p_tenant, p_product, p_field, p_value, p_kind, p_state,
                                p_basis_kind, p_confidence, p_processing_version, p_basis_summary, p_run);
  INSERT INTO product_value_support (tenant_id, value_version_id, supporting_version_id, role)
  SELECT p_tenant, v_version, x, CASE p_state WHEN 'observed' THEN 'visual' ELSE 'comparable' END
    FROM unnest(coalesce(p_support_version_ids, '{}')) x;
  INSERT INTO product_value_support (tenant_id, value_version_id, source_statement_id, role)
  SELECT p_tenant, v_version, x, 'supporting'
    FROM unnest(coalesce(p_support_statement_ids, '{}')) x;
  PERFORM fact_resolve(p_tenant, p_product, p_field);
  RETURN QUERY SELECT v_version, 'written'::text;
END $$;

DROP FUNCTION IF EXISTS fact_record_derived(bigint, bigint, text, text, text, text, text, text, text,
  double precision, bigint[], bigint[]);
CREATE OR REPLACE FUNCTION fact_record_derived(
  p_tenant bigint, p_product bigint, p_field text, p_value text,
  p_kind text DEFAULT 'value', p_state text DEFAULT 'observed',
  p_processing_version text DEFAULT NULL, p_basis_summary text DEFAULT NULL,
  p_basis_kind text DEFAULT NULL, p_confidence double precision DEFAULT NULL,
  p_support_version_ids bigint[] DEFAULT NULL, p_support_statement_ids bigint[] DEFAULT NULL,
  p_run bigint DEFAULT NULL
) RETURNS int
LANGUAGE sql AS $$
  SELECT version_id FROM fact_write_derived(p_tenant, p_product, p_field, p_value, p_kind, p_state,
    p_processing_version, p_basis_summary, p_basis_kind, p_confidence, p_support_version_ids,
    p_support_statement_ids, p_run)
$$;

-- ── User-facing history ────────────────────────────────────────────
-- Every version of one field, newest first: value, kind, label, the record and
-- date behind it, and whether it is the one shown. Never the internal state.
CREATE OR REPLACE FUNCTION fact_history(p_product bigint, p_field text)
RETURNS TABLE (version int, value text, value_kind text, source_label text, source_record text,
               source_date date, recorded_at timestamptz, is_active boolean)
LANGUAGE sql STABLE AS $$
  SELECT v.version, v.value, v.value_kind::text, fact_version_label(v.id), src.source_record,
         src.source_date, v.created_at, coalesce(a.active_version_id = v.id, false)
    FROM product_value_versions v
    LEFT JOIN LATERAL (
      SELECT s.source_record, s.source_date
        FROM product_value_support sup
        JOIN product_source_statements s ON s.id = sup.source_statement_id
       WHERE sup.value_version_id = v.id AND sup.role = 'selected'
       LIMIT 1) src ON true
    LEFT JOIN product_active_values a
      ON a.tenant_id = v.tenant_id AND a.product_id = v.product_id AND a.field_key = v.field_key
   WHERE v.tenant_id = fact_current_tenant() AND v.product_id = p_product AND v.field_key = p_field
   ORDER BY v.version DESC
$$;
