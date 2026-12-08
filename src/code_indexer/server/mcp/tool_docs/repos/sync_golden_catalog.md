---
name: sync_golden_catalog
category: repos
required_permission: manage_golden_repos
tl_dr: '[ADMIN ONLY] Run the golden catalog sync (GitLab) once, as a dry run or for real (async, returns job_id). Requires MCP elevation when enforcement is on.'
slim_description: "[ADMIN ONLY] Sync golden repositories with the configured GitLab groups once. A dry run (the default) reports planned adds, alias renames and origin repairs."
inputSchema:
  type: object
  properties:
    dry_run:
      type: boolean
      description: Report the plan only (default true)
    scope:
      type: string
      enum: [catalog, all]
      description: Catalog scope (catalog and all are equivalent)
outputSchema:
  type: object
  properties:
    success:
      type: boolean
      description: Whether the run was accepted
    job_id:
      type: string
      description: Background job ID; its result holds the plan and what was applied
    message:
      type: string
      description: Status message
    error:
      type: string
      description: Error message if refused
  required:
  - success
---

Run the golden catalog sync once. Returns a job_id; poll it with get_job_details. The job result holds the plan, and in apply mode what was applied.

CATALOG (scope catalog): The catalog is the projects of the configured GitLab groups plus explicitly listed repositories.
- New projects are added under deterministic shortest-unique path aliases (`team-example-app`).
- `<leaf>-N` aliases are renamed without re-cloning or re-embedding.
- Misassigned rows are renamed and corrected to what the clone holds.
- An origin that was repointed while the content stayed on its clone source is healed.
- Repositories that vanished upstream are reported, never removed.

The scheduled sync uses CIDX_GOLDEN_CATALOG_SYNC_MODE, which defaults to off. One pass runs at a time across the cluster.

ELEVATION: Matches REST POST /api/admin/golden-catalog/sync. It requires the admin role and, when elevation enforcement is on, an active elevation window.

RELATED TOOLS: get_job_details, rename_golden_repo, add_golden_repo, remove_golden_repo.
