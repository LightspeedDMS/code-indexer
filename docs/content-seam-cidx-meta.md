# cidx-meta content and dependency-map reads

With a local content backend, dependency-map readers open the
`dependency-map/` directory under the served catalog. With delegated content,
the served snapshot holds index state. The
[catalog path policy](../src/code_indexer/server/services/cidx_meta_access/path_policy.py)
resolves that snapshot to the catalog's base clone before asking the
[pod-local mirror](../src/code_indexer/server/services/cidx_meta_read_mirror.py)
for its read directory.

The mirror synchronizes on access, subject to a five-second freshness window.
It uses the manifest's blob hashes to fetch changed files and removes files that
disappear from the manifest. It mirrors the dependency map plus top-level
Markdown and JSON files. A shared write in the same process updates the mirror
or marks it for another sync if the local update fails. A failed sync raises
an error so a dependency-map projection cannot mistake a failed read for an
empty map.

The mirror supplies content to the readers. The caller's catalog visibility
rules still apply above the seam. See
[authorization projection](architecture/seams.md#authorization-projection-above-the-seam).
