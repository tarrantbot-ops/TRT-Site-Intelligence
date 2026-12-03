-- Disposable DEV rollback for 007_site_intelligence_postgis.sql.
-- PostGIS is intentionally retained because it may be shared by other schemas.

BEGIN;
DROP SCHEMA IF EXISTS trt_site_intelligence CASCADE;
COMMIT;
