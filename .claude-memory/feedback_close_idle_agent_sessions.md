---
name: feedback_close_idle_agent_sessions
description: Close idle Claude/Codex agent sessions and their Herdr panes as soon as they have delivered and will not be reused
metadata:
  node_type: memory
  type: feedback
  originSessionId: b1f8a130-cfc7-4731-8674-dc0c395c871f
  modified: 2026-12-04T05:06:34.943Z
---

When a delegated agent (Herdr pane running claude/codex, or a background subagent) has delivered its result and there is no concrete plan to reuse its context, exit the session and close the pane right away. Keep the workspace tight: only agents that are working or about to be reused stay open.

**Why:** the owner watches the Herdr layout; idle sessions clutter it and keep consuming resources.

**How to apply:** after reading an agent's verdict/report, `/exit` (claude) or `/quit` (codex) in the pane, confirm the shell prompt, then `herdr pane close <id>` for panes this session created. Never close panes or agents another session owns (other names in `herdr agent list`). Start a fresh session for a new task instead of reusing a finished one, so context does not leak between tasks. Related: [[feedback_bound_every_agent_run]].
