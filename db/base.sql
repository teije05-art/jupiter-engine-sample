-- Minimal product tables used by this extract. The application opens one retailer per session.
CREATE TABLE IF NOT EXISTS products (
  id serial PRIMARY KEY, tenant_id integer NOT NULL, sku text NOT NULL, name text NOT NULL,
  UNIQUE (tenant_id, sku)
);
ALTER TABLE products ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON products;
CREATE POLICY tenant_isolation ON products USING (tenant_id = current_setting('jupiter.tenant_id')::int);
CREATE TABLE IF NOT EXISTS product_facts (
  id serial PRIMARY KEY, product_id int NOT NULL UNIQUE REFERENCES products ON DELETE CASCADE,
  material text, manufacturer text, intended_age text, intended_use text, model text,
  power text, origin jsonb, battery jsonb, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS product_assets (
  id serial PRIMARY KEY, product_id int NOT NULL REFERENCES products ON DELETE CASCADE,
  asset_type text NOT NULL, storage_path text NOT NULL
);
CREATE TABLE IF NOT EXISTS product_acts (
  id serial PRIMARY KEY, product_id int NOT NULL REFERENCES products ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ai_decision_acts (id serial PRIMARY KEY);
ALTER TABLE ai_decision_acts ENABLE ROW LEVEL SECURITY;
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['product_facts','product_assets','product_acts'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (product_id IN (SELECT id FROM products))', t);
  END LOOP;
END $$;
