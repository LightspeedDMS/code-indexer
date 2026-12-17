---
name: feedback_gate_failures_judged_against_staging
description: Gate-lane failures are judged against what staging runs; fix only regressions the change would bring to staging
metadata:
  node_type: memory
  type: feedback
  originSessionId: bbb39839-1b0a-4754-a7bf-a5bef8933e57
  modified: 2026-12-16T20:11:09.712Z
---

Every full-gate run is also a quality pass for the release. A failure the change (or a merge it carries, e.g. merged external contributions) introduces relative to the code staging runs MUST be fixed before release. A failure that already exists on the staging code is pre-existing: note it and move on, no fix required.

**Why:** the owner ships to staging then production; only "would this break staging/production" matters for the release, and chasing pre-existing host or suite failures stalls the work.

**How to apply:** before classifying a lane failure as "base-identical", confirm the base equals the staging branch (`git fetch origin staging; git rev-list --count origin/staging..<base>` = 0). If development is ahead of staging, compare against a `git archive origin/staging` export instead, so a regression already merged to development (not yet on staging) is caught and fixed. Related: [[feedback_zero_failures_no_excuses]], [[project_test_gates_flake_under_load]].
