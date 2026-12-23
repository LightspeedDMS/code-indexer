# Auto-Updater and Pace-Maker Invariants

Rules for the per-node auto-updater and the pace-maker guard. Operator view of the deployment steps, restart
requests and pace-maker modes: [Auto-Update](../../server/auto-update.md). Index of all invariant groups:
[README](README.md).

## Idempotent deployment

- Any bootstrap change (systemd unit, environment, PATH, file locations, mounts, service wiring) must be automated in
  both the installer (`scripts/install-cidx-server.sh`, `src/code_indexer/server/auto_update/templates/`) and an
  idempotent self-heal step in `DeploymentExecutor` (`src/code_indexer/server/auto_update/deployment_executor.py`).
  Nothing re-renders an already-deployed unit otherwise, so an installer-only fix leaves running nodes broken.
- The auto-updater runs the code installed when its process started. A deploy-time fix therefore takes effect on the
  deploy after the one that installs it.
- Examples of self-heal steps: `_ensure_cow_storage_mount_options` (NFSv3 `nolock` fstab entry),
  `_ensure_activated_repos_symlink_for_cow_daemon` (creates
  `~/.cidx-server/data/activated-repos -> {cow_daemon.mount_point}/activated-repos`; leaves an existing real directory
  with data untouched and logs the manual command), `_ensure_malloc_arena_max` (adds or removes
  `Environment=MALLOC_ARENA_MAX=2` according to the bootstrap flag).

## Python runtime

- Each tick reads the effective systemd units, including drop-ins. Bare `ExecStart` resolution uses
  `ExecSearchPath=` or the compiled systemd default.
- The installer and updater share Python 3.11 provisioning. They verify the venv as its service account before
  unit publication. A failed heal is recorded separately from deployment status. The release gate still runs
  when a deploy is due, and provisioning retries at most once an hour after failure.
- The heal reads `EnvironmentFile=` content only to learn whether it assigns `PATH`, by the comment rules of old and new
  systemd, at the three points that rely on the unit's `PATH`. File content never reaches a log or an error, because these files hold
  credentials. An unreadable file must not block an ordinary deploy.
- Runtime verification counts tokens with both embedded tokenizers on seeded files, so an incompatible `tokenizers`
  release fails the provisioning. Provisioning installs with the checkout's constraints and never without them.
- Every deployment install, and its `--break-system-packages` probe, runs as the owner of the environment's package
  directory (`python_runtime.package_owner`). An undetermined owner is an error. Pip runs as root on another account's
  answer only after the updater has confirmed that root owns the package and interpreter directories. The hnswlib fork
  is built in a temporary copy, never in the checkout. A permission failure delays the failed-deploy
  retry by an hour and never delays restart requests, forced redeploys or new commits.
- `python_bridge.py` moves a host in one step by calling the updater's own heal
  (`DeploymentExecutor.prepare_python_runtime`). Its first stage uses only the standard library, and its heal requires
  a deployment lock it really holds, while the timer's own runs proceed without one when it cannot be created.
- A venv that a unit on a supported Python runs from is only verified (`python_runtime.runs_from_venv`). Once the unit
  commit marker exists, the publication is a success whatever the commit call returned.
- The updater exports the exact fetched commit. Each unit account uses its own interpreter's pip in a
  private temporary directory. An admission failure leaves HEAD and the installed environments intact.
- The running updater's major and minor Python version must match its configured interpreter. Before a new
  commit is published, a running server on a different major or minor version restarts on the current checkout
  and publication waits for a later tick. The installer applies the same check
  (`python_runtime.running_version` / `stale_running_version`) before its fast-forward: it restarts the server
  on the current checkout and stops, so it never publishes past a stale server process.
- After admission, Git fast-forwards to the exact fetched commit and the normal deployment handles dependency
  installation, smoke checks and restarts.
- The installer runs `python_runtime.py` from the outgoing checkout, copied before fetching. That file stays
  parseable by Python 3.9 and uses only the standard library.
- The unit worker stages and publishes or restores only the two managed units and their backups. A durable
  commit marker follows daemon reload and verification so interrupted cleanup preserves the verified units.
- Server children resolve bare `cidx` on the server's PATH. The updater switches a below-floor CLI to the
  supported server runtime. A separate supported CLI is synced independently, and a shared environment
  receives only the server build and install steps.

## Dependency pins

- Every server install path passes `-c constraints/server-py311.txt`: `release_install.constraint_args` supplies it to
  the deployment, the installer and the Python runtime heal, and the `Dockerfile` names the file. A new install path
  must do the same, or its environment gets versions no gate has run. The one exception is the build tool `pybind11`,
  installed unpinned when the hnswlib fork is rebuilt.
- Exact versions live only in that file. `pyproject.toml` keeps ranges, because the CLI installs into arbitrary
  environments.
- Every pin carries the marker `python_version == "3.11"`, so one unconditional `-c` is correct on every interpreter.
  Servers on 3.10 or 3.12 install unpinned.
- A new third-party requirement needs a pin in the same change
  (`tests/unit/server/auto_update/test_server_constraints.py`). Procedure:
  [Regenerating the constraints file](../../server/auto-update.md#regenerating-the-constraints-file).

## Launch settings

- `host`, `port`, `workers` and `log_level` are runtime settings in the database, not bootstrap keys.
  `ConfigService.materialize_launch_config()` writes them to `~/.cidx-server/launch.json`; the auto-updater's
  `_ensure_launch_config()` validates them and rewrites `--host`/`--port`/`--workers` in the live `ExecStart` with a
  token-bounded regular expression (so `--workers 1` is never confused with `--workers 10`), restarts the server and
  records what it applied in `applied_launch.json`.
- Consumers that need the worker count the running process was started with read the applied value
  (`server/services/applied_worker_count.py`: live `ExecStart --workers`, then `applied_launch.json`, then 1), not the
  saved target.

## Deployment lock

- `deployment_lock.get_default_lock_path()` is the only source of the lock path:
  `{CIDX_DATA_DIR or ~/.cidx-server}/cidx-auto-update.lock`. Never under `/tmp`: systemd `PrivateTmp=yes` isolates
  `/tmp` per unit.
- Creating the lock file is fail-soft: an `OSError` logs `GIT-GENERAL-003` and the deploy proceeds. A lock failure
  must never make a node permanently un-updatable. A live lock held by a running process still blocks.

## Pace-maker guard

- The auto-updater installs or updates pace-maker (`_ensure_pace_maker_installed`). A fresh install leaves its master
  switch off; updates never touch its configuration.
- Configuration is split: `pace_maker_clone_path` is a bootstrap key; `pace_maker_mode` is a runtime setting
  (default `"disabled"`).
- `enforce_pace_maker_config()` (`src/code_indexer/server/services/pace_maker_guard.py`) is three-way: `disabled`
  never touches pace-maker, `on` enforces pacing-only mode, `off` turns the master switch off.
- It is called from `ClaudeInvoker.invoke()` and `ResearchAssistantService._run_claude_background()`, not from the
  Codex invoker. Failures are logged and never raised.
