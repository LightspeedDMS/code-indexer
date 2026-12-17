-- ^ coupled arming copy and siem_boundary_period with src/code_indexer/server/services/siem_delivery/db.py:ensure_sqlite_schema
ALTER TABLE siem_destinations ADD COLUMN IF NOT EXISTS last_armed_at TIMESTAMPTZ;
-- ^ hazard skipping this copy => a disable before the first refresh loses the arming and its captures count as late
UPDATE siem_destinations
SET last_armed_at = (SELECT armed_at FROM siem_delivery_state WHERE id = 1)
WHERE last_armed_at IS NULL
  AND destination_key = (SELECT armed_destination_key FROM siem_delivery_state WHERE id = 1);

-- ^ hazard adding columns to siem_delivery_state instead => prepared SELECT * of running older workers fails and events are lost
CREATE TABLE IF NOT EXISTS siem_boundary_period (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    baseline_at TIMESTAMPTZ,
    late_total BIGINT NOT NULL DEFAULT 0
);
-- ^ why a baseline, not a recount of old captures; retention deleted opening rows before their closing rows
INSERT INTO siem_boundary_period (id, baseline_at)
SELECT 1, CASE WHEN EXISTS (
    SELECT 1 FROM siem_delivery_queue WHERE boundary_kind IS NOT NULL
) THEN now() END
ON CONFLICT (id) DO NOTHING;
