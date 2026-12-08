BEGIN;
ALTER TABLE products ADD COLUMN IF NOT EXISTS scrape_assessment JSONB NOT NULL DEFAULT '{}'::jsonb;
COMMENT ON COLUMN products.scrape_assessment IS 'Última análise automática: modelo, hash da entrada, evidências e motivos de revisão. Não substitui a aprovação manual.';
COMMIT;
