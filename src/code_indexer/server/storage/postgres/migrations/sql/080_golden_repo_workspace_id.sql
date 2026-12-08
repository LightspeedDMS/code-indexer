ALTER TABLE golden_repos_metadata
    ADD COLUMN IF NOT EXISTS workspace_id TEXT;
