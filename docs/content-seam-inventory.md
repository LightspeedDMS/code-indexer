# Content seam inventory (generated -- do not edit)

Generated from the tracked [inventory JSON](../tests/unit/server/content_seam_inventory.json). This snapshot can
lag behind the current source tree.

Set up and activate the [development environment](../CONTRIBUTING.md#setup)
with Python 3.10 or newer (within the supported range). From the repository
root, install the in-tree test kit in editable mode, then regenerate the JSON
and this page together.

```bash
python3 -m pip install -e packages/cidx-testkit
python3 -m tests.unit.server.test_content_seam_inventory --write
```

Review new rows and classify them before publishing a refreshed inventory.
The [shared golden-repos mount check](index-store-cross-pod.md#shared-golden-repos-mount)
uses the running server's backend selections, state paths, and mount information.

| Class | Rows |
|---|---|
| unclassified | 0 |
| repo-read | 0 |
| repo-write | 0 |
| cidx-state-in-repo | 988 |
| migrated | 521 |
| refused | 8 |
| local-only | 520 |
| cidx-state | 978 |
| not-repo | 544 |

## Modules with open rows

| Module | unclassified | repo-read | repo-write | cidx-state-in-repo |
|---|---|---|---|---|
| `backends/filesystem_backend.py` | 0 | 0 | 0 | 7 |
| `cidx_depmap/server/lifecycle.py` | 0 | 0 | 0 | 5 |
| `cidx_memory/server/memory_retrieval_pipeline.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/cli.py` | 0 | 0 | 0 | 2 |
| `cidx_scip/database/builder.py` | 0 | 0 | 0 | 3 |
| `cidx_scip/database/migration.py` | 0 | 0 | 0 | 5 |
| `cidx_scip/database/schema.py` | 0 | 0 | 0 | 5 |
| `cidx_scip/database/verify.py` | 0 | 0 | 0 | 3 |
| `cidx_scip/generator.py` | 0 | 0 | 0 | 7 |
| `cidx_scip/indexers/csharp.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/indexers/go.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/indexers/java.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/indexers/plugin_backend.py` | 0 | 0 | 0 | 5 |
| `cidx_scip/indexers/python.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/indexers/typescript.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/query/backends.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/query/composites.py` | 0 | 0 | 0 | 6 |
| `cidx_scip/query/primitives.py` | 0 | 0 | 0 | 2 |
| `cidx_scip/server/index_builder.py` | 0 | 0 | 0 | 2 |
| `cidx_scip/server/lifecycle.py` | 0 | 0 | 0 | 7 |
| `cidx_scip/server/multi_service.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/server/query_service.py` | 0 | 0 | 0 | 2 |
| `cidx_scip/server/reconcile.py` | 0 | 0 | 0 | 3 |
| `cidx_scip/server/web/query_page.py` | 0 | 0 | 0 | 1 |
| `cidx_scip/status.py` | 0 | 0 | 0 | 4 |
| `cli.py` | 0 | 0 | 0 | 19 |
| `cli_daemon_delegation.py` | 0 | 0 | 0 | 1 |
| `config.py` | 0 | 0 | 0 | 14 |
| `daemon/socket_helper.py` | 0 | 0 | 0 | 2 |
| `global_repos/alias_manager.py` | 0 | 0 | 0 | 2 |
| `global_repos/control_plane_metadata.py` | 0 | 0 | 0 | 14 |
| `global_repos/frontmatter_verifier.py` | 0 | 0 | 0 | 2 |
| `global_repos/local_source_manifest.py` | 0 | 0 | 0 | 4 |
| `global_repos/refresh_integrity_gate.py` | 0 | 0 | 0 | 15 |
| `global_repos/refresh_scheduler.py` | 0 | 0 | 0 | 12 |
| `global_repos/regex_search.py` | 0 | 0 | 0 | 1 |
| `global_repos/snapshot_reader_lease.py` | 0 | 0 | 0 | 2 |
| `global_repos/trigram_index_manager.py` | 0 | 0 | 0 | 13 |
| `global_repos/write_mode_marker_cleanup.py` | 0 | 0 | 0 | 8 |
| `mode_detection/command_mode_detector.py` | 0 | 0 | 0 | 6 |
| `mode_specific_handlers.py` | 0 | 0 | 0 | 1 |
| `proxy/config_manager.py` | 0 | 0 | 0 | 1 |
| `proxy/proxy_initializer.py` | 0 | 0 | 0 | 6 |
| `server/cache/fts_index_cache.py` | 0 | 0 | 0 | 5 |
| `server/cache/hnsw_index_cache.py` | 0 | 0 | 0 | 4 |
| `server/cache/id_index_cache.py` | 0 | 0 | 0 | 3 |
| `server/mcp/handlers/_provider_temporal_job.py` | 0 | 0 | 0 | 1 |
| `server/mcp/handlers/repos.py` | 0 | 0 | 0 | 3 |
| `server/query/semantic_query_manager.py` | 0 | 0 | 0 | 4 |
| `server/repositories/activated_repo_manager.py` | 0 | 0 | 0 | 8 |
| `server/repositories/golden_repo_manager.py` | 0 | 0 | 0 | 26 |
| `server/routers/activated_repos.py` | 0 | 0 | 0 | 7 |
| `server/routers/inline_query.py` | 0 | 0 | 0 | 1 |
| `server/routers/repository_health.py` | 0 | 0 | 0 | 6 |
| `server/services/activated_repo_index_manager.py` | 0 | 0 | 0 | 21 |
| `server/services/backfill_journal_service.py` | 0 | 0 | 0 | 6 |
| `server/services/cidx_meta_backup/branch_detect.py` | 0 | 0 | 0 | 1 |
| `server/services/cidx_meta_content.py` | 0 | 0 | 0 | 1 |
| `server/services/config_seeding.py` | 0 | 0 | 0 | 2 |
| `server/services/config_service.py` | 0 | 0 | 0 | 7 |
| `server/services/dashboard_service.py` | 0 | 0 | 0 | 3 |
| `server/services/description_refresh_scheduler.py` | 0 | 0 | 0 | 9 |
| `server/services/diagnostics_service.py` | 0 | 0 | 0 | 5 |
| `server/services/file_service.py` | 0 | 0 | 0 | 1 |
| `server/services/fleet_migration/completion_gate.py` | 0 | 0 | 0 | 12 |
| `server/services/fleet_migration/discovery.py` | 0 | 0 | 0 | 4 |
| `server/services/fleet_migration/orchestrator.py` | 0 | 0 | 0 | 4 |
| `server/services/fleet_migration/quarantine.py` | 0 | 0 | 0 | 4 |
| `server/services/fts_backfill/policy.py` | 0 | 0 | 0 | 1 |
| `server/services/fts_index_builder.py` | 0 | 0 | 0 | 5 |
| `server/services/git_operations_service.py` | 0 | 0 | 0 | 2 |
| `server/services/golden_index_backfill.py` | 0 | 0 | 0 | 4 |
| `server/services/hnsw_orphan_sweep/discovery.py` | 0 | 0 | 0 | 3 |
| `server/services/hnsw_orphan_sweep/repair_executor.py` | 0 | 0 | 0 | 5 |
| `server/services/index_freshness.py` | 0 | 0 | 0 | 3 |
| `server/services/langfuse_trace_sync_service.py` | 0 | 0 | 0 | 1 |
| `server/services/memory_index_lookup.py` | 0 | 0 | 0 | 1 |
| `server/services/metadata_outbox/sinks.py` | 0 | 0 | 0 | 2 |
| `server/services/metadata_reader.py` | 0 | 0 | 0 | 6 |
| `server/services/provider_index_service.py` | 0 | 0 | 0 | 6 |
| `server/services/repository_health_aggregator.py` | 0 | 0 | 0 | 12 |
| `server/services/semantic_backfill/policy.py` | 0 | 0 | 0 | 8 |
| `server/services/semantic_index_check.py` | 0 | 0 | 0 | 1 |
| `server/services/stats_service.py` | 0 | 0 | 0 | 1 |
| `server/services/temporal_legacy_migration/mover.py` | 0 | 0 | 0 | 54 |
| `server/services/temporal_legacy_migration/verification.py` | 0 | 0 | 0 | 15 |
| `server/services/versioned_snapshot_reclaim.py` | 0 | 0 | 0 | 1 |
| `server/startup/bootstrap.py` | 0 | 0 | 0 | 7 |
| `server/startup/claude_cli_startup.py` | 0 | 0 | 0 | 1 |
| `server/startup/lifespan.py` | 0 | 0 | 0 | 2 |
| `server/startup/nfs_self_check.py` | 0 | 0 | 0 | 6 |
| `server/storage/shared/catalog_tree_permissions.py` | 0 | 0 | 0 | 1 |
| `server/validators/composite_repo_validator.py` | 0 | 0 | 0 | 2 |
| `server/web/pages/activated_repos.py` | 0 | 0 | 0 | 3 |
| `server/web/pages/golden_repos.py` | 0 | 0 | 0 | 4 |
| `services/chunk_migration_cli.py` | 0 | 0 | 0 | 11 |
| `services/config_fixer.py` | 0 | 0 | 0 | 13 |
| `services/fts_file_documents.py` | 0 | 0 | 0 | 5 |
| `services/fts_lifecycle.py` | 0 | 0 | 0 | 9 |
| `services/git_aware_watch_handler.py` | 0 | 0 | 0 | 1 |
| `services/git_detection.py` | 0 | 0 | 0 | 6 |
| `services/hnsw_health_service.py` | 0 | 0 | 0 | 8 |
| `services/indexing_lock.py` | 0 | 0 | 0 | 9 |
| `services/indexing_progress_log.py` | 0 | 0 | 0 | 8 |
| `services/json_validator.py` | 0 | 0 | 0 | 3 |
| `services/language_mapper.py` | 0 | 0 | 0 | 4 |
| `services/local_project_init.py` | 0 | 0 | 0 | 1 |
| `services/multi_index_query_service.py` | 0 | 0 | 0 | 4 |
| `services/progressive_metadata.py` | 0 | 0 | 0 | 11 |
| `services/provider_health_bridge.py` | 0 | 0 | 0 | 13 |
| `services/provider_metadata_path.py` | 0 | 0 | 0 | 3 |
| `services/provider_rebuild_check.py` | 0 | 0 | 0 | 2 |
| `services/tantivy_index_manager.py` | 0 | 0 | 0 | 16 |
| `services/temporal/temporal_blank_out.py` | 0 | 0 | 0 | 4 |
| `services/temporal/temporal_collection_naming.py` | 0 | 0 | 0 | 12 |
| `services/temporal/temporal_indexer.py` | 0 | 0 | 0 | 5 |
| `services/temporal/temporal_migration.py` | 0 | 0 | 0 | 24 |
| `services/temporal/temporal_progressive_metadata.py` | 0 | 0 | 0 | 10 |
| `services/temporal/temporal_projection_matrix.py` | 0 | 0 | 0 | 10 |
| `services/temporal/temporal_reconciliation.py` | 0 | 0 | 0 | 1 |
| `services/temporal/temporal_row_existence.py` | 0 | 0 | 0 | 2 |
| `services/temporal/temporal_status.py` | 0 | 0 | 0 | 5 |
| `services/temporal/temporal_structure_marker.py` | 0 | 0 | 0 | 5 |
| `services/vector_calculation_manager.py` | 0 | 0 | 0 | 1 |
| `services/watch_metadata.py` | 0 | 0 | 0 | 7 |
| `storage/background_index_rebuilder.py` | 0 | 0 | 0 | 12 |
| `storage/filesystem_vector_store.py` | 0 | 0 | 0 | 80 |
| `storage/hnsw_index_manager.py` | 0 | 0 | 0 | 45 |
| `storage/id_index_manager.py` | 0 | 0 | 0 | 9 |
| `storage/projection_matrix_manager.py` | 0 | 0 | 0 | 2 |
| `storage/shared/chunk_layout.py` | 0 | 0 | 0 | 9 |
| `storage/shared/chunk_store_cache.py` | 0 | 0 | 0 | 2 |
| `storage/shared/collection_dedup_repair.py` | 0 | 0 | 0 | 35 |
| `storage/shared/collection_meta_cache.py` | 0 | 0 | 0 | 3 |
| `storage/shared/collection_migration.py` | 0 | 0 | 0 | 34 |
| `storage/shared/hnsw_sync_state.py` | 0 | 0 | 0 | 9 |
| `storage/shared/id_mapping_cache.py` | 0 | 0 | 0 | 2 |
| `storage/sqlite_chunk_store.py` | 0 | 0 | 0 | 5 |
| `storage/temporal_metadata_sqlite_backend.py` | 0 | 0 | 0 | 2 |
| `storage/temporal_metadata_store.py` | 0 | 0 | 0 | 4 |
| `utils/atomic_json.py` | 0 | 0 | 0 | 8 |
| `utils/exception_logger.py` | 0 | 0 | 0 | 2 |
| `utils/file_locking.py` | 0 | 0 | 0 | 1 |
| `utils/log_path_helper.py` | 0 | 0 | 0 | 1 |
| `utils/yaml_utils.py` | 0 | 0 | 0 | 5 |

## Local git and .git probes still open in the indexing and query paths

The [inventory tests](../tests/unit/server/test_content_seam_inventory.py) enforce a ceiling on open access counts in these paths.

| Module | Function | Op | Note |
|---|---|---|---|
