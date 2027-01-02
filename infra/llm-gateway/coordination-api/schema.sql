-- Phase 1 Thalamus coordination/ledger schema (ADR-0506).
-- PostgreSQL HA target; no production migration implied by applying this file.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at DOUBLE PRECISION NOT NULL
);

CREATE SEQUENCE IF NOT EXISTS thalamus_fencing_token_seq START WITH 1 INCREMENT BY 1;

CREATE TABLE IF NOT EXISTS coordination_instances (
    instance_id TEXT PRIMARY KEY,
    lease_expires DOUBLE PRECISION NOT NULL,
    heartbeat_at DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS request_ledger (
    request_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    client TEXT NOT NULL,
    user_label TEXT,
    session_hash TEXT,
    key_source TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL,
    owner TEXT,
    owner_instance TEXT,
    fencing_token BIGINT NOT NULL,
    lease_expires DOUBLE PRECISION,
    route_id TEXT,
    final_status INTEGER,
    final_reason TEXT,
    final_provider_status INTEGER,
    response_status INTEGER,
    response_kind TEXT,
    response_ref TEXT,
    response_size BIGINT,
    response_expires DOUBLE PRECISION,
    response_stored INTEGER NOT NULL DEFAULT 0,
    dispatch_started INTEGER NOT NULL DEFAULT 0,
    delivered_at DOUBLE PRECISION,
    delivery_state TEXT NOT NULL DEFAULT 'unknown',
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    completed_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS request_ledger_state_idx ON request_ledger (state);
CREATE INDEX IF NOT EXISTS request_ledger_owner_instance_idx ON request_ledger (owner_instance)
    WHERE state = 'active';
CREATE INDEX IF NOT EXISTS request_ledger_lease_idx ON request_ledger (lease_expires)
    WHERE state = 'active';
CREATE INDEX IF NOT EXISTS request_ledger_response_expires_idx ON request_ledger (response_expires)
    WHERE response_expires IS NOT NULL;

CREATE TABLE IF NOT EXISTS request_attempts (
    request_id TEXT NOT NULL REFERENCES request_ledger(request_id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL,
    tenant TEXT NOT NULL,
    model TEXT,
    route_id TEXT,
    route_class TEXT,
    classifier_source TEXT,
    attempt_index INTEGER,
    state TEXT NOT NULL,
    dispatch_started INTEGER NOT NULL DEFAULT 0,
    dispatch_at DOUBLE PRECISION,
    released_at DOUBLE PRECISION,
    provider_status INTEGER,
    outcome TEXT,
    reserved_micros BIGINT,
    currency TEXT NOT NULL DEFAULT 'USD',
    pricing_basis TEXT,
    reserved_at DOUBLE PRECISION NOT NULL,
    settlement_state TEXT NOT NULL,
    actual_micros BIGINT,
    settlement_basis TEXT,
    cost_json JSONB,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (request_id, attempt_id)
);

CREATE INDEX IF NOT EXISTS request_attempts_tenant_idx ON request_attempts (tenant, settlement_state, reserved_at);

CREATE TABLE IF NOT EXISTS exposure_caps (
    scope TEXT PRIMARY KEY,
    limit_micros BIGINT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    period TEXT NOT NULL DEFAULT 'month'
);

CREATE TABLE IF NOT EXISTS response_blobs (
    ref TEXT PRIMARY KEY,
    request_id TEXT,
    backend TEXT NOT NULL,
    ciphertext BYTEA,
    bytes BIGINT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS response_blobs_expires_idx ON response_blobs (expires_at);

CREATE TABLE IF NOT EXISTS coord_leases (
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    token TEXT NOT NULL,
    fencing_token BIGINT NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    acquired_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (kind, scope)
);

CREATE TABLE IF NOT EXISTS circuits (
    model TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    failures INTEGER NOT NULL,
    eligible DOUBLE PRECISION NOT NULL,
    generation BIGINT NOT NULL,
    last_failure DOUBLE PRECISION NOT NULL
);
