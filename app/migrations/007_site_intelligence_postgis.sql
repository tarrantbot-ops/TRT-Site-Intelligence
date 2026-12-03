-- TRT Site Intelligence spatial/lifecycle store (PostgreSQL 16 + PostGIS 3).
--
-- UNAPPLIED BY DEFAULT.  This migration belongs to the separately configured
-- TRT_SITE_INTELLIGENCE_DATABASE_URL database; it is not compatible with the
-- existing DOT SQLite migrations.  Provisioning, credentials, backups, object
-- storage, retention, and pilot approval remain explicit deployment gates.

BEGIN;

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE SCHEMA IF NOT EXISTS trt_site_intelligence;
SET search_path = trt_site_intelligence, public;

CREATE OR REPLACE FUNCTION reject_append_only_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
        USING ERRCODE = '55000';
END;
$$;

CREATE OR REPLACE FUNCTION touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at = clock_timestamp();
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION protect_observation_evidence()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF ROW(
        OLD.project_id, OLD.walk_id, OLD.display_number, OLD.captured_at,
        OLD.inspector, OLD.raw_world_point, OLD.raw_altitude_meters,
        OLD.raw_gps_accuracy_meters, OLD.raw_heading_degrees,
        OLD.raw_orientation, OLD.initial_map_layer_id,
        OLD.initial_roof_section_id, OLD.initial_normalized_x,
        OLD.initial_normalized_y, OLD.created_at
    ) IS DISTINCT FROM ROW(
        NEW.project_id, NEW.walk_id, NEW.display_number, NEW.captured_at,
        NEW.inspector, NEW.raw_world_point, NEW.raw_altitude_meters,
        NEW.raw_gps_accuracy_meters, NEW.raw_heading_degrees,
        NEW.raw_orientation, NEW.initial_map_layer_id,
        NEW.initial_roof_section_id, NEW.initial_normalized_x,
        NEW.initial_normalized_y, NEW.created_at
    ) THEN
        RAISE EXCEPTION 'observation raw evidence and initial placement are immutable'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION protect_report_snapshot()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF ROW(OLD.project_id, OLD.report_type, OLD.version, OLD.snapshot,
           OLD.snapshot_sha256, OLD.template_version, OLD.created_by, OLD.created_at)
       IS DISTINCT FROM
       ROW(NEW.project_id, NEW.report_type, NEW.version, NEW.snapshot,
           NEW.snapshot_sha256, NEW.template_version, NEW.created_by, NEW.created_at) THEN
        RAISE EXCEPTION 'report frozen snapshot is immutable'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TABLE si_project_bindings (
    project_id TEXT PRIMARY KEY,
    project_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (length(project_id) BETWEEN 1 AND 240)
);

CREATE TABLE si_sites (
    site_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    boundary_world geometry(Polygon, 4326),
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, site_id),
    CHECK (length(name) BETWEEN 1 AND 240)
);

CREATE TABLE si_map_layers (
    map_layer_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    site_id UUID,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    state TEXT NOT NULL CHECK (state IN ('queued', 'processing', 'preview', 'approved', 'changed', 'rejected')),
    source_relative_path TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_sha256 CHAR(64) NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    source_page INTEGER NOT NULL DEFAULT 1 CHECK (source_page > 0),
    source_bytes BIGINT NOT NULL CHECK (source_bytes >= 0),
    provider TEXT,
    provider_layer_id TEXT,
    attribution TEXT,
    raster_object_key TEXT,
    raster_sha256 CHAR(64) CHECK (raster_sha256 IS NULL OR raster_sha256 ~ '^[0-9a-f]{64}$'),
    pixel_width INTEGER CHECK (pixel_width IS NULL OR pixel_width > 0),
    pixel_height INTEGER CHECK (pixel_height IS NULL OR pixel_height > 0),
    approved_by TEXT,
    approved_at TIMESTAMPTZ,
    approval_operation_id UUID,
    approval_request_sha256 CHAR(64) CHECK (approval_request_sha256 IS NULL OR approval_request_sha256 ~ '^[0-9a-f]{64}$'),
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, map_layer_id),
    UNIQUE (project_id, source_sha256, source_page, version),
    UNIQUE (project_id, approval_operation_id),
    FOREIGN KEY (project_id, site_id) REFERENCES si_sites(project_id, site_id) ON DELETE RESTRICT,
    CHECK (source_relative_path !~ '(^|/)\.\.(/|$)'),
    CHECK (state <> 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)),
    CHECK ((approval_operation_id IS NULL) = (approval_request_sha256 IS NULL))
);

CREATE TABLE si_roof_sections (
    roof_section_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    map_layer_id UUID NOT NULL,
    client_operation_id UUID NOT NULL,
    request_sha256 CHAR(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    name TEXT NOT NULL,
    normalized_boundary geometry(Polygon, 0) NOT NULL,
    world_boundary geometry(Polygon, 4326),
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, roof_section_id),
    UNIQUE (project_id, client_operation_id),
    FOREIGN KEY (project_id, map_layer_id) REFERENCES si_map_layers(project_id, map_layer_id) ON DELETE RESTRICT,
    CHECK (ST_IsValid(normalized_boundary)),
    CHECK (ST_XMin(Box2D(normalized_boundary)) >= 0 AND ST_YMin(Box2D(normalized_boundary)) >= 0),
    CHECK (ST_XMax(Box2D(normalized_boundary)) <= 1 AND ST_YMax(Box2D(normalized_boundary)) <= 1),
    CHECK (world_boundary IS NULL OR ST_IsValid(world_boundary))
);

CREATE TABLE si_layer_registrations (
    registration_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    map_layer_id UUID NOT NULL,
    client_operation_id UUID NOT NULL,
    request_sha256 CHAR(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    version INTEGER NOT NULL CHECK (version > 0),
    method TEXT NOT NULL CHECK (method IN ('georeferenced', 'control_points', 'normalized_only')),
    control_points JSONB NOT NULL DEFAULT '[]'::jsonb,
    transform JSONB,
    residual_meters DOUBLE PRECISION CHECK (residual_meters IS NULL OR residual_meters >= 0),
    local_scale_meters_per_unit DOUBLE PRECISION CHECK (local_scale_meters_per_unit IS NULL OR local_scale_meters_per_unit > 0),
    accepted BOOLEAN NOT NULL DEFAULT FALSE,
    accepted_by TEXT,
    accepted_at TIMESTAMPTZ,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, registration_id),
    UNIQUE (project_id, client_operation_id),
    UNIQUE (map_layer_id, version),
    FOREIGN KEY (project_id, map_layer_id) REFERENCES si_map_layers(project_id, map_layer_id) ON DELETE RESTRICT,
    CHECK (jsonb_typeof(control_points) = 'array'),
    CHECK (accepted = (accepted_by IS NOT NULL AND accepted_at IS NOT NULL))
);

CREATE TABLE si_components (
    component_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    roof_section_id UUID NOT NULL,
    client_operation_id UUID NOT NULL,
    request_sha256 CHAR(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    name TEXT NOT NULL,
    component_type TEXT NOT NULL,
    normalized_geometry geometry(Geometry, 0) NOT NULL,
    world_geometry geometry(Geometry, 4326),
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, component_id),
    UNIQUE (project_id, client_operation_id),
    FOREIGN KEY (project_id, roof_section_id) REFERENCES si_roof_sections(project_id, roof_section_id) ON DELETE RESTRICT,
    CHECK (ST_IsValid(normalized_geometry)),
    CHECK (ST_XMin(Box2D(normalized_geometry)) >= 0 AND ST_YMin(Box2D(normalized_geometry)) >= 0),
    CHECK (ST_XMax(Box2D(normalized_geometry)) <= 1 AND ST_YMax(Box2D(normalized_geometry)) <= 1)
);

CREATE TABLE si_walks (
    walk_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    site_id UUID,
    map_layer_id UUID NOT NULL,
    inspector TEXT NOT NULL,
    device_installation_id UUID NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'ended', 'abandoned')),
    location_consent_at TIMESTAMPTZ NOT NULL,
    device_started_at TIMESTAMPTZ NOT NULL,
    server_started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    device_ended_at TIMESTAMPTZ,
    server_ended_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, walk_id),
    FOREIGN KEY (project_id, site_id) REFERENCES si_sites(project_id, site_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, map_layer_id) REFERENCES si_map_layers(project_id, map_layer_id) ON DELETE RESTRICT,
    CHECK ((status = 'ended') = (device_ended_at IS NOT NULL AND server_ended_at IS NOT NULL)),
    CHECK (device_ended_at IS NULL OR device_ended_at >= device_started_at)
);

CREATE UNIQUE INDEX uq_si_walks_one_active_inspector
    ON si_walks(project_id, inspector)
    WHERE status = 'active';

CREATE TABLE si_track_points (
    track_point_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    walk_id UUID NOT NULL,
    client_point_id UUID NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    captured_at TIMESTAMPTZ NOT NULL,
    world_point geography(Point, 4326) NOT NULL,
    altitude_meters DOUBLE PRECISION,
    gps_accuracy_meters DOUBLE PRECISION NOT NULL CHECK (gps_accuracy_meters >= 0),
    heading_degrees DOUBLE PRECISION CHECK (heading_degrees IS NULL OR (heading_degrees >= 0 AND heading_degrees < 360)),
    pitch_degrees DOUBLE PRECISION CHECK (pitch_degrees IS NULL OR (pitch_degrees >= -180 AND pitch_degrees <= 180)),
    roll_degrees DOUBLE PRECISION CHECK (roll_degrees IS NULL OR (roll_degrees >= -180 AND roll_degrees <= 180)),
    received_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (walk_id, client_point_id),
    UNIQUE (walk_id, sequence),
    FOREIGN KEY (project_id, walk_id) REFERENCES si_walks(project_id, walk_id) ON DELETE RESTRICT
);

CREATE TABLE si_uploads (
    upload_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    evidence_id UUID NOT NULL,
    client_operation_id UUID NOT NULL,
    request_sha256 CHAR(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    evidence_type TEXT NOT NULL CHECK (evidence_type IN ('photo', 'video', 'audio', 'document')),
    original_name TEXT NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL,
    created_by TEXT NOT NULL,
    object_key TEXT NOT NULL UNIQUE,
    expected_mime_type TEXT NOT NULL,
    expected_bytes BIGINT NOT NULL CHECK (expected_bytes BETWEEN 1 AND 10737418240),
    expected_sha256 CHAR(64) NOT NULL CHECK (expected_sha256 ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL CHECK (status IN ('created', 'uploading', 'verified', 'rejected', 'expired')),
    rejection_reason TEXT,
    server_metadata JSONB,
    expires_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, evidence_id),
    UNIQUE (project_id, client_operation_id),
    CHECK ((status = 'verified') = (completed_at IS NOT NULL)),
    CHECK (status <> 'rejected' OR rejection_reason IS NOT NULL)
);

CREATE TABLE si_evidence (
    evidence_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    upload_id UUID NOT NULL UNIQUE REFERENCES si_uploads(upload_id) ON DELETE RESTRICT,
    evidence_type TEXT NOT NULL CHECK (evidence_type IN ('photo', 'video', 'audio', 'document')),
    original_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    bytes BIGINT NOT NULL CHECK (bytes > 0),
    sha256 CHAR(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    object_key TEXT NOT NULL UNIQUE,
    captured_at TIMESTAMPTZ NOT NULL,
    captured_by TEXT NOT NULL,
    raw_world_position JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, evidence_id)
);

CREATE TABLE si_observations (
    observation_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    walk_id UUID NOT NULL,
    display_number INTEGER NOT NULL CHECK (display_number > 0),
    display_code TEXT GENERATED ALWAYS AS ('OBS-' || lpad(display_number::text, 4, '0')) STORED,
    captured_at TIMESTAMPTZ NOT NULL,
    inspector TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('information', 'good', 'maintenance', 'repair', 'critical')),
    severity TEXT NOT NULL CHECK (severity IN ('info', 'low', 'medium', 'high', 'critical')),
    status TEXT NOT NULL CHECK (status IN (
        'observed', 'verified', 'work_ordered', 'repair_in_progress',
        'repaired', 'qa_failed', 'reopened', 'qa_passed', 'closed'
    )),
    title TEXT NOT NULL,
    spoken_note TEXT NOT NULL DEFAULT '',
    raw_world_point geography(Point, 4326),
    raw_altitude_meters DOUBLE PRECISION,
    raw_gps_accuracy_meters DOUBLE PRECISION CHECK (raw_gps_accuracy_meters >= 0),
    raw_heading_degrees DOUBLE PRECISION CHECK (raw_heading_degrees IS NULL OR (raw_heading_degrees >= 0 AND raw_heading_degrees < 360)),
    raw_orientation JSONB NOT NULL DEFAULT '{}'::jsonb,
    initial_map_layer_id UUID NOT NULL,
    initial_roof_section_id UUID,
    initial_normalized_x DOUBLE PRECISION NOT NULL CHECK (initial_normalized_x BETWEEN 0 AND 1),
    initial_normalized_y DOUBLE PRECISION NOT NULL CHECK (initial_normalized_y BETWEEN 0 AND 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, observation_id),
    UNIQUE (project_id, display_number),
    UNIQUE (project_id, display_code),
    FOREIGN KEY (project_id, walk_id) REFERENCES si_walks(project_id, walk_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, initial_map_layer_id) REFERENCES si_map_layers(project_id, map_layer_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, initial_roof_section_id) REFERENCES si_roof_sections(project_id, roof_section_id) ON DELETE RESTRICT
);

CREATE TABLE si_observation_evidence (
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    observation_id UUID NOT NULL,
    evidence_id UUID NOT NULL,
    relationship TEXT NOT NULL CHECK (relationship IN ('capture', 'supporting', 'before', 'during', 'after', 'qa')),
    attached_by TEXT NOT NULL,
    attached_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (observation_id, evidence_id, relationship),
    FOREIGN KEY (project_id, observation_id) REFERENCES si_observations(project_id, observation_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, evidence_id) REFERENCES si_evidence(project_id, evidence_id) ON DELETE RESTRICT
);

CREATE TABLE si_pin_revisions (
    pin_revision_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    observation_id UUID NOT NULL,
    revision_number INTEGER NOT NULL CHECK (revision_number > 0),
    map_layer_id UUID NOT NULL,
    roof_section_id UUID,
    normalized_x DOUBLE PRECISION NOT NULL CHECK (normalized_x BETWEEN 0 AND 1),
    normalized_y DOUBLE PRECISION NOT NULL CHECK (normalized_y BETWEEN 0 AND 1),
    placement_method TEXT NOT NULL CHECK (placement_method IN ('gps_transform', 'camera_proposal', 'manual', 'capture_tap')),
    placement_accuracy_meters DOUBLE PRECISION CHECK (placement_accuracy_meters IS NULL OR placement_accuracy_meters >= 0),
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (observation_id, revision_number),
    FOREIGN KEY (project_id, observation_id) REFERENCES si_observations(project_id, observation_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, map_layer_id) REFERENCES si_map_layers(project_id, map_layer_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, roof_section_id) REFERENCES si_roof_sections(project_id, roof_section_id) ON DELETE RESTRICT
);

CREATE TABLE si_ai_interpretations (
    ai_interpretation_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    observation_id UUID NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    pipeline_version TEXT NOT NULL,
    evidence_set_sha256 CHAR(64) NOT NULL CHECK (evidence_set_sha256 ~ '^[0-9a-f]{64}$'),
    draft JSONB NOT NULL,
    confidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    processing_started_at TIMESTAMPTZ NOT NULL,
    processing_completed_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (processing_completed_at >= processing_started_at),
    UNIQUE (observation_id, version),
    UNIQUE (observation_id, pipeline_version, evidence_set_sha256),
    FOREIGN KEY (project_id, observation_id) REFERENCES si_observations(project_id, observation_id) ON DELETE RESTRICT
);

CREATE TABLE si_verifications (
    verification_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    observation_id UUID NOT NULL,
    ai_interpretation_id UUID,
    version INTEGER NOT NULL CHECK (version > 0),
    decision TEXT NOT NULL CHECK (decision IN ('accepted', 'corrected', 'rejected')),
    verified_finding JSONB,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (observation_id, version),
    FOREIGN KEY (project_id, observation_id) REFERENCES si_observations(project_id, observation_id) ON DELETE RESTRICT,
    FOREIGN KEY (ai_interpretation_id) REFERENCES si_ai_interpretations(ai_interpretation_id) ON DELETE RESTRICT,
    CHECK ((decision = 'rejected') OR verified_finding IS NOT NULL)
);

CREATE TABLE si_observation_events (
    event_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    observation_id UUID NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'observed', 'verified', 'work_order_linked', 'repair_started',
        'repair_completed', 'qa_passed', 'qa_failed', 'closed', 'reopened'
    )),
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (project_id, observation_id) REFERENCES si_observations(project_id, observation_id) ON DELETE RESTRICT
);

CREATE TABLE si_repairs (
    repair_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    observation_id UUID NOT NULL,
    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
    work_order_reference TEXT,
    assigned_to TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (observation_id, attempt_number),
    UNIQUE (project_id, repair_id),
    FOREIGN KEY (project_id, observation_id) REFERENCES si_observations(project_id, observation_id) ON DELETE RESTRICT
);

CREATE TABLE si_repair_evidence (
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    repair_id UUID NOT NULL,
    evidence_id UUID NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('before', 'during', 'after', 'qa')),
    note TEXT NOT NULL DEFAULT '',
    attached_by TEXT NOT NULL,
    attached_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (repair_id, evidence_id, phase),
    FOREIGN KEY (project_id, repair_id) REFERENCES si_repairs(project_id, repair_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, evidence_id) REFERENCES si_evidence(project_id, evidence_id) ON DELETE RESTRICT
);

CREATE TABLE si_reports (
    report_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    report_type TEXT NOT NULL CHECK (report_type IN ('site_assessment', 'site_inspection', 'repair_closeout')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    state TEXT NOT NULL CHECK (state IN ('frozen', 'rendering', 'validated', 'published', 'failed', 'superseded')),
    snapshot JSONB NOT NULL,
    snapshot_sha256 CHAR(64) NOT NULL CHECK (snapshot_sha256 ~ '^[0-9a-f]{64}$'),
    template_version TEXT NOT NULL,
    published_relative_path TEXT,
    pdf_sha256 CHAR(64) CHECK (pdf_sha256 IS NULL OR pdf_sha256 ~ '^[0-9a-f]{64}$'),
    pdf_bytes BIGINT CHECK (pdf_bytes IS NULL OR pdf_bytes > 0),
    page_count INTEGER CHECK (page_count IS NULL OR page_count > 0),
    milestone_code TEXT CHECK (milestone_code IS NULL OR milestone_code IN ('C2', 'C8', 'C9')),
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    published_at TIMESTAMPTZ,
    UNIQUE (project_id, report_type, version),
    CHECK ((state = 'published') = (
        published_relative_path IS NOT NULL AND pdf_sha256 IS NOT NULL
        AND pdf_bytes IS NOT NULL AND page_count IS NOT NULL
        AND milestone_code IS NOT NULL AND published_at IS NOT NULL
    ))
);

CREATE TABLE si_jobs (
    job_id UUID PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    job_type TEXT NOT NULL CHECK (job_type IN ('map_derivative', 'ai_interpretation', 'report_publish')),
    resource_type TEXT NOT NULL,
    resource_id UUID NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_sha256 CHAR(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    request_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'retry_wait', 'complete', 'failed')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    safe_error JSONB,
    result JSONB,
    requested_by TEXT NOT NULL,
    next_attempt_at TIMESTAMPTZ,
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, idempotency_key),
    CHECK (state <> 'complete' OR (result IS NOT NULL AND completed_at IS NOT NULL)),
    CHECK (state <> 'failed' OR safe_error IS NOT NULL)
);

CREATE TABLE si_sync_operations (
    sync_operation_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    device_installation_id UUID NOT NULL,
    client_operation_id UUID NOT NULL,
    operation_type TEXT NOT NULL,
    payload_sha256 CHAR(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    state TEXT NOT NULL CHECK (state IN (
        'applied', 'duplicate_same_payload', 'blocked_dependency',
        'retryable_error', 'permanent_error'
    )),
    resource_type TEXT,
    resource_id UUID,
    receipt JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, client_operation_id)
);

CREATE TABLE si_audit_log (
    audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES si_project_bindings(project_id) ON DELETE RESTRICT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    before_sha256 CHAR(64) CHECK (before_sha256 IS NULL OR before_sha256 ~ '^[0-9a-f]{64}$'),
    after_sha256 CHAR(64) CHECK (after_sha256 IS NULL OR after_sha256 ~ '^[0-9a-f]{64}$'),
    context JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX idx_si_sites_world ON si_sites USING GIST(boundary_world);
CREATE INDEX idx_si_roof_sections_normalized ON si_roof_sections USING GIST(normalized_boundary);
CREATE INDEX idx_si_roof_sections_world ON si_roof_sections USING GIST(world_boundary);
CREATE INDEX idx_si_components_normalized ON si_components USING GIST(normalized_geometry);
CREATE INDEX idx_si_components_world ON si_components USING GIST(world_geometry);
CREATE INDEX idx_si_track_points_world ON si_track_points USING GIST(world_point);
CREATE INDEX idx_si_track_points_walk_time ON si_track_points(walk_id, captured_at, sequence);
CREATE INDEX idx_si_observations_world ON si_observations USING GIST(raw_world_point);
CREATE INDEX idx_si_observations_project_status ON si_observations(project_id, status, severity, captured_at DESC);
CREATE INDEX idx_si_pin_revisions_observation ON si_pin_revisions(observation_id, revision_number DESC);
CREATE INDEX idx_si_events_observation ON si_observation_events(observation_id, created_at);
CREATE INDEX idx_si_sync_device ON si_sync_operations(project_id, device_installation_id, created_at);
CREATE INDEX idx_si_jobs_ready ON si_jobs(state, updated_at) WHERE state IN ('queued', 'retry_wait');

CREATE VIEW si_observation_current_pin AS
SELECT DISTINCT ON (observation_id)
    project_id, observation_id, pin_revision_id, revision_number,
    map_layer_id, roof_section_id, normalized_x, normalized_y,
    placement_method, placement_accuracy_meters, reason, actor, created_at
FROM si_pin_revisions
ORDER BY observation_id, revision_number DESC;

CREATE TRIGGER si_project_bindings_touch BEFORE UPDATE ON si_project_bindings
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_map_layers_touch BEFORE UPDATE ON si_map_layers
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_walks_touch BEFORE UPDATE ON si_walks
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_uploads_touch BEFORE UPDATE ON si_uploads
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_reports_touch BEFORE UPDATE ON si_reports
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_jobs_touch BEFORE UPDATE ON si_jobs
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_sync_operations_touch BEFORE UPDATE ON si_sync_operations
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER si_observations_protect_evidence BEFORE UPDATE ON si_observations
    FOR EACH ROW EXECUTE FUNCTION protect_observation_evidence();
CREATE TRIGGER si_reports_protect_snapshot BEFORE UPDATE ON si_reports
    FOR EACH ROW EXECUTE FUNCTION protect_report_snapshot();

CREATE TRIGGER si_track_points_append_only BEFORE UPDATE OR DELETE ON si_track_points
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_evidence_append_only BEFORE UPDATE OR DELETE ON si_evidence
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_observation_evidence_append_only BEFORE UPDATE OR DELETE ON si_observation_evidence
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_pin_revisions_append_only BEFORE UPDATE OR DELETE ON si_pin_revisions
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_ai_interpretations_append_only BEFORE UPDATE OR DELETE ON si_ai_interpretations
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_verifications_append_only BEFORE UPDATE OR DELETE ON si_verifications
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_observation_events_append_only BEFORE UPDATE OR DELETE ON si_observation_events
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_repair_evidence_append_only BEFORE UPDATE OR DELETE ON si_repair_evidence
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER si_audit_log_append_only BEFORE UPDATE OR DELETE ON si_audit_log
    FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();

COMMIT;
