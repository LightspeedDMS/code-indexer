# Verifying an upstream integration

- Resolve changes against the previous upstream snapshot.
- Run the same lint, build, and test commands used in CI. Check their exit statuses and confirm that the required tests ran.
- Exercise the built runtime image using its normal entry point.
- Verify that regression tests fail when the invariant they cover is removed.
- Review the final diff and check that test fixtures and documentation use neutral sample data.

See [Upstream snapshot merge](upstream-snapshot-merge.md) and [X-Ray query-time toolchain](xray-query-time-toolchain.md).
