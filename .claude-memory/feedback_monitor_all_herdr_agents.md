---
name: feedback_monitor_all_herdr_agents
description: "In Herdr, the orchestrator monitors EVERY agent in its workspace (workers, helpers, question agents), not only the one it dispatched"
metadata:
  node_type: memory
  type: feedback
  originSessionId: 931ceac1-71da-43db-8e04-5107fcb24e58
  modified: 2026-12-15T17:14:28.176Z
---

When orchestrating from a Herdr pane, keep one monitor over every agent in the workspace (`herdr agent list`, filtered to the workspace, excluding your own pane) and surface each status change: blocked (a question waiting on the user), done/idle, gone, or a new agent. Pair it with the resource-guardian samples. Never watch only the worker you just dispatched.

**Why:** a question agent from a sibling worker sat blocked in the Questions tab while the orchestrator's monitor watched only its own worker; the owner had to notice it himself and said "you must monitor them".

**How to apply:** after the first dispatch of a session, arm a workspace-wide Monitor (30 s poll, emit only transitions, re-arm on expiry); when a question agent blocks, tell the owner what it asks and where, but never answer it for him. Related: [[feedback_active_monitoring_check_back]], [[feedback_close_idle_agent_sessions]].
