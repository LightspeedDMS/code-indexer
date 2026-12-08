-- ^ invariant golden_repo_aliases.updated_at = fixed-width UTC text; import_if_newer compares it lexically
CREATE TABLE IF NOT EXISTS golden_repo_aliases (
    name        TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS write_mode_markers (
    name        TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- ^ invariant import_if_newer requires updated_at > deleted_at; stale files cannot revive deleted aliases
CREATE TABLE IF NOT EXISTS control_plane_metadata_tombstones (
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    deleted_at  TEXT NOT NULL,
    PRIMARY KEY (kind, name)
);
