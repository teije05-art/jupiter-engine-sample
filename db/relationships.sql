-- Relationships and legal links. Idempotent:
-- applied by migration RelationshipsSchema on every database, after the fact
-- store, whose tenants, products and fact_current_tenant() it uses.
--
-- Two kinds of record:
--   shared legal records (documents, passage versions, requirement versions)
--   are law, not tenant data: every role reads them, only the owner writes;
--   tenant links (rel_*) carry tenant, the basis that created them, their
--   creator and a validity period. A current link has valid_to IS NULL; a
--   changed link is closed and a new one opened, never updated in place.

-- ── Shared legal records ──────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS legal_documents (
  id serial PRIMARY KEY,
  jurisdiction varchar(80) NOT NULL,
  authority varchar(240) NOT NULL,
  document_type varchar(40) NOT NULL,
  title text NOT NULL,
  official_url varchar(2048),
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT legal_documents_title_check CHECK (btrim(title) <> ''),
  CONSTRAINT legal_documents_uq UNIQUE (jurisdiction, authority, document_type, title)
);

CREATE TABLE IF NOT EXISTS legal_passages (
  id serial PRIMARY KEY,
  document_id int NOT NULL REFERENCES legal_documents(id),
  locator varchar(240) NOT NULL,
  text_original text NOT NULL,
  language varchar(8) NOT NULL,
  official_url varchar(2048),
  version int NOT NULL,
  effective_from date NOT NULL,
  effective_to date,
  replaces_passage_id int REFERENCES legal_passages(id),
  content_hash char(64) NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT legal_passages_text_check CHECK (btrim(text_original) <> ''),
  CONSTRAINT legal_passages_locator_check CHECK (btrim(locator) <> ''),
  CONSTRAINT legal_passages_version_uq UNIQUE (document_id, locator, version)
);

-- One version of a requirement (a test, label, certification or registration
-- duty), keyed by a stable requirement_key. Products link to a version.
CREATE TABLE IF NOT EXISTS legal_requirements (
  id serial PRIMARY KEY,
  requirement_key varchar(220) NOT NULL,
  version int NOT NULL,
  title text NOT NULL,
  kind varchar(40) NOT NULL,
  jurisdiction varchar(80) NOT NULL,
  effective_from date NOT NULL,
  effective_to date,
  replaces_requirement_id int REFERENCES legal_requirements(id),
  recorded_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT legal_requirements_kind_check CHECK (kind IN ('test', 'label', 'certification', 'registration', 'other')),
  CONSTRAINT legal_requirements_version_uq UNIQUE (requirement_key, version)
);

CREATE TABLE IF NOT EXISTS legal_requirement_passages (
  id serial PRIMARY KEY,
  requirement_id int NOT NULL REFERENCES legal_requirements(id) ON DELETE CASCADE,
  passage_id int NOT NULL REFERENCES legal_passages(id),
  role varchar(40) NOT NULL DEFAULT 'basis',
  CONSTRAINT legal_requirement_passages_uq UNIQUE (requirement_id, passage_id)
);
CREATE INDEX IF NOT EXISTS legal_requirement_passages_passage_idx ON legal_requirement_passages (passage_id);

-- Every role reads the law; no policy allows a write, so only the owner (who
-- bypasses row-level security) records it.
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['legal_documents', 'legal_passages', 'legal_requirements', 'legal_requirement_passages']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS legal_read ON %I', t);
    EXECUTE format('CREATE POLICY legal_read ON %I FOR SELECT USING (true)', t);
  END LOOP;
END $$;

-- ── Tenant links ──────────────────────────────────────────────────────────
-- Common columns: tenant_id, product_id (deleting a product removes its links),
-- basis_kind / basis_ref (what created the link; never blank), created_by_kind
-- / created_by, valid_from / valid_to, last_seen_run (a scoped rebuild closes
-- what it did not restate).

CREATE TABLE IF NOT EXISTS rel_market_positions (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  market_code varchar(12) NOT NULL,
  direction varchar(16) NOT NULL,
  basis_kind varchar(40) NOT NULL,
  basis_ref text NOT NULL,
  created_by_kind varchar(16) NOT NULL,
  created_by text NOT NULL,
  valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
  valid_to timestamptz,
  last_seen_run text,
  CONSTRAINT rel_market_positions_direction_check CHECK (direction IN ('export', 'import', 'domestic'))
);
CREATE UNIQUE INDEX IF NOT EXISTS rel_market_positions_current_uq
  ON rel_market_positions (tenant_id, product_id, market_code, direction) WHERE valid_to IS NULL;

CREATE TABLE IF NOT EXISTS rel_assessments (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  position_id int NOT NULL REFERENCES rel_market_positions(id) ON DELETE CASCADE,
  requirement_id int NOT NULL REFERENCES legal_requirements(id),
  outcome varchar(24) NOT NULL,
  basis_kind varchar(40) NOT NULL,
  basis_ref text NOT NULL,
  created_by_kind varchar(16) NOT NULL,
  created_by text NOT NULL,
  valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
  valid_to timestamptz,
  last_seen_run text,
  CONSTRAINT rel_assessments_outcome_check CHECK (outcome IN ('applies', 'does_not_apply', 'undecided'))
);
CREATE UNIQUE INDEX IF NOT EXISTS rel_assessments_current_uq
  ON rel_assessments (tenant_id, position_id, requirement_id) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS rel_assessments_requirement_idx ON rel_assessments (requirement_id) WHERE valid_to IS NULL;

CREATE TABLE IF NOT EXISTS rel_assessment_evidence (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  assessment_id int NOT NULL REFERENCES rel_assessments(id) ON DELETE CASCADE,
  basis_kind varchar(40) NOT NULL,
  basis_ref text NOT NULL,
  created_by_kind varchar(16) NOT NULL,
  created_by text NOT NULL,
  valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
  valid_to timestamptz,
  last_seen_run text,
  CONSTRAINT rel_assessment_evidence_kind_check CHECK (basis_kind IN
    ('fact_version', 'source_statement', 'image_observation', 'certificate', 'document', 'report',
     'laboratory_report'))
);
CREATE UNIQUE INDEX IF NOT EXISTS rel_assessment_evidence_current_uq
  ON rel_assessment_evidence (tenant_id, assessment_id, basis_kind, basis_ref) WHERE valid_to IS NULL;

CREATE TABLE IF NOT EXISTS rel_product_pairs (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  other_product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  meaning varchar(40) NOT NULL,
  reason text NOT NULL,
  score numeric,
  context text,
  status varchar(16) NOT NULL DEFAULT 'shown',
  decided_by int,
  decided_at timestamptz,
  basis_kind varchar(40) NOT NULL,
  basis_ref text NOT NULL,
  created_by_kind varchar(16) NOT NULL,
  created_by text NOT NULL,
  valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
  valid_to timestamptz,
  last_seen_run text,
  CONSTRAINT rel_product_pairs_meaning_check CHECK (meaning IN
    ('classification_comparable', 'visual_comparable', 'regulatory_precedent', 'possible_testing_group',
     'confirmed_testing_group', 'possible_evidence_reuse', 'validated_evidence_coverage')),
  CONSTRAINT rel_product_pairs_status_check CHECK (status IN ('shown', 'selected', 'rejected')),
  CONSTRAINT rel_product_pairs_reason_check CHECK (btrim(reason) <> ''),
  CONSTRAINT rel_product_pairs_self_check CHECK (product_id <> other_product_id),
  CONSTRAINT rel_product_pairs_similarity_check CHECK (
    meaning NOT IN ('possible_testing_group', 'confirmed_testing_group', 'possible_evidence_reuse',
                    'validated_evidence_coverage')
    OR basis_kind NOT IN ('similarity', 'visual', 'category')),
  CONSTRAINT rel_product_pairs_coverage_check CHECK (
    meaning <> 'validated_evidence_coverage'
    OR basis_kind IN ('certificate', 'report', 'laboratory_report', 'document'))
);
DROP INDEX IF EXISTS rel_product_pairs_current_uq;
CREATE UNIQUE INDEX IF NOT EXISTS rel_product_pairs_case_current_uq
  ON rel_product_pairs (tenant_id, product_id, other_product_id, meaning, coalesce(context, '')) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS rel_product_pairs_other_idx ON rel_product_pairs (other_product_id);

CREATE TABLE IF NOT EXISTS rel_product_decisions (
  id serial PRIMARY KEY,
  tenant_id int NOT NULL REFERENCES tenants(id),
  product_id int NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  decision_kind varchar(24) NOT NULL,
  decision_ref text NOT NULL,
  basis_kind varchar(40) NOT NULL,
  basis_ref text NOT NULL,
  created_by_kind varchar(16) NOT NULL,
  created_by text NOT NULL,
  valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
  valid_to timestamptz,
  last_seen_run text,
  CONSTRAINT rel_product_decisions_kind_check CHECK (decision_kind IN ('act', 'certificate', 'case', 'requirement'))
);
CREATE UNIQUE INDEX IF NOT EXISTS rel_product_decisions_current_uq
  ON rel_product_decisions (tenant_id, product_id, decision_kind, decision_ref) WHERE valid_to IS NULL;
-- Whether the decided Act applies (step 3c): product_acts.is_primary on publish,
-- the reviewer's keep or reject on the Act confirm. Null for kinds without one.
ALTER TABLE rel_product_decisions ADD COLUMN IF NOT EXISTS outcome varchar(24);
ALTER TABLE rel_product_decisions DROP CONSTRAINT IF EXISTS rel_product_decisions_outcome_check;
ALTER TABLE rel_product_decisions ADD CONSTRAINT rel_product_decisions_outcome_check
  CHECK (outcome IS NULL OR outcome IN ('applies', 'does_not_apply'));

-- Rules every tenant link shares, declared once per table.
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['rel_market_positions', 'rel_assessments', 'rel_assessment_evidence',
                           'rel_product_pairs', 'rel_product_decisions']
  LOOP
    EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I', t, t || '_basis_check');
    EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (btrim(basis_kind) <> '''' AND btrim(basis_ref) <> '''')',
                   t, t || '_basis_check');
    EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I', t, t || '_creator_check');
    EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (created_by_kind IN '
                   '(''reviewer'', ''pipeline'', ''ai'', ''migration'') AND btrim(created_by) <> '''' '
                   'AND (basis_kind <> ''reviewer'' OR created_by_kind = ''reviewer''))', t, t || '_creator_check');
    EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I', t, t || '_period_check');
    EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (valid_to IS NULL OR valid_to >= valid_from)',
                   t, t || '_period_check');
    EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON %I (tenant_id, product_id)', t || '_product_idx', t);
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = fact_current_tenant()) '
                   'WITH CHECK (tenant_id = fact_current_tenant())', t);
  END LOOP;
END $$;

-- ── Writing legal records (owner only) ────────────────────────────────────

CREATE OR REPLACE FUNCTION legal_record_passage(
  p_jurisdiction text, p_authority text, p_document_type text, p_document_title text, p_locator text,
  p_text text, p_language text, p_official_url text, p_effective_from date, p_replaces int DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_document int;
  v_hash text := encode(sha256(convert_to(btrim(p_text), 'UTF8')), 'hex');
  v_existing legal_passages;
  v_version int := 1;
  v_id int;
BEGIN
  INSERT INTO legal_documents (jurisdiction, authority, document_type, title, official_url)
  VALUES (p_jurisdiction, p_authority, p_document_type, p_document_title, p_official_url)
  ON CONFLICT (jurisdiction, authority, document_type, title) DO NOTHING;
  SELECT id INTO v_document FROM legal_documents
   WHERE jurisdiction = p_jurisdiction AND authority = p_authority AND document_type = p_document_type
     AND title = p_document_title;

  -- Restating the text of a known version returns that version and records nothing.
  SELECT * INTO v_existing FROM legal_passages
   WHERE document_id = v_document AND locator = p_locator AND content_hash = v_hash ORDER BY version LIMIT 1;
  IF FOUND THEN
    RETURN v_existing.id;
  END IF;
  IF p_replaces IS NULL THEN
    IF EXISTS (SELECT 1 FROM legal_passages WHERE document_id = v_document AND locator = p_locator) THEN
      RAISE EXCEPTION 'passage % already has a version; a changed text names the version it replaces', p_locator;
    END IF;
  ELSE
    SELECT * INTO v_existing FROM legal_passages WHERE id = p_replaces;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'passage % to replace does not exist', p_replaces;
    END IF;
    IF EXISTS (SELECT 1 FROM legal_passages WHERE replaces_passage_id = p_replaces) THEN
      RAISE EXCEPTION 'passage % is already replaced; replace its latest version', p_replaces;
    END IF;
    v_version := v_existing.version + 1;
    UPDATE legal_passages SET effective_to = p_effective_from WHERE id = p_replaces;
  END IF;

  INSERT INTO legal_passages (document_id, locator, text_original, language, official_url, version, effective_from,
                              replaces_passage_id, content_hash)
  VALUES (v_document, p_locator, p_text, p_language, p_official_url, v_version, p_effective_from, p_replaces, v_hash)
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;

CREATE OR REPLACE FUNCTION legal_record_requirement(
  p_key text, p_title text, p_kind text, p_jurisdiction text, p_passages int[], p_effective_from date,
  p_replaces int DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_version int := 1;
  v_id int;
BEGIN
  -- Restating a known version (same title, kind and passages) returns it.
  SELECT r.id INTO v_id FROM legal_requirements r
   WHERE r.requirement_key = p_key AND r.title = p_title AND r.kind = p_kind
     AND (SELECT coalesce(array_agg(passage_id ORDER BY passage_id), '{}') FROM legal_requirement_passages
           WHERE requirement_id = r.id)
         = (SELECT coalesce(array_agg(x ORDER BY x), '{}') FROM unnest(coalesce(p_passages, '{}')) x)
     AND (p_replaces IS NULL OR r.replaces_requirement_id = p_replaces)
   ORDER BY r.version LIMIT 1;
  IF FOUND THEN
    RETURN v_id;
  END IF;
  IF p_replaces IS NOT NULL THEN
    IF EXISTS (SELECT 1 FROM legal_requirements WHERE replaces_requirement_id = p_replaces) THEN
      RAISE EXCEPTION 'requirement % is already replaced; replace its latest version', p_replaces;
    END IF;
    SELECT version + 1 INTO v_version FROM legal_requirements WHERE id = p_replaces AND requirement_key = p_key;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'requirement % to replace is not a version of %', p_replaces, p_key;
    END IF;
    UPDATE legal_requirements SET effective_to = p_effective_from WHERE id = p_replaces;
  ELSIF EXISTS (SELECT 1 FROM legal_requirements WHERE requirement_key = p_key) THEN
    RAISE EXCEPTION 'requirement % already has a version; a new one names the version it replaces', p_key;
  END IF;
  INSERT INTO legal_requirements (requirement_key, version, title, kind, jurisdiction, effective_from,
                                  replaces_requirement_id)
  VALUES (p_key, v_version, p_title, p_kind, p_jurisdiction, p_effective_from, p_replaces)
  RETURNING id INTO v_id;
  INSERT INTO legal_requirement_passages (requirement_id, passage_id)
  SELECT v_id, unnest(coalesce(p_passages, '{}'));
  RETURN v_id;
END $$;

-- ── Writing tenant links ──────────────────────────────────────────────────

CREATE OR REPLACE FUNCTION rel_check_basis(p_basis_kind text, p_basis_ref text) RETURNS void
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
  IF fact_is_blank(p_basis_kind) OR fact_is_blank(p_basis_ref) THEN
    RAISE EXCEPTION 'a link records the evidence or decision that created it (basis kind and reference)';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION rel_reviewer_row_protected(p_current_kind text, p_stated_kind text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT p_current_kind = 'reviewer' AND p_stated_kind <> 'reviewer'
$$;

CREATE OR REPLACE FUNCTION rel_reviewer_takes_over(p_current_kind text, p_stated_kind text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT p_stated_kind = 'reviewer' AND p_current_kind <> 'reviewer'
$$;

-- A taken-over assessment's current evidence moves to the new assessment: each
-- row is closed and reopened on it at the same instant, keeping its creator.
CREATE OR REPLACE FUNCTION rel_carry_evidence(p_tenant bigint, p_from bigint, p_to bigint, p_at timestamptz)
RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  e rel_assessment_evidence;
BEGIN
  FOR e IN SELECT * FROM rel_assessment_evidence
            WHERE tenant_id = p_tenant AND assessment_id = p_from AND valid_to IS NULL ORDER BY id LOOP
    UPDATE rel_assessment_evidence SET valid_to = p_at WHERE id = e.id;
    INSERT INTO rel_assessment_evidence (tenant_id, product_id, assessment_id, basis_kind, basis_ref, created_by_kind,
                                         created_by, valid_from, last_seen_run)
    VALUES (e.tenant_id, e.product_id, p_to, e.basis_kind, e.basis_ref, e.created_by_kind, e.created_by, p_at,
            e.last_seen_run);
  END LOOP;
END $$;

-- A taken-over position's current assessments (and their evidence) move to the
-- new position the same way.
CREATE OR REPLACE FUNCTION rel_carry_assessments(p_tenant bigint, p_from bigint, p_to bigint, p_at timestamptz)
RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  a rel_assessments;
  v_new int;
BEGIN
  FOR a IN SELECT * FROM rel_assessments
            WHERE tenant_id = p_tenant AND position_id = p_from AND valid_to IS NULL ORDER BY requirement_id LOOP
    PERFORM pg_advisory_xact_lock(hashtext('rel:assessment:' || p_tenant || ':' || p_from || ':' || a.requirement_id));
    UPDATE rel_assessments SET valid_to = p_at WHERE id = a.id;
    INSERT INTO rel_assessments (tenant_id, product_id, position_id, requirement_id, outcome, basis_kind, basis_ref,
                                 created_by_kind, created_by, valid_from, last_seen_run)
    VALUES (a.tenant_id, a.product_id, p_to, a.requirement_id, a.outcome, a.basis_kind, a.basis_ref,
            a.created_by_kind, a.created_by, p_at, a.last_seen_run)
    RETURNING id INTO v_new;
    PERFORM rel_carry_evidence(p_tenant, a.id, v_new, p_at);
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION rel_link_position(
  p_tenant bigint, p_product bigint, p_market text, p_direction text, p_basis_kind text, p_basis_ref text,
  p_created_by_kind text, p_created_by text, p_run text DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_current rel_market_positions;
  v_now timestamptz := clock_timestamp();
  v_id int;
BEGIN
  PERFORM rel_check_basis(p_basis_kind, p_basis_ref);
  PERFORM pg_advisory_xact_lock(hashtext('rel:position:' || p_tenant || ':' || p_product || ':' || p_market));
  SELECT * INTO v_current FROM rel_market_positions
   WHERE tenant_id = p_tenant AND product_id = p_product AND market_code = p_market AND direction = p_direction
     AND valid_to IS NULL;
  IF FOUND THEN
    IF NOT rel_reviewer_takes_over(v_current.created_by_kind, p_created_by_kind) THEN
      UPDATE rel_market_positions SET last_seen_run = coalesce(p_run, last_seen_run)
       WHERE id = v_current.id AND created_by_kind = p_created_by_kind;
      RETURN v_current.id;
    END IF;
    UPDATE rel_market_positions SET valid_to = v_now WHERE id = v_current.id;
  END IF;
  INSERT INTO rel_market_positions (tenant_id, product_id, market_code, direction, basis_kind, basis_ref,
                                    created_by_kind, created_by, valid_from, last_seen_run)
  VALUES (p_tenant, p_product, p_market, p_direction, p_basis_kind, p_basis_ref, p_created_by_kind, p_created_by,
          v_now, p_run)
  RETURNING id INTO v_id;
  IF v_current.id IS NOT NULL THEN
    PERFORM rel_carry_assessments(p_tenant, v_current.id, v_id, v_now);
  END IF;
  RETURN v_id;
END $$;

-- An assessment is current per (position, requirement version). The same
-- outcome restated adds nothing; a different outcome closes the current row
-- and opens a new one at the same instant.
CREATE OR REPLACE FUNCTION rel_link_assessment(
  p_tenant bigint, p_position bigint, p_requirement bigint, p_outcome text, p_basis_kind text, p_basis_ref text,
  p_created_by_kind text, p_created_by text, p_run text DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_product int;
  v_current rel_assessments;
  v_now timestamptz := clock_timestamp();
  v_id int;
BEGIN
  PERFORM rel_check_basis(p_basis_kind, p_basis_ref);
  SELECT product_id INTO v_product FROM rel_market_positions WHERE id = p_position AND tenant_id = p_tenant;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'market position % does not exist for this tenant', p_position;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('rel:assessment:' || p_tenant || ':' || p_position || ':' || p_requirement));
  SELECT * INTO v_current FROM rel_assessments
   WHERE tenant_id = p_tenant AND position_id = p_position AND requirement_id = p_requirement AND valid_to IS NULL;
  IF FOUND THEN
    IF rel_reviewer_row_protected(v_current.created_by_kind, p_created_by_kind) THEN
      RETURN v_current.id;
    END IF;
    IF v_current.outcome = p_outcome AND NOT rel_reviewer_takes_over(v_current.created_by_kind, p_created_by_kind) THEN
      UPDATE rel_assessments SET last_seen_run = coalesce(p_run, last_seen_run)
       WHERE id = v_current.id AND created_by_kind = p_created_by_kind;
      RETURN v_current.id;
    END IF;
    UPDATE rel_assessments SET valid_to = v_now WHERE id = v_current.id;
  END IF;
  INSERT INTO rel_assessments (tenant_id, product_id, position_id, requirement_id, outcome, basis_kind, basis_ref,
                               created_by_kind, created_by, valid_from, last_seen_run)
  VALUES (p_tenant, v_product, p_position, p_requirement, p_outcome, p_basis_kind, p_basis_ref, p_created_by_kind,
          p_created_by, v_now, p_run)
  RETURNING id INTO v_id;
  -- The same outcome taken over by a reviewer keeps its evidence; a changed
  -- outcome starts without it, as before.
  IF v_current.id IS NOT NULL AND v_current.outcome = p_outcome THEN
    PERFORM rel_carry_evidence(p_tenant, v_current.id, v_id, v_now);
  END IF;
  RETURN v_id;
END $$;

CREATE OR REPLACE FUNCTION rel_link_evidence(
  p_tenant bigint, p_assessment bigint, p_evidence_kind text, p_evidence_ref text, p_created_by_kind text,
  p_created_by text, p_run text DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_product int;
  v_current rel_assessment_evidence;
  v_now timestamptz := clock_timestamp();
  v_id int;
BEGIN
  PERFORM rel_check_basis(p_evidence_kind, p_evidence_ref);
  SELECT product_id INTO v_product FROM rel_assessments WHERE id = p_assessment AND tenant_id = p_tenant;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'assessment % does not exist for this tenant', p_assessment;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('rel:evidence:' || p_tenant || ':' || p_assessment));
  SELECT * INTO v_current FROM rel_assessment_evidence
   WHERE tenant_id = p_tenant AND assessment_id = p_assessment AND basis_kind = p_evidence_kind
     AND basis_ref = p_evidence_ref AND valid_to IS NULL;
  IF FOUND THEN
    IF NOT rel_reviewer_takes_over(v_current.created_by_kind, p_created_by_kind) THEN
      UPDATE rel_assessment_evidence SET last_seen_run = coalesce(p_run, last_seen_run)
       WHERE id = v_current.id AND created_by_kind = p_created_by_kind;
      RETURN v_current.id;
    END IF;
    UPDATE rel_assessment_evidence SET valid_to = v_now WHERE id = v_current.id;
  END IF;
  INSERT INTO rel_assessment_evidence (tenant_id, product_id, assessment_id, basis_kind, basis_ref, created_by_kind,
                                       created_by, valid_from, last_seen_run)
  VALUES (p_tenant, v_product, p_assessment, p_evidence_kind, p_evidence_ref, p_created_by_kind, p_created_by, v_now,
          p_run)
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;

CREATE OR REPLACE FUNCTION rel_link_pair(
  p_tenant bigint, p_product bigint, p_other bigint, p_meaning text, p_reason text, p_score double precision,
  p_basis_kind text, p_basis_ref text, p_context text, p_created_by_kind text, p_created_by text,
  p_run text DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_id int;
BEGIN
  PERFORM rel_check_basis(p_basis_kind, p_basis_ref);
  IF p_meaning IN ('possible_testing_group', 'confirmed_testing_group', 'possible_evidence_reuse',
                   'validated_evidence_coverage') AND p_basis_kind IN ('similarity', 'visual', 'category') THEN
    RAISE EXCEPTION 'similarity alone never makes a % link', p_meaning;
  END IF;
  -- One lock per product, not per pair: a confirm writes several
  -- comparables of one product in the client's order, and two confirms holding
  -- one pair lock each would wait for each other's.
  PERFORM pg_advisory_xact_lock(hashtext('rel:pair:' || p_tenant || ':' || p_product));
  SELECT id INTO v_id FROM rel_product_pairs
   WHERE tenant_id = p_tenant AND product_id = p_product AND other_product_id = p_other AND meaning = p_meaning
     AND context IS NOT DISTINCT FROM p_context AND valid_to IS NULL;
  IF FOUND THEN
    UPDATE rel_product_pairs SET last_seen_run = coalesce(p_run, last_seen_run) WHERE id = v_id;
    RETURN v_id;
  END IF;
  INSERT INTO rel_product_pairs (tenant_id, product_id, other_product_id, meaning, reason, score, context,
                                 basis_kind, basis_ref, created_by_kind, created_by, last_seen_run)
  VALUES (p_tenant, p_product, p_other, p_meaning, p_reason, p_score, p_context, p_basis_kind, p_basis_ref,
          p_created_by_kind, p_created_by, p_run)
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;

DROP FUNCTION IF EXISTS rel_decide_pair(bigint, bigint, text, int);
CREATE OR REPLACE FUNCTION rel_decide_pair(p_tenant bigint, p_link bigint, p_status text, p_user int,
                                           p_decided_at timestamptz DEFAULT NULL) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_current rel_product_pairs;
  v_now timestamptz := clock_timestamp();
  v_decided_at timestamptz := coalesce(p_decided_at, clock_timestamp());
  v_id int;
BEGIN
  SELECT * INTO v_current FROM rel_product_pairs WHERE id = p_link AND tenant_id = p_tenant;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'pair % does not exist for this tenant', p_link;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('rel:pair:' || p_tenant || ':' || v_current.product_id));
  SELECT * INTO v_current FROM rel_product_pairs
   WHERE tenant_id = p_tenant AND product_id = v_current.product_id AND other_product_id = v_current.other_product_id
     AND meaning = v_current.meaning AND context IS NOT DISTINCT FROM v_current.context AND valid_to IS NULL;
  IF v_current.status = p_status AND v_current.decided_by IS NOT DISTINCT FROM p_user THEN
    RETURN v_current.id;
  END IF;
  UPDATE rel_product_pairs SET valid_to = v_now WHERE id = v_current.id;
  INSERT INTO rel_product_pairs (tenant_id, product_id, other_product_id, meaning, reason, score, context, status,
                                 decided_by, decided_at, basis_kind, basis_ref, created_by_kind, created_by,
                                 valid_from, last_seen_run)
  VALUES (p_tenant, v_current.product_id, v_current.other_product_id, v_current.meaning, v_current.reason,
          v_current.score, v_current.context, p_status, p_user, v_decided_at, v_current.basis_kind, v_current.basis_ref,
          v_current.created_by_kind, v_current.created_by, v_now, v_current.last_seen_run)
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;

-- A decision is current per (product, kind, reference). The same outcome restated
-- adds nothing, unless a reviewer takes over a machine's row; a different
-- outcome closes the current link and opens a new one.
DROP FUNCTION IF EXISTS rel_link_decision(bigint, bigint, text, text, text, text, text, text, text);
CREATE OR REPLACE FUNCTION rel_link_decision(
  p_tenant bigint, p_product bigint, p_decision_kind text, p_decision_ref text, p_basis_kind text, p_basis_ref text,
  p_created_by_kind text, p_created_by text, p_run text DEFAULT NULL, p_outcome text DEFAULT NULL
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  v_current rel_product_decisions;
  v_now timestamptz := clock_timestamp();
  v_id int;
BEGIN
  PERFORM rel_check_basis(p_basis_kind, p_basis_ref);
  PERFORM pg_advisory_xact_lock(hashtext('rel:decision:' || p_tenant || ':' || p_product));
  SELECT * INTO v_current FROM rel_product_decisions
   WHERE tenant_id = p_tenant AND product_id = p_product AND decision_kind = p_decision_kind
     AND decision_ref = p_decision_ref AND valid_to IS NULL;
  IF FOUND THEN
    IF rel_reviewer_row_protected(v_current.created_by_kind, p_created_by_kind) THEN
      RETURN v_current.id;
    END IF;
    IF v_current.outcome IS NOT DISTINCT FROM p_outcome
       AND NOT rel_reviewer_takes_over(v_current.created_by_kind, p_created_by_kind) THEN
      UPDATE rel_product_decisions SET last_seen_run = coalesce(p_run, last_seen_run)
       WHERE id = v_current.id AND created_by_kind = p_created_by_kind;
      RETURN v_current.id;
    END IF;
    UPDATE rel_product_decisions SET valid_to = v_now WHERE id = v_current.id;
  END IF;
  INSERT INTO rel_product_decisions (tenant_id, product_id, decision_kind, decision_ref, outcome, basis_kind, basis_ref,
                                     created_by_kind, created_by, valid_from, last_seen_run)
  VALUES (p_tenant, p_product, p_decision_kind, p_decision_ref, p_outcome, p_basis_kind, p_basis_ref,
          p_created_by_kind, p_created_by, v_now, p_run)
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;

-- A scoped rebuild: close the product's current links of one creator kind that
-- run p_run did not restate. Nothing outside the product or the creator kind is
-- touched, and nothing is deleted.
CREATE OR REPLACE FUNCTION rel_retire_unseen(
  p_tenant bigint, p_product bigint, p_run text, p_created_by_kind text
) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
  t text;
  v_now timestamptz := clock_timestamp();
  v_count int;
  v_total int := 0;
BEGIN
  FOREACH t IN ARRAY ARRAY['rel_market_positions', 'rel_assessments', 'rel_assessment_evidence',
                           'rel_product_pairs', 'rel_product_decisions']
  LOOP
    EXECUTE format('UPDATE %I SET valid_to = $1 WHERE tenant_id = $2 AND product_id = $3 AND valid_to IS NULL '
                   'AND created_by_kind = $4 AND last_seen_run IS DISTINCT FROM $5', t)
                   || CASE WHEN t = 'rel_product_pairs' THEN ' AND decided_by IS NULL' ELSE '' END
      USING v_now, p_tenant, p_product, p_created_by_kind, p_run;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    v_total := v_total + v_count;
  END LOOP;
  RETURN v_total;
END $$;

-- ── Named queries ───────────────

-- The typed path: position → assessment → requirement version → passage
-- version → evidence, for one product's current links, in order.
CREATE OR REPLACE FUNCTION rel_product_path(p_product bigint)
RETURNS TABLE (step bigint, hop text, ref text, detail text)
LANGUAGE sql STABLE AS $$
  WITH hops AS (
    SELECT p.id AS pos, 0 AS a_id, 1 AS rank, 0 AS sub, 'market_position'::text AS hop, p.id::text AS ref,
           p.market_code || ' ' || p.direction AS detail
      FROM rel_market_positions p WHERE p.product_id = p_product AND p.valid_to IS NULL
    UNION ALL
    SELECT a.position_id, a.id, 2, 0, 'assessment', a.id::text, a.outcome
      FROM rel_assessments a WHERE a.product_id = p_product AND a.valid_to IS NULL
    UNION ALL
    SELECT a.position_id, a.id, 3, 0, 'requirement', r.id::text, r.requirement_key || ' v' || r.version
      FROM rel_assessments a JOIN legal_requirements r ON r.id = a.requirement_id
     WHERE a.product_id = p_product AND a.valid_to IS NULL
    UNION ALL
    SELECT a.position_id, a.id, 4, x.id, 'passage', x.id::text, x.locator || ' v' || x.version
      FROM rel_assessments a
      JOIN legal_requirement_passages rp ON rp.requirement_id = a.requirement_id
      JOIN legal_passages x ON x.id = rp.passage_id
     WHERE a.product_id = p_product AND a.valid_to IS NULL
    UNION ALL
    SELECT a.position_id, a.id, 5, e.id, 'evidence', e.basis_kind || ':' || e.basis_ref, e.basis_kind
      FROM rel_assessment_evidence e JOIN rel_assessments a ON a.id = e.assessment_id
     WHERE e.product_id = p_product AND e.valid_to IS NULL AND a.valid_to IS NULL
  )
  SELECT row_number() OVER (ORDER BY pos, a_id, rank, sub), hop, ref, detail FROM hops
$$;

CREATE OR REPLACE FUNCTION rel_products_for_requirement(p_requirement bigint)
RETURNS TABLE (product_id int)
LANGUAGE sql STABLE AS $$
  SELECT DISTINCT a.product_id FROM rel_assessments a WHERE a.requirement_id = p_requirement AND a.valid_to IS NULL
$$;

-- Every product linked to a passage version, whatever its market.
CREATE OR REPLACE FUNCTION rel_products_for_passage(p_passage bigint)
RETURNS TABLE (product_id int)
LANGUAGE sql STABLE AS $$
  SELECT DISTINCT a.product_id
    FROM legal_requirement_passages rp
    JOIN rel_assessments a ON a.requirement_id = rp.requirement_id AND a.valid_to IS NULL
   WHERE rp.passage_id = p_passage
$$;

-- A product's current pairs, with the facts both hold confirmed and equal, and
-- the fields whose shown values differ, read from the fact store (never copied).
CREATE OR REPLACE FUNCTION rel_pairs(p_product bigint)
RETURNS TABLE (link_id int, other_product_id int, meaning text, reason text, score numeric, context text, status text,
               decided_by int, decided_at timestamptz, shared_confirmed text[], differences jsonb)
LANGUAGE sql STABLE AS $$
  SELECT p.id, p.other_product_id, p.meaning, p.reason, p.score, p.context, p.status, p.decided_by, p.decided_at,
         coalesce((SELECT array_agg(mine.field_key ORDER BY mine.field_key)
                     FROM product_active_values mine
                     JOIN product_value_versions mv ON mv.id = mine.active_version_id
                     JOIN product_active_values theirs
                       ON theirs.product_id = p.other_product_id AND theirs.field_key = mine.field_key
                      AND theirs.tenant_id = mine.tenant_id
                     JOIN product_value_versions tv ON tv.id = theirs.active_version_id
                    WHERE mine.product_id = p.product_id AND mine.tenant_id = p.tenant_id
                      AND mv.state = 'confirmed' AND tv.state = 'confirmed'
                      AND mv.normalized_value = tv.normalized_value AND mv.value_kind = tv.value_kind), '{}'),
         coalesce((SELECT jsonb_agg(jsonb_build_object('field', mine.field_key, 'product', mine.value,
                                                       'other', theirs.value) ORDER BY mine.field_key)
                     FROM fact_display mine
                     JOIN fact_display theirs ON theirs.product_id = p.other_product_id
                      AND theirs.field_key = mine.field_key
                    WHERE mine.product_id = p.product_id
                      AND fact_normalize(mine.value) IS DISTINCT FROM fact_normalize(theirs.value)), '[]'::jsonb)
    FROM rel_product_pairs p
   WHERE p.product_id = p_product AND p.valid_to IS NULL
$$;

-- Per pair and meaning, across the cases it was shown in: how many cases
-- selected it, rejected it or only showed it, and whether reviewers disagree.
-- Derived from the current per-case rows; nothing is stored.
CREATE OR REPLACE FUNCTION rel_pair_summary(p_product bigint)
RETURNS TABLE (other_product_id int, meaning text, cases bigint, selected bigint, rejected bigint, shown_only bigint,
               reviewers_disagree boolean)
LANGUAGE sql STABLE AS $$
  SELECT p.other_product_id, p.meaning, count(*),
         count(*) FILTER (WHERE p.status = 'selected'), count(*) FILTER (WHERE p.status = 'rejected'),
         count(*) FILTER (WHERE p.status = 'shown'),
         count(*) FILTER (WHERE p.status = 'selected') > 0 AND count(*) FILTER (WHERE p.status = 'rejected') > 0
    FROM rel_product_pairs p
   WHERE p.product_id = p_product AND p.valid_to IS NULL
   GROUP BY p.other_product_id, p.meaning
$$;

-- Every link row of one product, current and closed, with its period.
CREATE OR REPLACE FUNCTION rel_history(p_product bigint)
RETURNS TABLE (link_table text, link_id int, detail text, basis_kind text, basis_ref text, created_by_kind text,
               created_by text, valid_from timestamptz, valid_to timestamptz)
LANGUAGE sql STABLE AS $$
  SELECT 'rel_market_positions', id, market_code || ' ' || direction, basis_kind, basis_ref, created_by_kind,
         created_by, valid_from, valid_to FROM rel_market_positions WHERE product_id = p_product
  UNION ALL
  SELECT 'rel_assessments', id, outcome, basis_kind, basis_ref, created_by_kind, created_by, valid_from, valid_to
    FROM rel_assessments WHERE product_id = p_product
  UNION ALL
  SELECT 'rel_assessment_evidence', id, basis_kind || ':' || basis_ref, basis_kind, basis_ref, created_by_kind,
         created_by, valid_from, valid_to FROM rel_assessment_evidence WHERE product_id = p_product
  UNION ALL
  SELECT 'rel_product_pairs', id, meaning || ' ' || status, basis_kind, basis_ref, created_by_kind, created_by,
         valid_from, valid_to FROM rel_product_pairs WHERE product_id = p_product
  UNION ALL
  SELECT 'rel_product_decisions', id, decision_kind || ':' || decision_ref || coalesce(' ' || outcome, ''), basis_kind,
         basis_ref, created_by_kind,
         created_by, valid_from, valid_to FROM rel_product_decisions WHERE product_id = p_product
$$;
