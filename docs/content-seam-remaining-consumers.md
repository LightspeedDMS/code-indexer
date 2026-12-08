# Control-plane metadata and file rollback

Golden-repository alias pointers and write-mode markers live in the server's
registry, backed by SQLite in solo mode or PostgreSQL in cluster mode.
[ControlPlaneMetadata](../src/code_indexer/global_repos/control_plane_metadata.py)
provides both stores to the alias and write-mode managers. Startup import
accepts a legacy JSON document only if its timestamp is strictly newer than
both the existing registry document and the deletion tombstone, when present.
An older server image can recreate a deleted alias by writing a file with a
timestamp after the tombstone. Until import succeeds, registry misses can still
consult the files. Processes without a registry installed use the files directly.

With `metadata_read_source=registry` and `metadata_file_dual_write=true`, each
mutation commits its registry change and replay request in the same transaction.
The leader's [outbox sweeper](../src/code_indexer/server/services/metadata_outbox/sweeper.py)
claims pending work and reconciles the file with the current registry state.
This lets later changes supersede an earlier replay that failed. The default
`metadata_outbox_sink=auto` resolves to the content writer on a delegated
server and to `local-files` otherwise. A missing delegated writer leaves the
work pending. On a local-files sink, prolonged failure can stop the drain
at `metadata_outbox_drain_timeout_s`, after which the sweeper probes for recovery.

During rollback, `metadata_read_source=files` serves file reads and applies
writes to the files before updating the registry. This makes a write visible to
the next file read.

## Tests, each with its mutation

The [outbox tests](../tests/unit/server/services/metadata_outbox/test_metadata_outbox.py)
describe the following regressions in their numbered test cases.

| Case | Regression the test detects |
| --- | --- |
| 1 | A registry change never reaches the delegated writer. |
| 2 | A failed replay drops the queued work. |
| 3 | Reads continue to use the registry after switching to files. |
| 4 | Writes enqueue a replay with dual-write disabled. |
| 5 | A replay request commits outside the registry transaction. |
| 6 | An earlier failed replay can overwrite the latest state. |
| 7 | Concurrent sweepers can replay the same claimed key. |
| 8 | A write in files mode defers the file update to the outbox. |
| 9 | A local-files drain attempts to use the delegated sink. |
| 10 | A drain exceeds its time bound or omits pending keys from its log. |
| 11 | A drain override drops the wrong rows, omits their keys, or keeps running. |
