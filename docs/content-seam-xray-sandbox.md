# X-Ray repository reads with delegated content

## Phase 1

For a golden snapshot served by the delegated content backend, X-Ray's Python
repository reads use the golden repository's base clone and filename candidates
come from its manifest. A pod-local `local://` repository, such as a local trace
folder, uses the local content source and reads from the snapshot on the pod.
The shared `local://` cidx-meta repository uses the delegated path when configured.
Content matching selects its backend independently through `ripgrep_backend`
and runs locally for pod-local repositories.

With delegated content, the graph candidate walk uses the content source,
and AST debug fetches source in batches for reparsing.
[Graph candidate walk](../packages/features/cidx-xray/src/cidx_xray/server/mcp/xray_graph/_candidates.py)

The AST dump tool checks the requested path and size. On the delegated path
it describes and fetches one file through the content source and refuses
symlinks.
[AST dump implementation](../packages/features/cidx-xray/src/cidx_xray/server/mcp/xray/_dump_ast.py)

The [read parity tests](../tests/unit/xray/test_xray_reads_through_content_seam.py)
compare local and delegated reads while blocking Python access to repository
paths on the delegated pod. The manifest reports symlinks without following
them. These tests mock X-Ray CLI execution to isolate Python-side reads.

See the [evaluator architecture](architecture/xray/architecture.md) for execution
and the [sandbox boundary](architecture/xray/sandbox.md) for validation.
