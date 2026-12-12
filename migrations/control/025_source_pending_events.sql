-- Polling checkpoints and the events they discovered commit together.
CREATE TABLE control_source_pending_events (
    tenant_id text NOT NULL REFERENCES control_tenants(id) ON DELETE CASCADE,
    source_id text NOT NULL,
    external_event_id text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_id, external_event_id)
);
