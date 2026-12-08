-- ^ why seed default_branch as master, not from global_repos; global_repos has no branch column
INSERT INTO golden_repos_metadata (
    alias, repo_url, default_branch, clone_path,
    created_at, enable_temporal, temporal_options
)
SELECT
    regexp_replace(g.alias_name, '-global$', ''),
    g.repo_url,
    'master',
    g.index_path,
    g.created_at,
    COALESCE(g.enable_temporal, false),
    g.temporal_options
FROM global_repos g
WHERE g.repo_url IS NOT NULL
  AND regexp_replace(g.alias_name, '-global$', '') NOT IN (
    SELECT alias FROM golden_repos_metadata
);
