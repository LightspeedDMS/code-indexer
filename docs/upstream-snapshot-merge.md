# Upstream snapshot merge

Use the upstream revision corresponding to the previous snapshot as the three-way merge base. Verify that revision against the source history before merging the next snapshot.

Resolve changes against the intent of both sides. Run the seam guards and relevant tests on the result, then verify the runtime image and review the final diff before committing the new snapshot.

See [Verifying an upstream integration](upstream-merge-corrections.md).
