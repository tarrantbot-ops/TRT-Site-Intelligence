-- Applied only to the isolated Site Intelligence PostgreSQL database.
BEGIN;
CREATE TABLE IF NOT EXISTS trt_site_intelligence.si_project_activation (
  project_id TEXT PRIMARY KEY REFERENCES trt_site_intelligence.si_project_bindings(project_id) ON DELETE RESTRICT,
  enabled BOOLEAN NOT NULL,
  changed_by TEXT NOT NULL,
  changed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
COMMIT;
