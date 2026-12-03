"""Static safety contract for the unapplied PostGIS migration pair."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
UP = (ROOT / "app" / "migrations" / "007_site_intelligence_postgis.sql").read_text(encoding="utf-8")
DOWN = (ROOT / "app" / "migrations" / "007_site_intelligence_postgis.down.sql").read_text(encoding="utf-8")


def test_migration_is_explicitly_postgres_postgis_not_sqlite():
    assert "CREATE EXTENSION IF NOT EXISTS postgis" in UP
    assert "CREATE SCHEMA IF NOT EXISTS trt_site_intelligence" in UP
    assert "geography(Point, 4326)" in UP
    assert "PRAGMA" not in UP


def test_all_core_spatial_lifecycle_tables_exist():
    for table in (
        "si_project_bindings", "si_sites", "si_map_layers",
        "si_roof_sections", "si_layer_registrations", "si_components",
        "si_walks", "si_track_points", "si_uploads", "si_evidence",
        "si_observations", "si_observation_evidence", "si_pin_revisions",
        "si_ai_interpretations", "si_verifications", "si_observation_events",
        "si_repairs", "si_repair_evidence", "si_reports", "si_jobs",
        "si_sync_operations", "si_audit_log",
    ):
        assert f"CREATE TABLE {table}" in UP


def test_project_boundaries_idempotency_and_spatial_indexes_are_pinned():
    assert "UNIQUE (project_id, client_operation_id)" in UP
    assert "UNIQUE (project_id, display_code)" in UP
    assert "FOREIGN KEY (project_id, observation_id)" in UP
    assert "initial_normalized_x BETWEEN 0 AND 1" in UP
    assert "initial_normalized_y BETWEEN 0 AND 1" in UP
    for index in (
        "idx_si_track_points_world", "idx_si_observations_world",
        "idx_si_roof_sections_normalized", "idx_si_components_normalized",
    ):
        assert f"CREATE INDEX {index}" in UP
        assert "USING GIST" in UP[UP.index(f"CREATE INDEX {index}"):][:180]


def test_raw_and_interpretive_evidence_are_append_only():
    for trigger in (
        "si_track_points_append_only", "si_evidence_append_only",
        "si_pin_revisions_append_only", "si_ai_interpretations_append_only",
        "si_verifications_append_only", "si_observation_events_append_only",
        "si_repair_evidence_append_only", "si_audit_log_append_only",
    ):
        assert f"CREATE TRIGGER {trigger}" in UP
    assert "BEFORE UPDATE OR DELETE" in UP
    assert "reject_append_only_mutation" in UP
    assert "CREATE TRIGGER si_observations_protect_evidence" in UP
    assert "protect_observation_evidence" in UP
    assert "CREATE TRIGGER si_reports_protect_snapshot" in UP
    assert "protect_report_snapshot" in UP


def test_ai_provenance_and_full_same_pin_lifecycle_are_persisted():
    for column in (
        "provider TEXT NOT NULL",
        "model TEXT NOT NULL",
        "evidence_set_sha256 CHAR(64) NOT NULL",
        "processing_started_at TIMESTAMPTZ NOT NULL",
        "processing_completed_at TIMESTAMPTZ NOT NULL",
    ):
        assert column in UP
    for status in (
        "'work_ordered'", "'repair_in_progress'", "'repaired'",
        "'qa_failed'", "'reopened'", "'qa_passed'", "'closed'",
    ):
        assert status in UP


def test_down_migration_removes_only_the_isolated_schema():
    assert "DROP SCHEMA IF EXISTS trt_site_intelligence CASCADE" in DOWN
    assert "DROP EXTENSION" not in DOWN
    assert "DROP DATABASE" not in DOWN
