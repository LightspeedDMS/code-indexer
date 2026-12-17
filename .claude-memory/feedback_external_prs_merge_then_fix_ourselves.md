---
name: feedback_external_prs_merge_then_fix_ourselves
description: "External/public PRs are merged into the private repo and fixed by us in follow-up commits, never sent back to the author"
metadata:
  node_type: memory
  type: feedback
  originSessionId: b1f8a130-cfc7-4731-8674-dc0c395c871f
  modified: 2026-12-04T05:01:05.853Z
---

For pull requests from outside contributors (opened on the public repo), a reviewer REJECT means "not mergeable as-is", not "send it back". Merge the contributor's commits into the private integration branch and add our own fix commits on top; track open P1/P2 findings on a fix-before-ship list. Do not comment on the PR asking the author to fix and then wait.

**Why:** the owner prefers this to the comment-wait-recheck cycle; we integrate into the private repo first and publish later, so fixes can land before anything ships.

**How to apply:** each PR keeps its own `--no-ff` merge commit (attribution, security-commit isolation); fixes go in separate commits after it; P1/P2 findings block the public release and the full regression run, not the integration merge (see [[feedback_review_findings_fix_p1_p2_tolerate_p3_p4]]). Nothing goes to the public remote until the owner calls for the package release.
