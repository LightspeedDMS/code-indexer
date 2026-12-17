-- ^ hazard altering a second existing SIEM table in one file => deadlock with a running worker; the rest is in 084
-- ^ coupled SIEM boundary columns with src/code_indexer/server/services/siem_delivery/db.py:ensure_sqlite_schema
ALTER TABLE siem_delivery_queue
    ADD COLUMN IF NOT EXISTS boundary_settled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS boundary_settled_keys TEXT,
    ADD COLUMN IF NOT EXISTS captured_destination_key TEXT;
CREATE INDEX IF NOT EXISTS idx_siem_queue_captured_created
    ON siem_delivery_queue (captured_destination_key, created_at)
    WHERE captured_destination_key IS NOT NULL;
