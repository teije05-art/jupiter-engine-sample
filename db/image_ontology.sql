-- ── Tenants (owned by the fact store; created here only when it is absent) ──

CREATE TABLE IF NOT EXISTS tenants (
  id serial PRIMARY KEY,
  slug varchar(80) NOT NULL UNIQUE,
  name varchar(160) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- The session's tenant. Raises when the session never set one, so every policy fails closed.
CREATE OR REPLACE FUNCTION image_current_tenant() RETURNS int
LANGUAGE sql STABLE AS $$
  SELECT current_setting('jupiter.tenant_id')::int
$$;

-- ── Configuration: value lists, retailer terms, category attributes, identities ──

CREATE TABLE IF NOT EXISTS image_value_list_items (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  list_key varchar(80) NOT NULL,
  value_code varchar(160) NOT NULL,
  label text NOT NULL,
  parent_code varchar(160),
  standard_ref varchar(160),
  list_version varchar(80) NOT NULL,
  CONSTRAINT image_value_list_items_uq UNIQUE (tenant_id, list_key, value_code)
);

CREATE TABLE IF NOT EXISTS image_retailer_terms (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  list_key varchar(80) NOT NULL,
  retailer_term text NOT NULL,
  value_code varchar(160) NOT NULL,
  CONSTRAINT image_retailer_terms_uq UNIQUE (tenant_id, list_key, retailer_term)
);

CREATE TABLE IF NOT EXISTS image_category_attributes (
  tenant_id int NOT NULL REFERENCES tenants(id),
  category_code varchar(160) NOT NULL,
  attribute_key varchar(80) NOT NULL,
  PRIMARY KEY (tenant_id, category_code, attribute_key)
);

CREATE TABLE IF NOT EXISTS image_identities (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  identity_key varchar(80) NOT NULL,
  display_name varchar(160) NOT NULL,
  aliases text[],
  visual_description text,
  guide_ref text,
  name_only_ambiguous boolean NOT NULL DEFAULT false,
  list_version varchar(80) NOT NULL,
  CONSTRAINT image_identities_uq UNIQUE (tenant_id, identity_key)
);

-- ── Images ────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS product_images (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  sha256 char(64) NOT NULL,
  storage_locator text NOT NULL,
  origin varchar(16) NOT NULL,
  content_type varchar(80),
  width int,
  height int,
  perceptual_hash varchar(64),
  assignment varchar(24) NOT NULL DEFAULT 'ready',
  registered_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT product_images_origin_check CHECK (origin IN ('archive', 'upload', 'workbook')),
  CONSTRAINT product_images_assignment_check
    CHECK (assignment IN ('ready', 'requires_confirmation', 'quarantined')),
  CONSTRAINT product_images_sha_check CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  CONSTRAINT product_images_uq UNIQUE (tenant_id, product_id, sha256)
);
CREATE INDEX IF NOT EXISTS product_images_product_idx ON product_images (tenant_id, product_id);

-- Registering the same file for the same product again returns the existing image.
CREATE OR REPLACE FUNCTION image_register(
  p_tenant int, p_product int, p_locator text, p_origin text, p_sha256 text,
  p_content_type text DEFAULT NULL, p_width int DEFAULT NULL, p_height int DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
  v_id bigint;
BEGIN
  INSERT INTO product_images (tenant_id, product_id, sha256, storage_locator, origin, content_type, width, height)
  VALUES (p_tenant, p_product, lower(p_sha256), p_locator, p_origin, p_content_type, p_width, p_height)
  ON CONFLICT (tenant_id, product_id, sha256) DO NOTHING
  RETURNING id INTO v_id;
  IF v_id IS NULL THEN
    SELECT id INTO v_id FROM product_images
     WHERE tenant_id = p_tenant AND product_id = p_product AND sha256 = lower(p_sha256);
  END IF;
  RETURN v_id;
END $$;

-- ── Scan runs and reads ───────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS image_scan_runs (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  run_key varchar(160) NOT NULL,
  scope varchar(16) NOT NULL,
  model_name varchar(80) NOT NULL,
  prompt_version varchar(80) NOT NULL,
  processing_version varchar(120) NOT NULL,
  value_list_version varchar(80),
  images int NOT NULL DEFAULT 0,
  reads_succeeded int NOT NULL DEFAULT 0,
  reads_failed int NOT NULL DEFAULT 0,
  observations int NOT NULL DEFAULT 0,
  refused int NOT NULL DEFAULT 0,
  status varchar(16) NOT NULL DEFAULT 'running',
  started_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz,
  CONSTRAINT image_scan_runs_scope_check CHECK (scope IN ('sample', 'catalogue', 'test')),
  CONSTRAINT image_scan_runs_status_check CHECK (status IN ('running', 'completed', 'failed')),
  CONSTRAINT image_scan_runs_key_uq UNIQUE (tenant_id, run_key)
);

CREATE OR REPLACE FUNCTION image_start_run(
  p_tenant int, p_run_key text, p_model text, p_prompt_version text, p_processing_version text,
  p_scope text DEFAULT 'sample', p_value_list_version text DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
  v_id bigint;
BEGIN
  -- The run keeps the category mapping version that was active when it started, so a read
  -- records which trait lists it was asked. NULL while the tenant has no active version.
  INSERT INTO image_scan_runs (tenant_id, run_key, scope, model_name, prompt_version, processing_version,
                               value_list_version, category_mapping_version, trait_list_version)
  VALUES (p_tenant, p_run_key, p_scope, p_model, p_prompt_version, p_processing_version, p_value_list_version,
          (SELECT v.mapping_version FROM image_category_mapping_versions v
            WHERE v.tenant_id = p_tenant AND v.status = 'active'),
          (SELECT l.trait_list_version FROM image_category_trait_lists l
             JOIN image_category_mapping_versions v ON v.tenant_id = l.tenant_id
              AND v.mapping_version = l.mapping_version AND v.status = 'active'
            WHERE l.tenant_id = p_tenant AND l.status = 'active'))
  ON CONFLICT (tenant_id, run_key) DO NOTHING
  RETURNING id INTO v_id;
  IF v_id IS NULL THEN
    SELECT id INTO v_id FROM image_scan_runs WHERE tenant_id = p_tenant AND run_key = p_run_key;
  END IF;
  RETURN v_id;
END $$;

-- One run row for a whole run; each product's progress beside it, so a restart skips finished products.
ALTER TABLE image_scan_runs ADD COLUMN IF NOT EXISTS products_completed int NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS image_scan_run_products (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  run_id bigint NOT NULL REFERENCES image_scan_runs(id) ON DELETE CASCADE,
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  status varchar(16) NOT NULL DEFAULT 'running',
  outcome varchar(24),
  images int NOT NULL DEFAULT 0,
  attempts int NOT NULL DEFAULT 1,
  started_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz,
  CONSTRAINT image_scan_run_products_status_check CHECK (status IN ('running', 'completed')),
  CONSTRAINT image_scan_run_products_outcome_check
    CHECK (outcome IS NULL OR outcome IN ('scanned', 'partial', 'failed', 'no_image', 'image_unavailable')),
  CONSTRAINT image_scan_run_products_done_check CHECK ((status = 'completed') = (outcome IS NOT NULL)),
  CONSTRAINT image_scan_run_products_uq UNIQUE (run_id, product_id)
);

-- True when the product is to be read: new to this run, or started before and never finished (a restart),
-- or (p_retry_failed) completed with outcome failed, which reopens it and takes it off the run's counters.
-- False when it already completed in this run, so nothing is read again.
DROP FUNCTION IF EXISTS image_start_product(int, bigint, int);
CREATE OR REPLACE FUNCTION image_start_product(p_tenant int, p_run bigint, p_product int,
                                               p_retry_failed boolean DEFAULT false) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
  v_status text;
  v_outcome text;
  v_images int;
BEGIN
  SELECT status, outcome, images INTO v_status, v_outcome, v_images FROM image_scan_run_products
   WHERE run_id = p_run AND product_id = p_product FOR UPDATE;
  IF v_status = 'completed' AND p_retry_failed AND v_outcome = 'failed' THEN
    UPDATE image_scan_run_products
       SET status = 'running', outcome = NULL, completed_at = NULL, images = 0, attempts = attempts + 1,
           started_at = now()
     WHERE run_id = p_run AND product_id = p_product;
    UPDATE image_scan_runs
       SET products_completed = products_completed - 1, images = images - v_images, status = 'running',
           completed_at = NULL
     WHERE id = p_run;
    RETURN true;
  ELSIF v_status = 'completed' THEN
    RETURN false;
  ELSIF v_status IS NOT NULL THEN
    UPDATE image_scan_run_products SET attempts = attempts + 1, started_at = now()
     WHERE run_id = p_run AND product_id = p_product;
  ELSE
    INSERT INTO image_scan_run_products (tenant_id, run_id, product_id)
    SELECT p_tenant, r.id, p_product FROM image_scan_runs r WHERE r.id = p_run AND r.tenant_id = p_tenant;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'image_start_product: run % not found for tenant %', p_run, p_tenant;
    END IF;
  END IF;
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION image_finish_product(
  p_tenant int, p_run bigint, p_product int, p_outcome text, p_images int
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  UPDATE image_scan_run_products
     SET status = 'completed', outcome = p_outcome, images = p_images, completed_at = now()
   WHERE tenant_id = p_tenant AND run_id = p_run AND product_id = p_product AND status = 'running';
  IF NOT FOUND THEN
    RAISE EXCEPTION 'image_finish_product: product % is not running in run %', p_product, p_run;
  END IF;
  UPDATE image_scan_runs
     SET products_completed = products_completed + 1, images = images + p_images
   WHERE id = p_run;
END $$;

CREATE OR REPLACE FUNCTION image_finish_run(p_tenant int, p_run bigint) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  UPDATE image_scan_runs SET status = 'completed', completed_at = now()
   WHERE id = p_run AND tenant_id = p_tenant;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'image_finish_run: run % not found for tenant %', p_run, p_tenant;
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS image_reads (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  run_id bigint NOT NULL REFERENCES image_scan_runs(id) ON DELETE RESTRICT,
  image_id bigint NOT NULL REFERENCES product_images(id) ON DELETE CASCADE,
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  step varchar(24) NOT NULL,
  status varchar(16) NOT NULL,
  failure_reason text,
  raw_response jsonb,
  model_name varchar(80) NOT NULL,
  prompt_version varchar(80) NOT NULL,
  latency_ms int,
  input_tokens int,
  output_tokens int,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT image_reads_step_check
    CHECK (step IN ('form_category', 'category_level_2', 'category_level_3', 'attributes',
                   'printed_battery')),
  CONSTRAINT image_reads_status_check CHECK (status IN ('succeeded', 'failed')),
  CONSTRAINT image_reads_failure_check
    CHECK ((status = 'failed') = (failure_reason IS NOT NULL AND btrim(failure_reason) <> ''))
);
ALTER TABLE image_reads DROP CONSTRAINT IF EXISTS image_reads_step_check;
ALTER TABLE image_reads ADD CONSTRAINT image_reads_step_check
  CHECK (step IN ('form_category', 'category_level_2', 'category_level_3', 'attributes',
                   'printed_battery'));
CREATE INDEX IF NOT EXISTS image_reads_image_idx ON image_reads (tenant_id, image_id, step);
CREATE INDEX IF NOT EXISTS image_reads_product_idx ON image_reads (tenant_id, product_id);

CREATE OR REPLACE FUNCTION image_record_read(
  p_tenant int, p_run bigint, p_image bigint, p_step text, p_status text, p_failure_reason text,
  p_raw jsonb, p_latency_ms int DEFAULT NULL, p_input_tokens int DEFAULT NULL, p_output_tokens int DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
  v_id bigint;
BEGIN
  INSERT INTO image_reads (tenant_id, run_id, image_id, product_id, step, status, failure_reason, raw_response,
                           model_name, prompt_version, latency_ms, input_tokens, output_tokens)
  SELECT p_tenant, r.id, i.id, i.product_id, p_step, p_status,
         CASE WHEN p_status = 'failed' THEN coalesce(nullif(btrim(p_failure_reason), ''), 'unspecified') END,
         p_raw, r.model_name, r.prompt_version, p_latency_ms, p_input_tokens, p_output_tokens
    FROM image_scan_runs r, product_images i
   WHERE r.id = p_run AND r.tenant_id = p_tenant AND i.id = p_image AND i.tenant_id = p_tenant
  RETURNING id INTO v_id;
  IF v_id IS NULL THEN
    RAISE EXCEPTION 'image_record_read: run % or image % not found for tenant %', p_run, p_image, p_tenant;
  END IF;
  UPDATE image_scan_runs
     SET reads_succeeded = reads_succeeded + (p_status = 'succeeded')::int,
         reads_failed = reads_failed + (p_status = 'failed')::int
   WHERE id = p_run;
  RETURN v_id;
END $$;

-- ── Observations ──────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS product_image_observations (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  image_id bigint NOT NULL REFERENCES product_images(id) ON DELETE CASCADE,
  read_id bigint NOT NULL REFERENCES image_reads(id) ON DELETE RESTRICT,
  field_key varchar(80) NOT NULL,
  answer_kind varchar(16) NOT NULL,
  value text,
  original_text text,
  detail jsonb,
  confidence double precision,
  confidence_basis varchar(24),
  model_name varchar(80) NOT NULL,
  prompt_version varchar(80) NOT NULL,
  processing_version varchar(120) NOT NULL,
  version int NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT product_image_observations_kind_check
    CHECK (answer_kind IN ('value', 'not_visible', 'refused')),
  CONSTRAINT product_image_observations_value_check
    CHECK ((answer_kind = 'value') = (value IS NOT NULL AND btrim(value) <> '')),
  CONSTRAINT product_image_observations_confidence_check
    CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
  CONSTRAINT product_image_observations_basis_check CHECK (confidence_basis IS NULL OR confidence_basis IN
    ('views_agree', 'runs_agree', 'models_agree', 'support_check', 'single_read')),
  CONSTRAINT product_image_observations_field_check CHECK (field_key NOT IN
    ('material', 'manufacturer', 'model', 'origin', 'origin_country', 'certificate_number', 'weight'))
);
-- models_agree: a second model read the same image (the narrow scan's check of a battery cue).
ALTER TABLE product_image_observations DROP CONSTRAINT IF EXISTS product_image_observations_basis_check;
ALTER TABLE product_image_observations ADD CONSTRAINT product_image_observations_basis_check
  CHECK (confidence_basis IS NULL OR confidence_basis IN
    ('views_agree', 'runs_agree', 'models_agree', 'support_check', 'single_read'));
CREATE INDEX IF NOT EXISTS product_image_observations_lookup_idx
  ON product_image_observations (tenant_id, image_id, field_key, version);
CREATE INDEX IF NOT EXISTS product_image_observations_product_idx
  ON product_image_observations (tenant_id, product_id, field_key);

-- Records one answer. A rescan writes the next version; several values of one field from the same read
-- share a version. Refuses an observation on a failed read.
CREATE OR REPLACE FUNCTION image_record_observation(
  p_tenant int, p_read bigint, p_field text, p_answer_kind text, p_value text, p_original_text text,
  p_confidence double precision, p_confidence_basis text, p_detail jsonb DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
  v_read image_reads%ROWTYPE;
  v_processing text;
  v_version int;
  v_id bigint;
BEGIN
  SELECT * INTO v_read FROM image_reads WHERE id = p_read AND tenant_id = p_tenant;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'image_record_observation: read % not found for tenant %', p_read, p_tenant;
  END IF;
  IF v_read.status <> 'succeeded' THEN
    RAISE EXCEPTION 'image_record_observation: read % failed; a failed read owns no observations', p_read;
  END IF;
  SELECT processing_version INTO v_processing FROM image_scan_runs WHERE id = v_read.run_id;
  -- Serialise version numbering per image and field.
  PERFORM pg_advisory_xact_lock(hashtextextended(p_tenant || ':' || v_read.image_id || ':' || p_field, 0));
  SELECT o.version INTO v_version FROM product_image_observations o
   WHERE o.tenant_id = p_tenant AND o.image_id = v_read.image_id AND o.field_key = p_field
     AND o.read_id = p_read
   LIMIT 1;
  IF v_version IS NULL THEN
    SELECT coalesce(max(o.version), 0) + 1 INTO v_version FROM product_image_observations o
     WHERE o.tenant_id = p_tenant AND o.image_id = v_read.image_id AND o.field_key = p_field;
  END IF;
  INSERT INTO product_image_observations (tenant_id, product_id, image_id, read_id, field_key, answer_kind,
    value, original_text, detail, confidence, confidence_basis, model_name, prompt_version,
    processing_version, version)
  VALUES (p_tenant, v_read.product_id, v_read.image_id, p_read, p_field, p_answer_kind,
    CASE WHEN p_answer_kind = 'value' THEN p_value END, p_original_text, p_detail, p_confidence,
    p_confidence_basis, v_read.model_name, v_read.prompt_version, v_processing, v_version)
  RETURNING id INTO v_id;
  UPDATE image_scan_runs
     SET observations = observations + 1, refused = refused + (p_answer_kind = 'refused')::int
   WHERE id = v_read.run_id;
  RETURN v_id;
END $$;

-- Latest version of every image and field.
CREATE OR REPLACE VIEW image_observations_current WITH (security_invoker = true) AS
  SELECT o.*
    FROM product_image_observations o
   WHERE o.version = (SELECT max(x.version) FROM product_image_observations x
                       WHERE x.tenant_id = o.tenant_id AND x.image_id = o.image_id AND x.field_key = o.field_key);

CREATE OR REPLACE FUNCTION image_observation_history(p_image bigint, p_field text)
RETURNS SETOF product_image_observations
LANGUAGE sql STABLE AS $$
  SELECT * FROM product_image_observations
   WHERE image_id = p_image AND field_key = p_field
   ORDER BY version DESC, id
$$;

-- One state per product: registered images, a recorded photo not in our copy, or no photo recorded.
CREATE OR REPLACE VIEW image_product_state WITH (security_invoker = true) AS
  SELECT p.id AS product_id,
         CASE
           WHEN EXISTS (SELECT 1 FROM product_images i WHERE i.product_id = p.id) THEN 'has_images'
           WHEN EXISTS (SELECT 1 FROM product_assets a WHERE a.product_id = p.id AND a.asset_type = 'photo')
             THEN 'image_unavailable'
           ELSE 'no_image'
         END AS state
    FROM products p;

-- A run's counters against what its rows hold. Every column pair must agree for the run to reconcile.
CREATE OR REPLACE VIEW image_scan_run_reconciliation WITH (security_invoker = true) AS
  SELECT r.id AS run_id, r.run_key, r.status,
         r.reads_succeeded + r.reads_failed AS reads_recorded,
         (SELECT count(*) FROM image_reads x WHERE x.run_id = r.id)::int AS reads_counted,
         r.observations,
         (SELECT count(*) FROM product_image_observations o JOIN image_reads x ON x.id = o.read_id
           WHERE x.run_id = r.id)::int AS observations_counted,
         r.products_completed,
         (SELECT count(*) FROM image_scan_run_products p WHERE p.run_id = r.id AND p.status = 'completed')::int
           AS products_counted,
         (SELECT count(*) FROM image_scan_run_products p WHERE p.run_id = r.id AND p.status = 'running')::int
           AS products_unfinished,
         r.images,
         (SELECT coalesce(sum(p.images), 0) FROM image_scan_run_products p WHERE p.run_id = r.id)::int
           AS images_counted,
         (r.reads_succeeded + r.reads_failed = (SELECT count(*) FROM image_reads x WHERE x.run_id = r.id)
          AND r.observations = (SELECT count(*) FROM product_image_observations o JOIN image_reads x
                                  ON x.id = o.read_id WHERE x.run_id = r.id)
          AND r.products_completed = (SELECT count(*) FROM image_scan_run_products p
                                       WHERE p.run_id = r.id AND p.status = 'completed')
          AND r.images = (SELECT coalesce(sum(p.images), 0) FROM image_scan_run_products p WHERE p.run_id = r.id))
           AS reconciles
    FROM image_scan_runs r;


CREATE TABLE IF NOT EXISTS image_product_findings (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  processing_version varchar(120) NOT NULL,
  rules_version varchar(80) NOT NULL,
  printed_country text,
  printed_statement text,
  battery_evidence varchar(16) NOT NULL,
  second_model varchar(16),
  image_id bigint REFERENCES product_images(id) ON DELETE SET NULL,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT image_product_findings_evidence_check
    CHECK (battery_evidence IN ('battery', 'power', 'undetermined', 'none')),
  CONSTRAINT image_product_findings_second_check
    CHECK ((second_model IS NULL) = (battery_evidence <> 'battery')
           AND (second_model IS NULL OR second_model IN ('agrees', 'disagrees', 'failed', 'not_read'))),
  CONSTRAINT image_product_findings_country_check
    CHECK ((printed_country IS NULL) = (printed_statement IS NULL)),
  CONSTRAINT image_product_findings_uq UNIQUE (tenant_id, product_id, processing_version)
);
ALTER TABLE image_product_findings ADD COLUMN IF NOT EXISTS country_spellings text[];

-- ── Category mapping: retailer categories mapped to a standard taxonomy ──
-- The category stays the retailer's own tree. A mapping only selects the extra traits a category is asked.
-- A mapping version is proposed, judged on a sample by an independent checker, and used only once it meets
-- its bar. Rows are written once; a re-map is a new version.

ALTER TABLE image_scan_runs ADD COLUMN IF NOT EXISTS category_mapping_version varchar(80);

CREATE TABLE IF NOT EXISTS image_category_mapping_versions (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  mapping_version varchar(80) NOT NULL,
  standard_version varchar(80) NOT NULL,
  status varchar(16) NOT NULL DEFAULT 'proposed',
  bar double precision NOT NULL,
  min_judged int NOT NULL,
  largest_max_wrong int NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now(),
  activated_at timestamptz,
  CONSTRAINT image_category_mapping_versions_status_check
    CHECK (status IN ('proposed', 'active', 'retired', 'withdrawn')),
  CONSTRAINT image_category_mapping_versions_bar_check CHECK (bar > 0 AND bar <= 1 AND min_judged >= 1),
  CONSTRAINT image_category_mapping_versions_uq UNIQUE (tenant_id, mapping_version)
);
ALTER TABLE image_category_mapping_versions DROP CONSTRAINT IF EXISTS image_category_mapping_versions_status_check;
ALTER TABLE image_category_mapping_versions ADD CONSTRAINT image_category_mapping_versions_status_check
  CHECK (status IN ('proposed', 'active', 'retired', 'withdrawn'));
CREATE UNIQUE INDEX IF NOT EXISTS image_category_mapping_versions_one_active
  ON image_category_mapping_versions (tenant_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS image_category_mappings (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  mapping_version varchar(80) NOT NULL,
  category_code varchar(160) NOT NULL,
  outcome varchar(16) NOT NULL,
  standard_ref varchar(160),
  method text NOT NULL,
  evidence jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT image_category_mappings_outcome_check CHECK (outcome IN ('mapped', 'no_fit')),
  CONSTRAINT image_category_mappings_ref_check CHECK ((outcome = 'mapped') = (standard_ref IS NOT NULL)),
  CONSTRAINT image_category_mappings_uq UNIQUE (tenant_id, mapping_version, category_code),
  CONSTRAINT image_category_mappings_version_fk FOREIGN KEY (tenant_id, mapping_version)
    REFERENCES image_category_mapping_versions (tenant_id, mapping_version)
);

CREATE TABLE IF NOT EXISTS image_category_mapping_checks (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  mapping_version varchar(80) NOT NULL,
  category_code varchar(160) NOT NULL,
  sample varchar(16) NOT NULL,
  verdict varchar(16) NOT NULL,
  checker text NOT NULL,
  note text,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT image_category_mapping_checks_sample_check CHECK (sample IN ('even', 'largest', 'corrected')),
  CONSTRAINT image_category_mapping_checks_verdict_check
    CHECK (verdict IN ('right', 'right_broad', 'wrong', 'no_fit_right', 'fit_exists')),
  CONSTRAINT image_category_mapping_checks_uq UNIQUE (tenant_id, mapping_version, category_code, sample, checker),
  CONSTRAINT image_category_mapping_checks_mapping_fk FOREIGN KEY (tenant_id, mapping_version, category_code)
    REFERENCES image_category_mappings (tenant_id, mapping_version, category_code)
);

ALTER TABLE image_category_mapping_checks DROP CONSTRAINT IF EXISTS image_category_mapping_checks_sample_check;
ALTER TABLE image_category_mapping_checks ADD CONSTRAINT image_category_mapping_checks_sample_check
  CHECK (sample IN ('even', 'largest', 'corrected'));

-- The trait lists carry the mapping version they were derived from. Rows written without one ('unversioned')
-- are a tenant's own configuration and are asked only while the tenant has no active version.
ALTER TABLE image_category_attributes
  ADD COLUMN IF NOT EXISTS mapping_version varchar(80) NOT NULL DEFAULT 'unversioned';
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid
                   AND a.attnum = ANY (c.conkey)
                  WHERE c.conrelid = 'image_category_attributes'::regclass AND c.contype = 'p'
                    AND a.attname = 'mapping_version') THEN
    ALTER TABLE image_category_attributes DROP CONSTRAINT image_category_attributes_pkey;
    ALTER TABLE image_category_attributes
      ADD PRIMARY KEY (tenant_id, mapping_version, category_code, attribute_key);
  END IF;
END $$;

-- A mapping row and a check are written once: no update, no delete, whatever the role's table grants.
CREATE OR REPLACE FUNCTION image_category_mapping_written_once() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% rows are written once; a correction is a new mapping version', TG_TABLE_NAME
    USING ERRCODE = 'restrict_violation';
END $$;
DROP TRIGGER IF EXISTS image_category_mappings_written_once ON image_category_mappings;
CREATE TRIGGER image_category_mappings_written_once BEFORE UPDATE OR DELETE ON image_category_mappings
  FOR EACH ROW EXECUTE FUNCTION image_category_mapping_written_once();
DROP TRIGGER IF EXISTS image_category_mapping_checks_written_once ON image_category_mapping_checks;
CREATE TRIGGER image_category_mapping_checks_written_once BEFORE UPDATE OR DELETE ON image_category_mapping_checks
  FOR EACH ROW EXECUTE FUNCTION image_category_mapping_written_once();

CREATE OR REPLACE FUNCTION image_register_category_mapping_version(
  p_tenant int, p_version text, p_standard_version text, p_bar double precision, p_min_judged int,
  p_largest_max_wrong int DEFAULT 1
) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_row image_category_mapping_versions;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'category mapping: tenant % is not the session tenant', p_tenant;
  END IF;
  INSERT INTO image_category_mapping_versions (tenant_id, mapping_version, standard_version, bar, min_judged,
                                               largest_max_wrong)
  VALUES (p_tenant, p_version, p_standard_version, p_bar, p_min_judged, p_largest_max_wrong)
  ON CONFLICT (tenant_id, mapping_version) DO NOTHING;
  SELECT * INTO v_row FROM image_category_mapping_versions
   WHERE tenant_id = p_tenant AND mapping_version = p_version;
  -- Registering again is a no-op; the bar of a registered version cannot be changed.
  IF (v_row.standard_version, v_row.bar, v_row.min_judged, v_row.largest_max_wrong)
     IS DISTINCT FROM (p_standard_version, p_bar, p_min_judged, p_largest_max_wrong) THEN
    RAISE EXCEPTION 'category mapping version % is already registered with another standard or bar', p_version;
  END IF;
END $$;

-- 'written', or 'unchanged' when the same answer is already there. Another answer for the same version and
-- category is refused, as is a category outside the tenant's tree and a version that is not 'proposed'.
CREATE OR REPLACE FUNCTION image_record_category_mapping(
  p_tenant int, p_version text, p_category text, p_outcome text, p_standard_ref text, p_method text,
  p_evidence jsonb DEFAULT NULL
) RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
  v_status text;
  v_existing image_category_mappings;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'category mapping: tenant % is not the session tenant', p_tenant;
  END IF;
  SELECT status INTO v_status FROM image_category_mapping_versions
   WHERE tenant_id = p_tenant AND mapping_version = p_version;
  IF v_status IS NULL THEN
    RAISE EXCEPTION 'category mapping version % is not registered', p_version;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM image_value_list_items
                  WHERE tenant_id = p_tenant AND list_key = 'category' AND value_code = p_category) THEN
    RAISE EXCEPTION 'category % is not in the tenant''s category tree', p_category;
  END IF;
  SELECT * INTO v_existing FROM image_category_mappings
   WHERE tenant_id = p_tenant AND mapping_version = p_version AND category_code = p_category;
  IF FOUND THEN
    IF (v_existing.outcome, v_existing.standard_ref) IS NOT DISTINCT FROM (p_outcome, p_standard_ref) THEN
      RETURN 'unchanged';
    END IF;
    RAISE EXCEPTION 'category % already has an answer in version %; a correction is a new version',
      p_category, p_version;
  END IF;
  IF v_status <> 'proposed' THEN
    RAISE EXCEPTION 'category mapping version % is %; rows are added only while it is proposed', p_version, v_status;
  END IF;
  INSERT INTO image_category_mappings (tenant_id, mapping_version, category_code, outcome, standard_ref, method,
                                       evidence)
  VALUES (p_tenant, p_version, p_category, p_outcome, p_standard_ref, p_method, p_evidence);
  RETURN 'written';
END $$;

-- One verdict per checker for a sampled category. The verdict must belong to the proposal's kind.
CREATE OR REPLACE FUNCTION image_record_category_mapping_check(
  p_tenant int, p_version text, p_category text, p_sample text, p_verdict text, p_checker text,
  p_note text DEFAULT NULL
) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_outcome text;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'category mapping: tenant % is not the session tenant', p_tenant;
  END IF;
  SELECT outcome INTO v_outcome FROM image_category_mappings
   WHERE tenant_id = p_tenant AND mapping_version = p_version AND category_code = p_category;
  IF v_outcome IS NULL THEN
    RAISE EXCEPTION 'category % has no row in mapping version %', p_category, p_version;
  END IF;
  IF (v_outcome = 'mapped') <> (p_verdict IN ('right', 'right_broad', 'wrong')) THEN
    RAISE EXCEPTION 'verdict % does not belong to a % proposal', p_verdict, v_outcome;
  END IF;
  INSERT INTO image_category_mapping_checks (tenant_id, mapping_version, category_code, sample, verdict, checker,
                                             note)
  VALUES (p_tenant, p_version, p_category, p_sample, p_verdict, p_checker, p_note)
  ON CONFLICT (tenant_id, mapping_version, category_code, sample, checker) DO NOTHING;
END $$;

-- The verdict that decides for a sampled category: the latest check, so a later check by another checker
-- replaces the first without rewriting it.
CREATE OR REPLACE VIEW image_category_mapping_verdicts AS
  SELECT DISTINCT ON (c.tenant_id, c.mapping_version, c.category_code, c.sample)
         c.tenant_id, c.mapping_version, c.category_code, c.sample, m.outcome, c.verdict, c.checker
    FROM image_category_mapping_checks c
    JOIN image_category_mappings m ON m.tenant_id = c.tenant_id AND m.mapping_version = c.mapping_version
     AND m.category_code = c.category_code
   WHERE c.tenant_id = image_current_tenant()
   ORDER BY c.tenant_id, c.mapping_version, c.category_code, c.sample, c.id DESC;

-- Why a version may not be activated, or NULL when it meets its bar: enough judged mapped rows
-- in the even sample with the share right at the bar or above, and the largest categories judged with at most
-- the allowed number wrong. No-fit rows and the 'corrected' sample carry no bar. A category's latest check
-- decides. Read by the activation function and by the versions table's own guard.
CREATE OR REPLACE FUNCTION image_category_mapping_bar_failure(p_tenant int, p_version text) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
  v_version image_category_mapping_versions;
  v_even int; v_even_wrong int; v_largest int; v_largest_wrong int;
BEGIN
  SELECT * INTO v_version FROM image_category_mapping_versions
   WHERE tenant_id = p_tenant AND mapping_version = p_version;
  IF NOT FOUND THEN
    RETURN format('category mapping version %s is not registered', p_version);
  END IF;
  SELECT count(*) FILTER (WHERE sample = 'even'), count(*) FILTER (WHERE sample = 'even' AND verdict = 'wrong'),
         count(*) FILTER (WHERE sample = 'largest'), count(*) FILTER (WHERE sample = 'largest' AND verdict = 'wrong')
    INTO v_even, v_even_wrong, v_largest, v_largest_wrong
    FROM (SELECT DISTINCT ON (c.category_code, c.sample) c.sample, c.verdict
            FROM image_category_mapping_checks c
            JOIN image_category_mappings m ON m.tenant_id = c.tenant_id AND m.mapping_version = c.mapping_version
             AND m.category_code = c.category_code
           WHERE c.tenant_id = p_tenant AND c.mapping_version = p_version AND m.outcome = 'mapped'
           ORDER BY c.category_code, c.sample, c.id DESC) latest;
  IF v_even < v_version.min_judged THEN
    RETURN format('category mapping version %s: %s judged mapped rows in the even sample, fewer than %s',
                  p_version, v_even, v_version.min_judged);
  END IF;
  IF (v_even - v_even_wrong)::double precision / v_even + 1e-9 < v_version.bar THEN
    RETURN format('category mapping version %s: %s of %s judged mapped rows are right, below the bar of %s',
                  p_version, v_even - v_even_wrong, v_even, v_version.bar);
  END IF;
  IF v_largest = 0 THEN
    RETURN format('category mapping version %s: the largest categories have not been judged', p_version);
  END IF;
  IF v_largest_wrong > v_version.largest_max_wrong THEN
    RETURN format('category mapping version %s: %s wrong among the largest categories, more than %s',
                  p_version, v_largest_wrong, v_version.largest_max_wrong);
  END IF;
  RETURN NULL;
END $$;

-- Activates a version only at or above its bar. The version that was active is retired; a refusal changes
-- nothing. This function is the only way a version's status changes: the table's guard below refuses a direct
-- UPDATE, and checks the bar again itself.
CREATE OR REPLACE FUNCTION image_activate_category_mapping(p_tenant int, p_version text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_status text;
  v_reason text;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'category mapping: tenant % is not the session tenant', p_tenant;
  END IF;
  SELECT status INTO v_status FROM image_category_mapping_versions
   WHERE tenant_id = p_tenant AND mapping_version = p_version FOR UPDATE;
  IF v_status = 'active' THEN
    RETURN;
  END IF;
  IF v_status = 'withdrawn' THEN
    RAISE EXCEPTION 'category mapping version % is withdrawn and can never be activated', p_version;
  END IF;
  IF v_status <> 'proposed' THEN
    RAISE EXCEPTION 'category mapping version % is %; only a proposed version is activated', p_version, v_status;
  END IF;
  v_reason := image_category_mapping_bar_failure(p_tenant, p_version);
  IF v_reason IS NOT NULL THEN
    RAISE EXCEPTION '%', v_reason;
  END IF;
  PERFORM set_config('jupiter.category_mapping_activation', p_tenant || ':' || p_version, true);
  -- The trait list in use was derived from the version being retired, so it is retired with it, in this
  -- transaction: no list reads 'active' under a retired mapping version.
  PERFORM set_config('jupiter.category_trait_list_activation', p_tenant || ':mapping:' || p_version, true);
  UPDATE image_category_trait_lists SET status = 'retired' WHERE tenant_id = p_tenant AND status = 'active';
  PERFORM set_config('jupiter.category_trait_list_activation', '', true);
  UPDATE image_category_mapping_versions SET status = 'retired'
   WHERE tenant_id = p_tenant AND status = 'active';
  UPDATE image_category_mapping_versions SET status = 'active', activated_at = now()
   WHERE tenant_id = p_tenant AND mapping_version = p_version;
  PERFORM set_config('jupiter.category_mapping_activation', '', true);
END $$;

-- Withdraws a proposed version that a later one superseded, so that it can never be activated: activating it
-- would retire the version in use. Only a proposed version can be withdrawn; its rows stay readable.
CREATE OR REPLACE FUNCTION image_withdraw_category_mapping(p_tenant int, p_version text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_status text;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'category mapping: tenant % is not the session tenant', p_tenant;
  END IF;
  SELECT status INTO v_status FROM image_category_mapping_versions
   WHERE tenant_id = p_tenant AND mapping_version = p_version FOR UPDATE;
  IF v_status IS NULL THEN
    RAISE EXCEPTION 'category mapping version % is not registered', p_version;
  END IF;
  IF v_status = 'withdrawn' THEN
    RETURN;
  END IF;
  IF v_status <> 'proposed' THEN
    RAISE EXCEPTION 'category mapping version % is %; only a proposed version can be withdrawn', p_version, v_status;
  END IF;
  PERFORM set_config('jupiter.category_mapping_activation', 'withdraw:' || p_tenant || ':' || p_version, true);
  UPDATE image_category_mapping_versions SET status = 'withdrawn'
   WHERE tenant_id = p_tenant AND mapping_version = p_version;
  PERFORM set_config('jupiter.category_mapping_activation', '', true);
END $$;

-- The second lock: whatever the role's grants, a version's status changes only inside the
-- activation function, a version becomes active only at its bar, its standard and bar never change once
-- registered, and a version is never deleted.
CREATE OR REPLACE FUNCTION image_category_mapping_version_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  v_marker text := coalesce(current_setting('jupiter.category_mapping_activation', true), '');
  v_reason text;
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'a category mapping version is never deleted' USING ERRCODE = 'restrict_violation';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'proposed' OR NEW.activated_at IS NOT NULL THEN
      RAISE EXCEPTION 'a category mapping version is registered as proposed' USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.tenant_id, NEW.mapping_version, NEW.standard_version, NEW.bar, NEW.min_judged, NEW.largest_max_wrong)
     IS DISTINCT FROM
     (OLD.tenant_id, OLD.mapping_version, OLD.standard_version, OLD.bar, OLD.min_judged, OLD.largest_max_wrong) THEN
    RAISE EXCEPTION 'the standard and the bar of category mapping version % cannot change', OLD.mapping_version
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status OR NEW.activated_at IS DISTINCT FROM OLD.activated_at THEN
    IF OLD.status = 'withdrawn' THEN
      RAISE EXCEPTION 'category mapping version % is withdrawn; its status never changes again', OLD.mapping_version
        USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'withdrawn' THEN
      -- Only a proposed version, only inside image_withdraw_category_mapping.
      IF OLD.status <> 'proposed' OR NEW.activated_at IS DISTINCT FROM OLD.activated_at
         OR v_marker <> 'withdraw:' || NEW.tenant_id || ':' || NEW.mapping_version THEN
        RAISE EXCEPTION 'category mapping version % is withdrawn only through image_withdraw_category_mapping',
          OLD.mapping_version USING ERRCODE = 'restrict_violation';
      END IF;
      RETURN NEW;
    END IF;
    IF v_marker = '' OR split_part(v_marker, ':', 1) <> NEW.tenant_id::text
       OR NOT ((OLD.status = 'active' AND NEW.status = 'retired')
               OR (OLD.status = 'proposed' AND NEW.status = 'active')) THEN
      RAISE EXCEPTION 'the status of category mapping version % changes only through image_activate_category_mapping',
        OLD.mapping_version USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'active' THEN
      v_reason := CASE WHEN v_marker <> NEW.tenant_id || ':' || NEW.mapping_version
                       THEN 'another version is being activated'
                       ELSE image_category_mapping_bar_failure(NEW.tenant_id, NEW.mapping_version) END;
      IF v_reason IS NOT NULL THEN
        RAISE EXCEPTION '%', v_reason USING ERRCODE = 'restrict_violation';
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS image_category_mapping_versions_guard ON image_category_mapping_versions;
CREATE TRIGGER image_category_mapping_versions_guard BEFORE INSERT OR UPDATE OR DELETE
  ON image_category_mapping_versions FOR EACH ROW EXECUTE FUNCTION image_category_mapping_version_guard();

-- The standard category of a retailer category under the tenant's active version: its own row, else its
-- parent's, up the tree. An explicit no_fit row ends the walk. Always one row; standard_ref is NULL when the
-- category is unmapped, no_fit, or the tenant has no active version.
CREATE OR REPLACE FUNCTION image_category_standard(p_tenant int, p_category text)
RETURNS TABLE (standard_ref text, resolved_from text, mapping_version text)
LANGUAGE plpgsql STABLE AS $$
DECLARE
  v_version text;
  v_code text := p_category;
  v_row image_category_mappings;
  v_steps int := 0;
BEGIN
  SELECT v.mapping_version INTO v_version FROM image_category_mapping_versions v
   WHERE v.tenant_id = p_tenant AND v.status = 'active';
  WHILE v_version IS NOT NULL AND v_code IS NOT NULL AND v_steps < 16 LOOP
    SELECT * INTO v_row FROM image_category_mappings m
     WHERE m.tenant_id = p_tenant AND m.mapping_version = v_version AND m.category_code = v_code;
    IF FOUND THEN
      RETURN QUERY SELECT v_row.standard_ref::text, v_code, v_version;
      RETURN;
    END IF;
    v_code := (SELECT i.parent_code FROM image_value_list_items i
                WHERE i.tenant_id = p_tenant AND i.list_key = 'category' AND i.value_code = v_code);
    v_steps := v_steps + 1;
  END LOOP;
  RETURN QUERY SELECT NULL::text, NULL::text, v_version;
END $$;

-- ── Which standard attributes a photo can show (engine data), and a tenant's trait lists ──
-- Whether a photo can show an attribute of the standard taxonomy does not depend on the retailer, so the list
-- is shared: no tenant column, no row-level security, readable by every role. It holds attribute handles of
-- the standard and their class only, never retailer data. Rows are written once, by the table's owner (the
-- loader of the tracked list); a changed class is a new list version.

CREATE TABLE IF NOT EXISTS image_standard_attribute_readability (
  list_version varchar(80) NOT NULL,
  standard_version varchar(80) NOT NULL,
  attribute_handle varchar(160) NOT NULL,
  class varchar(16) NOT NULL,
  rule varchar(40),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (list_version, attribute_handle),
  -- visible: seen on the product in a photo, and the only class asked. printed: known only if printed, so the
  -- printed-text read covers it. core: read by the core set or the narrow rules (one reader per fact).
  CONSTRAINT image_standard_attribute_readability_class_check
    CHECK (class IN ('visible', 'visible_doubt', 'printed', 'not_visible', 'core'))
);
ALTER TABLE image_standard_attribute_readability
  DROP CONSTRAINT IF EXISTS image_standard_attribute_readability_class_check;
ALTER TABLE image_standard_attribute_readability ADD CONSTRAINT image_standard_attribute_readability_class_check
  CHECK (class IN ('visible', 'visible_doubt', 'printed', 'not_visible', 'core'));

CREATE OR REPLACE FUNCTION image_standard_attribute_readability_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP <> 'INSERT' THEN
    RAISE EXCEPTION 'the readability list is written once; a changed class is a new list version'
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner
                  WHERE c.oid = TG_RELID AND (r.rolname = current_user
                         OR (SELECT u.rolsuper FROM pg_roles u WHERE u.rolname = current_user))) THEN
    RAISE EXCEPTION 'the readability list is engine data: only its owner loads it' USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS image_standard_attribute_readability_guard ON image_standard_attribute_readability;
CREATE TRIGGER image_standard_attribute_readability_guard BEFORE INSERT OR UPDATE OR DELETE
  ON image_standard_attribute_readability FOR EACH ROW EXECUTE FUNCTION image_standard_attribute_readability_guard();

-- A tenant's trait lists are derived from its mapping version and a readability list version, with a cap on
-- the extras per category. They are tenant data and carry their own version beside the mapping version, so a
-- new readability list gives new trait lists without a new mapping. A list is asked only once it is active,
-- and only while its mapping version is the active one.
CREATE TABLE IF NOT EXISTS image_category_trait_lists (
  id bigserial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  trait_list_version varchar(80) NOT NULL,
  mapping_version varchar(80) NOT NULL,
  readability_version varchar(80) NOT NULL,
  cap int NOT NULL,
  status varchar(16) NOT NULL DEFAULT 'proposed',
  created_at timestamptz NOT NULL DEFAULT now(),
  activated_at timestamptz,
  CONSTRAINT image_category_trait_lists_status_check
    CHECK (status IN ('proposed', 'active', 'retired', 'withdrawn')),
  CONSTRAINT image_category_trait_lists_cap_check CHECK (cap >= 1),
  CONSTRAINT image_category_trait_lists_uq UNIQUE (tenant_id, trait_list_version),
  CONSTRAINT image_category_trait_lists_mapping_fk FOREIGN KEY (tenant_id, mapping_version)
    REFERENCES image_category_mapping_versions (tenant_id, mapping_version)
);
ALTER TABLE image_category_trait_lists DROP CONSTRAINT IF EXISTS image_category_trait_lists_status_check;
ALTER TABLE image_category_trait_lists ADD CONSTRAINT image_category_trait_lists_status_check
  CHECK (status IN ('proposed', 'active', 'retired', 'withdrawn'));
CREATE UNIQUE INDEX IF NOT EXISTS image_category_trait_lists_one_active
  ON image_category_trait_lists (tenant_id) WHERE status = 'active';

ALTER TABLE image_scan_runs ADD COLUMN IF NOT EXISTS trait_list_version varchar(80);
ALTER TABLE image_category_attributes
  ADD COLUMN IF NOT EXISTS trait_list_version varchar(80) NOT NULL DEFAULT 'unversioned';
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid
                   AND a.attnum = ANY (c.conkey)
                  WHERE c.conrelid = 'image_category_attributes'::regclass AND c.contype = 'p'
                    AND a.attname = 'trait_list_version') THEN
    ALTER TABLE image_category_attributes DROP CONSTRAINT image_category_attributes_pkey;
    ALTER TABLE image_category_attributes
      ADD PRIMARY KEY (tenant_id, mapping_version, trait_list_version, category_code, attribute_key);
  END IF;
END $$;

CREATE OR REPLACE FUNCTION image_register_category_trait_list(
  p_tenant int, p_version text, p_mapping_version text, p_readability_version text, p_cap int
) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_row image_category_trait_lists;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'trait list: tenant % is not the session tenant', p_tenant;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM image_standard_attribute_readability WHERE list_version = p_readability_version) THEN
    RAISE EXCEPTION 'readability list % is not loaded', p_readability_version;
  END IF;
  INSERT INTO image_category_trait_lists (tenant_id, trait_list_version, mapping_version, readability_version, cap)
  VALUES (p_tenant, p_version, p_mapping_version, p_readability_version, p_cap)
  ON CONFLICT (tenant_id, trait_list_version) DO NOTHING;
  SELECT * INTO v_row FROM image_category_trait_lists WHERE tenant_id = p_tenant AND trait_list_version = p_version;
  IF (v_row.mapping_version, v_row.readability_version, v_row.cap)
     IS DISTINCT FROM (p_mapping_version, p_readability_version, p_cap) THEN
    RAISE EXCEPTION 'trait list % is already registered with another mapping, readability list or cap', p_version;
  END IF;
END $$;

-- Activates a trait list. Its mapping version must be the tenant's active one; the list that was active is
-- retired. This function is the only way a list's status changes (the guard below).
CREATE OR REPLACE FUNCTION image_activate_category_trait_list(p_tenant int, p_version text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_row image_category_trait_lists;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'trait list: tenant % is not the session tenant', p_tenant;
  END IF;
  SELECT * INTO v_row FROM image_category_trait_lists
   WHERE tenant_id = p_tenant AND trait_list_version = p_version FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'trait list % is not registered', p_version;
  END IF;
  IF v_row.status = 'active' THEN
    RETURN;
  END IF;
  IF v_row.status <> 'proposed' THEN  -- a withdrawn or retired list is never activated
    RAISE EXCEPTION 'trait list % is %; only a proposed list is activated', p_version, v_row.status;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM image_category_mapping_versions v WHERE v.tenant_id = p_tenant
                    AND v.mapping_version = v_row.mapping_version AND v.status = 'active') THEN
    RAISE EXCEPTION 'trait list % was derived from mapping version %, which is not the active one',
      p_version, v_row.mapping_version;
  END IF;
  PERFORM set_config('jupiter.category_trait_list_activation', p_tenant || ':' || p_version, true);
  UPDATE image_category_trait_lists SET status = 'retired' WHERE tenant_id = p_tenant AND status = 'active';
  UPDATE image_category_trait_lists SET status = 'active', activated_at = now()
   WHERE tenant_id = p_tenant AND trait_list_version = p_version;
  PERFORM set_config('jupiter.category_trait_list_activation', '', true);
END $$;

-- Withdraws a proposed trait list that a later one superseded, so that it can never be activated.
CREATE OR REPLACE FUNCTION image_withdraw_category_trait_list(p_tenant int, p_version text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_status text;
BEGIN
  IF p_tenant IS DISTINCT FROM image_current_tenant() THEN
    RAISE EXCEPTION 'trait list: tenant % is not the session tenant', p_tenant;
  END IF;
  SELECT status INTO v_status FROM image_category_trait_lists
   WHERE tenant_id = p_tenant AND trait_list_version = p_version FOR UPDATE;
  IF v_status IS NULL THEN
    RAISE EXCEPTION 'trait list % is not registered', p_version;
  END IF;
  IF v_status = 'withdrawn' THEN
    RETURN;
  END IF;
  IF v_status <> 'proposed' THEN
    RAISE EXCEPTION 'trait list % is %; only a proposed list can be withdrawn', p_version, v_status;
  END IF;
  PERFORM set_config('jupiter.category_trait_list_activation', 'withdraw:' || p_tenant || ':' || p_version, true);
  UPDATE image_category_trait_lists SET status = 'withdrawn'
   WHERE tenant_id = p_tenant AND trait_list_version = p_version;
  PERFORM set_config('jupiter.category_trait_list_activation', '', true);
END $$;

CREATE OR REPLACE FUNCTION image_category_trait_list_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  v_marker text := coalesce(current_setting('jupiter.category_trait_list_activation', true), '');
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'a trait list is never deleted' USING ERRCODE = 'restrict_violation';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'proposed' OR NEW.activated_at IS NOT NULL THEN
      RAISE EXCEPTION 'a trait list is registered as proposed' USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.tenant_id, NEW.trait_list_version, NEW.mapping_version, NEW.readability_version, NEW.cap)
     IS DISTINCT FROM (OLD.tenant_id, OLD.trait_list_version, OLD.mapping_version, OLD.readability_version, OLD.cap) THEN
    RAISE EXCEPTION 'trait list % cannot change what it was derived from', OLD.trait_list_version
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status OR NEW.activated_at IS DISTINCT FROM OLD.activated_at THEN
    IF NEW.status = 'withdrawn' THEN
      IF OLD.status <> 'proposed' OR NEW.activated_at IS DISTINCT FROM OLD.activated_at
         OR v_marker <> 'withdraw:' || NEW.tenant_id || ':' || NEW.trait_list_version THEN
        RAISE EXCEPTION 'trait list % is withdrawn only through image_withdraw_category_trait_list',
          OLD.trait_list_version USING ERRCODE = 'restrict_violation';
      END IF;
      RETURN NEW;
    END IF;
    IF v_marker = '' OR split_part(v_marker, ':', 1) <> NEW.tenant_id::text
       OR NOT ((OLD.status = 'active' AND NEW.status = 'retired')
               OR (OLD.status = 'proposed' AND NEW.status = 'active'
                   AND v_marker = NEW.tenant_id || ':' || NEW.trait_list_version)) THEN
      RAISE EXCEPTION 'the status of trait list % changes only through image_activate_category_trait_list',
        OLD.trait_list_version USING ERRCODE = 'restrict_violation';
    END IF;
    -- The guard checks what the function checks: a list becomes the list in use only while the
    -- mapping version it was derived from is the active one.
    IF NEW.status = 'active' AND NOT EXISTS (
         SELECT 1 FROM image_category_mapping_versions v WHERE v.tenant_id = NEW.tenant_id
            AND v.mapping_version = NEW.mapping_version AND v.status = 'active') THEN
      RAISE EXCEPTION 'trait list % was derived from mapping version %, which is not the active one',
        NEW.trait_list_version, NEW.mapping_version USING ERRCODE = 'restrict_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS image_category_trait_lists_guard ON image_category_trait_lists;
CREATE TRIGGER image_category_trait_lists_guard BEFORE INSERT OR UPDATE OR DELETE
  ON image_category_trait_lists FOR EACH ROW EXECUTE FUNCTION image_category_trait_list_guard();

-- A versioned trait row is written only while its list is proposed, only for the list's own mapping version,
-- and only for an attribute the list's readability version classes as visible. Afterwards it never changes.
-- Rows without a trait list version are a tenant's own configuration and are not checked.
CREATE OR REPLACE FUNCTION image_category_attribute_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  v_list image_category_trait_lists;
BEGIN
  IF TG_OP <> 'INSERT' THEN
    IF OLD.trait_list_version <> 'unversioned'
       OR (TG_OP = 'UPDATE' AND NEW.trait_list_version <> 'unversioned') THEN
      RAISE EXCEPTION 'the rows of trait list % are written once; a correction is a new list',
        CASE WHEN OLD.trait_list_version <> 'unversioned' THEN OLD.trait_list_version ELSE NEW.trait_list_version END
        USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  IF NEW.trait_list_version = 'unversioned' THEN
    RETURN NEW;
  END IF;
  SELECT * INTO v_list FROM image_category_trait_lists
   WHERE tenant_id = NEW.tenant_id AND trait_list_version = NEW.trait_list_version;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'trait list % is not registered', NEW.trait_list_version USING ERRCODE = 'restrict_violation';
  END IF;
  IF v_list.status <> 'proposed' OR v_list.mapping_version <> NEW.mapping_version THEN
    RAISE EXCEPTION 'trait list % is % and belongs to mapping version %; rows are added while it is proposed, for that version',
      v_list.trait_list_version, v_list.status, v_list.mapping_version USING ERRCODE = 'restrict_violation';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM image_standard_attribute_readability r
                  WHERE r.list_version = v_list.readability_version AND r.attribute_handle = NEW.attribute_key
                    AND r.class = 'visible') THEN
    RAISE EXCEPTION 'attribute % is not classed visible in readability list %', NEW.attribute_key,
      v_list.readability_version USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS image_category_attributes_guard ON image_category_attributes;
CREATE TRIGGER image_category_attributes_guard BEFORE INSERT OR UPDATE OR DELETE
  ON image_category_attributes FOR EACH ROW EXECUTE FUNCTION image_category_attribute_guard();

-- ── Tenant isolation ──────────────────────────────────────────────────────

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['image_value_list_items', 'image_retailer_terms', 'image_category_attributes',
    'image_identities', 'product_images', 'image_scan_runs', 'image_scan_run_products', 'image_reads',
    'product_image_observations', 'image_product_findings', 'image_category_mapping_versions',
    'image_category_mappings', 'image_category_mapping_checks', 'image_category_trait_lists']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = image_current_tenant()) '
                   'WITH CHECK (tenant_id = image_current_tenant())', t);
  END LOOP;
END $$;

-- ── Link from the fact store ──

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
              WHERE table_name = 'product_value_support' AND column_name = 'image_observation_id')
     AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'product_value_support_image_observation_fk')
  THEN
    ALTER TABLE product_value_support ADD CONSTRAINT product_value_support_image_observation_fk
      FOREIGN KEY (image_observation_id) REFERENCES product_image_observations(id) ON DELETE RESTRICT;
  END IF;
END $$;


CREATE OR REPLACE FUNCTION image_promote(p_tenant int, p_product int, p_processing_version text)
RETURNS TABLE (field_key text, version_id int, observations int)
LANGUAGE plpgsql AS $$
DECLARE
  v_level text;
  v_value text;
  v_confidence double precision;
  v_version int;
  v_count int;
BEGIN
  -- The deepest category level read with a value, then its best-supported value.
  SELECT o.field_key, o.value, max(o.confidence)
    INTO v_level, v_value, v_confidence
    FROM image_observations_current o
   WHERE o.tenant_id = p_tenant AND o.product_id = p_product AND o.processing_version = p_processing_version
     AND o.field_key LIKE 'category_level_%' AND o.answer_kind = 'value'
   GROUP BY o.field_key, o.value
   ORDER BY o.field_key DESC, count(*) DESC, max(o.confidence) DESC NULLS LAST, o.value
   LIMIT 1;
  IF v_value IS NULL THEN
    RETURN;
  END IF;
  v_version := fact_record_derived(
    p_tenant => p_tenant, p_product => p_product, p_field => 'category', p_value => v_value,
    p_kind => 'value', p_state => 'observed', p_processing_version => p_processing_version,
    p_basis_summary => 'photo wave: ' || v_level, p_basis_kind => 'product_image', p_confidence => v_confidence);
  INSERT INTO product_value_support (tenant_id, value_version_id, image_observation_id, role)
  SELECT p_tenant, v_version, o.id, 'visual'
    FROM image_observations_current o
   WHERE o.tenant_id = p_tenant AND o.product_id = p_product AND o.processing_version = p_processing_version
     AND o.field_key = v_level AND o.value = v_value
  ON CONFLICT DO NOTHING;
  GET DIAGNOSTICS v_count = ROW_COUNT;
  RETURN QUERY SELECT 'category'::text, v_version, v_count;
END $$;


CREATE OR REPLACE FUNCTION image_origin_disagreements(p_tenant int, p_processing_version text DEFAULT NULL)
RETURNS TABLE (product_id int, printed_country text, printed_statement text, store_country text,
               store_state text, reviewer_confirmed boolean, processing_version text, image_id bigint)
LANGUAGE plpgsql STABLE AS $$
BEGIN
  RETURN QUERY
  WITH latest AS (
    SELECT DISTINCT ON (f.product_id) f.*
      FROM image_product_findings f
     WHERE f.tenant_id = p_tenant
       AND (p_processing_version IS NULL OR f.processing_version = p_processing_version)
     ORDER BY f.product_id, f.updated_at DESC, f.id DESC)
  SELECT l.product_id, l.printed_country, l.printed_statement, v.value, v.state::text, v.state = 'confirmed',
         l.processing_version::text, l.image_id
    FROM latest l
    JOIN product_active_values a
      ON a.tenant_id = p_tenant AND a.product_id = l.product_id AND a.field_key = 'origin_country'
    JOIN product_value_versions v ON v.id = a.active_version_id
   WHERE l.printed_country IS NOT NULL AND v.value_kind = 'value'
     AND upper(regexp_replace(btrim(v.value), '\s+', ' ', 'g')) <> ALL (
           SELECT upper(regexp_replace(btrim(s.spelling), '\s+', ' ', 'g'))
             FROM unnest(coalesce(l.country_spellings, ARRAY[l.printed_country])) AS s(spelling))
   ORDER BY l.product_id;
END $$;

-- A gap: battery evidence (not power only, not an undetermined marking) where the store shows no battery
-- value on battery or battery_second. A stated "none" is shown as no battery, so it is listed too.
CREATE OR REPLACE FUNCTION image_battery_gaps(p_tenant int, p_processing_version text DEFAULT NULL)
RETURNS TABLE (product_id int, evidence text, second_model text, processing_version text, image_id bigint)
LANGUAGE plpgsql STABLE AS $$
BEGIN
  RETURN QUERY
  WITH latest AS (
    SELECT DISTINCT ON (f.product_id) f.*
      FROM image_product_findings f
     WHERE f.tenant_id = p_tenant
       AND (p_processing_version IS NULL OR f.processing_version = p_processing_version)
     ORDER BY f.product_id, f.updated_at DESC, f.id DESC)
  SELECT l.product_id, l.battery_evidence::text, l.second_model::text, l.processing_version::text, l.image_id
    FROM latest l
   WHERE l.battery_evidence = 'battery'
     AND NOT EXISTS (
       SELECT 1 FROM product_active_values a
         JOIN product_value_versions v ON v.id = a.active_version_id
        WHERE a.tenant_id = p_tenant AND a.product_id = l.product_id
          AND a.field_key IN ('battery', 'battery_second') AND v.value_kind = 'value')
   ORDER BY l.product_id;
END $$;
