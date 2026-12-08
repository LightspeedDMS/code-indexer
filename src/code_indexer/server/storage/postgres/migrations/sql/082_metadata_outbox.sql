-- ^ invariant metadata_outbox entry = key; replay reads current registry state after claiming
CREATE TABLE IF NOT EXISTS metadata_outbox (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_metadata_outbox_key
    ON metadata_outbox (kind, name, id);

-- ^ see src/code_indexer/server/services/metadata_outbox/depth_gauge.py:OUTBOX_DEPTH_METRIC; rollback gate
CREATE TABLE IF NOT EXISTS metadata_outbox_state (
    id                   INTEGER PRIMARY KEY,
    drain_started_epoch  DOUBLE PRECISION,
    drain_sink           TEXT,
    stopped_at           TEXT,
    stopped_reason       TEXT,
    stopped_sink         TEXT
);
