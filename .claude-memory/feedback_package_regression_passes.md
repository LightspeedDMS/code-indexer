---
name: feedback-package-regression-passes
description: "Owner wants regression lanes run ONCE per package of related items, never between items; parallel workers share one end-of-package gate"
metadata:
  node_type: memory
  type: feedback
  originSessionId: b3b9500d-8b6e-4ab9-ab42-1cf8252f8d39
  modified: 2026-12-23T15:07:13.619Z
---

When several related items ship together (a "package"), run the full regression lanes (fast-, server-fast-, slow-automation, lint, e2e when required) ONCE for the whole package, after every part's review has approved -- never per item and never between items. Workers use targeted tests only while iterating; one designated integrator runs the package gate and fixes what breaks.

**Why:** the owner (2026-12-23, release-forward package 2449-2454) asked to shorten the cycle: "don't run regressions between items, make it efficient, as one package", then "remember to package up regression passes". Each lane set costs ~45 min of host time and blocks other work.

**How to apply:** in every multi-item or multi-worker brief, name one package integrator who runs the gates once at the end; other workers commit locally after review with lanes deferred to that gate. Pairs with CLAUDE.md "Gate Timing -- Full Gates Only After Approval" and [[feedback-no-gates-while-worker-edits]].
