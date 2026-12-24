# Auto-Update

Every CIDX Server node keeps itself current with a separate systemd service that pulls the tracked git branch,
reinstalls, re-applies the node's bootstrap provisioning, and restarts `cidx-server`. The application server never
pulls, builds or restarts itself; it only writes a restart request that the auto-updater executes.

This guide is for operators. Code: `src/code_indexer/server/auto_update/` (`run_once.py`, `service.py`,
`change_detector.py`, `deployment_lock.py`, `deployment_executor.py`, `templates/`).

## Units

Two units are installed into `/etc/systemd/system/` from `src/code_indexer/server/auto_update/templates/`:

`cidx-auto-update.service`:

```ini
[Service]
Type=oneshot
User={USER}
Environment="PATH={HOME}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"
Environment="CIDX_SERVER_REPO_PATH={REPO_PATH}"
Environment="CIDX_AUTO_UPDATE_BRANCH={BRANCH}"
ExecStart={PYTHON} -m code_indexer.server.auto_update.run_once
PrivateTmp=yes
```

The CLI uses the effective `cidx-server` unit's interpreter, service account and that account's home. It probes
the interpreter as that account before writing the units. The installer renders both services with its selected
interpreter. Deployment step 6 aligns existing units that share a service account. See [Python runtime](#python-runtime).

`cidx-auto-update.timer`: `OnBootSec=60`, `OnUnitActiveSec=60`. One run of the service is one polling iteration;
the timer starts the next one 60 seconds after the previous run.

| Variable | Meaning | When unset |
|----------|---------|------------|
| `CIDX_SERVER_REPO_PATH` | The repository checkout the server runs from | `/opt/code-indexer-repo` |
| `CIDX_AUTO_UPDATE_BRANCH` | Branch to track | `master` |
| `CIDX_DATA_DIR` | Server data directory (added by the auto-updater itself, see below) | `~/.cidx-server` of the user running the unit |

### Provisioning

- `scripts/install-cidx-server.sh` renders the service template (install user, home, checkout path,
  `--auto-update-branch` or `--branch`), copies the timer, and enables and starts the timer.
- On a node that has `cidx-server` but no auto-update units, run from inside the repository checkout (the command
  takes the checkout path from `git rev-parse --show-toplevel` in the current directory):

  ```bash
  cd ~/code-indexer
  cidx server install-auto-update --branch master
  ```

- `cidx server uninstall-auto-update` stops and disables the timer and removes both unit files.
- `cidx server auto-update-status` shows the timer state, the last run and the last deployment result.

Install a node with the branch its environment tracks. A node installed with the default branch tracks `master`.

## What one run does

Each timer tick begins with the [Python runtime check](#python-runtime). The tick continues after a heal
failure. `run_once.main()` evaluates these cases in order and handles the first that applies.

1. **Retry.** If `~/.cidx-server/auto-update-status.json` says `pending_restart` or `failed`, run a full deployment
   (below) and restart the server. A run that fails writes `failed` again, so a failing deployment is retried every
   timer interval until it succeeds. The exception is an install that pip was refused permission to write: the
   status file then carries `retry_after`, and this case is skipped for an hour (a redeploy marker that already exists
   still causes one more attempt first). The other cases still apply during
   that hour, so a restart request, a forced redeploy or a new commit is handled at once.
2. **Restart request.** If `~/.cidx-server/restart.signal` exists and is younger than 120 seconds, delete it, apply
   the target launch settings (see [Restart requests and launch settings](#restart-requests-and-launch-settings)),
   restart the server, and write `applied_launch.json`. An older signal is deleted without a restart.
3. **Forced redeploy.** If `~/.cidx-server/pending-redeploy` exists, run a full deployment and restart, then delete
   the marker.
4. **Change detection.** Run `git fetch origin <branch>` and compare `HEAD` with `origin/<branch>`. If they differ,
   take the deployment lock (`~/.cidx-server/cidx-auto-update.lock`; a second concurrent run skips), run a full
   deployment, and restart the server if it succeeded.

## Deployment steps

`DeploymentExecutor.execute()` runs these steps in order. A fatal error stops the deployment and records
`failed`. The runtime gate can restart the current checkout to complete a Python transition. Every other
step logs a WARNING or ERROR and the deployment continues.
Each self-heal step is idempotent: it checks the current state and changes it only when it differs, so it repairs
nodes provisioned by older installers.

When the bridge first deploys this release, it can import the new updater before the in-tree distributions
are installed. It records `pending_restart` and requests an updater restart. The fresh process picks up
that status (or an earlier `failed` status), retries through case 1 and installs the distributions in step 2.
The server app loads the installed packages when it uses their capabilities.

| # | Step (method) | What it ensures | Fatal |
|---|---------------|-----------------|-------|
| 0 | `TMPDIR` | Sets `TMPDIR` for all child processes (the unit runs with `PrivateTmp=yes`) | - |
| 1 | `git_pull()` | Fetch the exact commit, check it with each unit's pip, check the running interpreters, then fast-forward to the verified commit (see [Publishing a release](#publishing-a-release)) | yes |
| 1.1 | self-restart | If the fast-forward changed the auto-updater's own code, installs the release (see [Installing the release](#installing-the-release)) using the updater unit's Python, as the account that owns its environment (see [Which account runs pip](#which-account-runs-pip)), then import-tests the new `run_once` as the updater unit's account. On success it writes status `pending_restart` and the `pending-redeploy` marker, restarts `cidx-auto-update`, and returns. The next run (case 1) finishes the deployment on the new code. If the install or smoke import fails, the status becomes `failed` and nothing restarts. The same step also runs when the updater's own code did not change but its unit uses a different interpreter path from the server unit and that interpreter, probed as the updater unit's account, does not report the checkout's `code-indexer` version or runs in-repo package code that differs from the checkout (a node whose updater was never given the release, or was given a stale copy). When both units use the same interpreter this check is skipped, because step 2 installs the release into it. A failed updater install (DEPLOY-GENERAL-235, which includes a post-install check failure, DEPLOY-GENERAL-237), or a release that still differs after the install (DEPLOY-GENERAL-236), ends the run with status `failed` and no restart, so a broken install cannot restart the updater on every run. The next run retries the deployment (case 1) | - |
| 1.5 | `git_submodule_update()` | `third_party/hnswlib` submodule is initialized (falls back to a standalone clone under `/var/tmp/cidx-hnswlib`) | no |
| 1.6 | `_build_hnswlib_with_fallback()` | The custom hnswlib fork is built into the server's Python (skipped when the submodule commit equals the last built one) | yes |
| 1.7 | `_ensure_cli_hnswlib_capability()` | Verifies or repairs the custom fork in a separate Python environment used by bare `cidx` on the server's PATH (see [Custom hnswlib Build](hnswlib-custom-build.md)) | no |
| 1.8 | `_ensure_cli_dependencies_synced()` | Installs the release (see [Installing the release](#installing-the-release)) into that separate CLI environment. A failed install or post-install check (DEPLOY-GENERAL-237) is logged and the deploy continues. Step 2 handles a shared server and CLI environment | no |
| 2 | `pip_install()` | Installs the release (see [Installing the release](#installing-the-release)) using the server unit's Python, as the account that owns its environment. If the post-install check finds an in-repo package that differs from the checkout (DEPLOY-GENERAL-237), the deploy fails before any restart, so the server never restarts onto stale code. The installer uses the same install and check | yes |
| 3 | `_ensure_launch_config("DEPLOY")` | `cidx-server` `ExecStart` `--host/--port/--workers` match `applied_launch.json`; when that file is missing the live `ExecStart` is preserved | no |
| 4 | `_ensure_cidx_repo_root()` | `CIDX_REPO_ROOT` in the `cidx-server` unit | no |
| 5 | `_ensure_git_safe_directory()` | git `safe.directory` entry for the `cidx-server` unit's `WorkingDirectory` (the checkout), for the unit's `User=` | no |
| 5.5 | `_ensure_git_safe_directory_wildcard()` | `safe.directory = *` for the service user | no |
| 5.6 | `_ensure_safe_directory_entries_deduplicated()` | Duplicate `safe.directory` entries collapsed | no |
| 6 | `_ensure_auto_updater_uses_server_python()` | Align the updater with the server interpreter when both units use the same account | no |
| 6.5 | `_ensure_data_dir_env_var()` | `CIDX_DATA_DIR` in `cidx-auto-update`, so both units use the same signal and marker paths | no |
| 6.55 | `_ensure_auto_update_service_has_cli_path()` | `Environment="PATH=..."` in `cidx-auto-update` | no |
| 6.6 | `_ensure_malloc_arena_max()` | `MALLOC_ARENA_MAX=2` present in `cidx-server` when bootstrap `enable_malloc_arena_max` is true (default), removed when false | no |
| 6.61 | `_ensure_service_limits()` | `/etc/systemd/system/cidx-server.service.d/20-cidx-limits.conf` (`LimitNOFILE=65536:524288`, `LimitCORE=infinity`) and `/etc/systemd/coredump.conf.d/50-cidx-server.conf` (cores up to 16G stored whole, `MaxUse=20G`, `KeepFree=10G`) match the repository templates; `daemon-reload` after a unit drop-in change | no |
| 6.65 | `ensure_nodejs()` | A pinned Node.js LTS under `/opt/node`, and `/opt/node/bin` on the `cidx-server` `PATH` | no |
| 6.7 | `_ensure_codex_cli_installed()` | Codex CLI installed or updated through npm | no |
| 7 | `ensure_ripgrep()` | ripgrep installed (x86_64 Linux) | no |
| 7.1 | `ensure_scip_python()` | scip-python installed through npm | no |
| 8 | `_ensure_sudoers_restart()` | A sudoers rule in `/etc/sudoers.d/cidx-server` letting the service user restart `cidx-server` without a password | no |
| 9 | `_ensure_memory_overcommit()` | `vm.overcommit_memory=1`, persisted in `/etc/sysctl.d/99-cidx-memory.conf` | no |
| 10 | `_ensure_swap_file()` | A 4 GB `/swapfile` when no swap is active (best effort) | no |
| 11 | `_ensure_claude_cli_updated()` | An installed Claude CLI is at the latest version | no |
| 12 | `_ensure_pace_maker_installed()` | pace-maker cloned or pulled and installed (see [pace-maker](#pace-maker)) | no |
| 13 | `_ensure_claude_cli_installed()` | Claude CLI installed when absent from `PATH` | no |
| 14 | `_ensure_nfs_research_symlinks()` | Cluster nodes with an `ontap.mount_point`: `~/.claude` and `~/.cidx-server/research` are symlinks into that mount | no |
| 14.5 | `_ensure_activated_repos_symlink_for_cow_daemon()` | `clone_backend: cow-daemon`: `~/.cidx-server/data/activated-repos` is a symlink to `<cow_daemon.mount_point>/activated-repos` | no |
| 14.6 | `_ensure_daemon_storage_path()` | `clone_backend: cow-daemon`: `cow_daemon.daemon_storage_path` is filled in `config.json` when empty, from `CIDX_COW_DAEMON_STORAGE_PATH` or, on the daemon host, the `base_path` in `/etc/cow-storage-daemon/config.json` when the cidx-server user can read that file; never overwrites a set value | no |
| 14.7 | `_ensure_golden_repos_symlink_for_cow_daemon()` | `clone_backend: cow-daemon`: `~/.cidx-server/data/golden-repos` is a symlink to `<cow_daemon.mount_point>/golden-repos` | no |
| 14.8 | `_ensure_cow_storage_mount_options()` | `clone_backend: cow-daemon`: the `/etc/fstab` entry for `cow_daemon.mount_point` is type `nfs` with `vers=3,nolock`; after a rewrite it tries an unmount/mount cycle and leaves a busy mount alone | no |
| 14.9 | `_ensure_cow_daemon_user_in_service_group()` | On the CoW daemon host only: the daemon's OS user belongs to its `service_group` and the running daemon carries that group | no |
| 15 | `_ensure_systemd_claude_path()` | `~/.local/bin` on the `cidx-server` `PATH` | no |
| 16 | `_ensure_rust_toolchain()` | Rust toolchain installed, `/opt/rust/bin` on the `cidx-server` `PATH`, and the `xray-cli` binary built | yes |

Step 6.61 values live once, in `server/auto_update/templates/cidx-server-limits.conf` and
`cidx-server-coredump.conf`; the installer's `install_service_limits` copies the same files on fresh installs. The
drop-in name sorts after a hand-made `10-nofile.conf`, so the delivered values win over such an interim file
(which can then be deleted at leisure). The limits apply at the server restart that ends the deployment.
systemd-coredump reads the coredump drop-in at every crash, so it needs no reload; `MaxUse` and `KeepFree` are
cleanup targets (older cores are removed toward them after a core is stored), not hard caps.

The coredump drop-in only takes effect when `sysctl kernel.core_pattern` pipes to
`/usr/lib/systemd/systemd-coredump`; check that on each host.

Each server process writes `faulthandler-<pid>-<start ticks>.log` in the server logs directory:

- On a fatal signal (SIGSEGV, SIGBUS, SIGABRT, ...) faulthandler writes the Python stacks. It is the only code that
  runs in that context, and it shows at most 100 threads (newest first), so on a busy worker older threads,
  including the main thread, can be missing. The whole core (`coredumpctl list`, `coredumpctl dump <pid> -o core`)
  is the complete record. `py-spy dump --core core --native` (py-spy 0.4) reads Python stacks from a core; it is not
  yet verified on the servers' Python 3.9 (on a `gcore` core it failed with "failed to get python version"), so
  check it first, and fall back to `coredumpctl debug <pid>` with gdb and the python3 debuginfo (`py-bt`).
- `kill -USR1 <worker pid>` appends a `=== SIGUSR1 dump ... threads=N ===` section with every thread (no 100-thread
  cap), its name and its stack, without stopping the process. Signal only processes that own a
  `faulthandler-<pid>-*.log` file: any other process dies on SIGUSR1. With `--workers` > 1 the unit's MainPID is the
  uvicorn supervisor, which writes no dump; list its children with `pgrep -P "$(systemctl show -p MainPID --value
  cidx-server)"`, keep the PIDs that have a dump file, and `kill -USR1` each. With one worker,
  `systemctl kill --kill-whom=main -s USR1 cidx-server` is equivalent. WARNING: never run
  `systemctl kill -s USR1 cidx-server` without `--kill-whom=main`: the default signals the whole cgroup, and the
  server's `cidx index`, `rustc`/`xray-cli` and Claude/Codex CLI children die on SIGUSR1.

The symlink steps (14.5, 14.7) migrate an existing non-empty real directory by moving it aside to
`<dir>.legacy.bug<N>` before creating the symlink, and roll back if the symlink cannot be created. A symlink that
points elsewhere is re-pointed. The installer's `ensure_cow_symlink` performs the same steps on fresh installs; see
[CoW Storage Setup](cow-storage-setup.md).

The first deployment on a new host compiles hnswlib, installs Node.js and the Rust toolchain, and builds
`xray-cli`; it takes several minutes. Most systemd and sudo operations use a 120-second timeout with bounded retry
(`SYSTEMD_OP_TIMEOUT_SECONDS`), because that first deployment can keep the host busy enough to slow `systemctl`.
Several sudo calls run without a timeout, among them: the final `sudo systemctl restart cidx-server` in
`restart_server()`; the `sudo tee` unit-file writes and `sudo systemctl daemon-reload` calls of several unit
self-heals (launch settings, `CIDX_REPO_ROOT`, the `PATH` entries); and the `sudo mkdir` / `sudo chown` that prepare
`/opt/node` and `/opt/rust`. A host where sudo or systemd hangs can therefore hold a deployment indefinitely.

When the auto-updater queues its own restart in step 1.1, the next run finishes the deployment and restarts the
server. A successful server restart consumes the retried marker. A marker created during the retry remains for
the next tick.

## Python runtime

The preceding bridge release runs on Python 3.9. This release requires Python 3.10 through 3.12.
At the start of each tick, systemd reports the two units' effective `ExecStart`, including drop-ins. For a
bare command, resolution uses `ExecSearchPath=` when configured, otherwise `systemd-path search-binaries-default`.
`Environment=PATH` controls lookup of commands that the server launches, including bare `cidx`.

If either unit's interpreter is below 3.10, the updater uses the installer's Python provisioner.

1. Install the complete Python 3.11 package set. Rocky and RHEL use `python3.11` and `python3.11-devel`.
   Debian and Ubuntu use `python3.11`, `python3.11-venv` and `python3.11-dev`.
2. Build or reuse `~/.cidx-python/venv-3.11` under the affected unit's service account and install
   `<checkout>[cluster]`. That account imports the server app with temporary data, runs `cidx --version`,
   checks the interpreter version, and counts tokens with the Voyage and Cohere tokenizers on small seeded files,
   without network access. The updater also checks the custom hnswlib fork. The install uses the versions pinned in
   the checkout's constraints file; a checkout without that file is refused before anything is installed. A venv
   that a unit on a supported Python already runs from is only verified, never installed into or cleared.
3. Atomically replace the managed unit files and retain their backups through daemon reload and verification of
   the effective interpreter, account and server PATH. An interrupted unverified publication is restored. Once
   verification is recorded, any remaining backup cleanup can be retried. The next timer invocation starts on
   its configured interpreter.

The updater logs a heal failure with `DEPLOY-GENERAL-231` and records it in
`python-runtime-status.json` in the updater data directory. It still checks the runtimes and runs the normal
retry and polling logic each tick. After a failure it waits an hour before trying expensive provisioning again.
For an ExecStart drop-in override or an unsupported PATH override, the journal identifies the setting to review.

Units may use `EnvironmentFile=`. The heal reads each file, with the same privileges as the unit files, only to learn
whether it assigns `PATH`, because that would override the `PATH` the heal writes to the unit. If one does, the heal
stops and names the file: move `PATH` to `Environment=` in the unit, or delete it from the file. A file that cannot
be read, a pattern whose directory cannot be listed, or a missing file without the `-` prefix also stops the heal.
systemd changed how a comment line that ends in a backslash continues, so the heal stops if either reading assigns
`PATH`. The journal never shows a file's content.
Ordinary deployments do not read these files.

The updater also checks the `cidx` selected by the server's PATH. When an already-supported server still
launches a below-floor CLI, the updater verifies the CLI in the server's Python bin directory and prepends
that directory to the service PATH. The update schedules a redeploy so the running server picks up the new PATH.
This PATH update follows the same one-hour wait after a heal failure as provisioning.
A separate CLI on a supported interpreter keeps its hnswlib and dependency sync in steps 1.7 and 1.8. A CLI
sharing the server environment uses the server's build and install steps. For interactive use on a migrated
host, use the `cidx` in the server venv.

### Which account runs pip

Deployment installs run as the owner of the directory that holds the environment's packages: the venv's
site-packages, or for an install outside a venv the user site or system site-packages that contains
`code-indexer`. An updater that does not run as root uses `sudo` for a root-owned environment; a root updater installs
into it directly. Unless the unit's account is root itself, the interpreter's own directory must belong to root too. If the owner cannot be determined, the install fails with a message instead of guessing. Checks
that only read run as the unit's account.

The custom hnswlib fork is built by the same account in a temporary copy of only the files the build needs, so
anything an earlier build left in the checkout does not matter.

If pip is still refused permission, the updater logs an error with the environment, its owner, the account pip ran as
and the lines in which pip names the refusal (at most five, each in full), and waits an hour before retrying (see
[What one run does](#what-one-run-does)). Correct the ownership or permissions of the named environment, or of the path
in those lines. To retry sooner, create
`pending-redeploy` in the updater's data directory (`CIDX_DATA_DIR` of its unit, `~/.cidx-server` by default).

### Moving a host in one step

This command is for a host that is still on the Python 3.9 bridge release because its [heal](#python-runtime) does not
succeed. First read the `DEPLOY-GENERAL-231` message in the journal and correct its cause: the command runs the heal
of the new release, which needs the same units and accounts.

A host that never took the bridge release has no release gate, so its updater would deploy the new release on the old
interpreter. Stop its timer before the release reaches its branch, and start it again only after this command.

Before starting:

- The release must already be on the branch the updater tracks.
- Clone the release into a new directory, separate from the live checkout. The service accounts of both units must be
  able to read it; the command checks this first.
- `HOME` and `CIDX_DATA_DIR` of the updater need no setting: they default to its account's home and `~/.cidx-server`.
  An override belongs in `Environment=` of its unit. The command refuses one in an environment file.
- Install Python 3.11, then stop the timer with `sudo systemctl stop cidx-auto-update.timer` and let a running
  `cidx-auto-update.service` finish. The command refuses to continue while either is active.
- Run the command once at a time; two operators must not run it on the same host together.

```bash
sudo python3.11 <new checkout>/src/code_indexer/server/auto_update/python_bridge.py
```

The command builds the Python 3.11 runtime of the updater's account from the new checkout, then runs the heal described
above with it, as that account, with the updater's data directory and under the deployment lock. If both services
already run a supported Python it says so and changes nothing.

On a failure it exits non-zero and names what failed. The running server is not restarted. A failure before the heal
leaves both units as they were. After a failed heal the message states which interpreter each unit is set to, and
whether a unit change is unfinished; the next run of the command or of the updater completes or undoes that change.
Correct the cause and run the command again: it does not wait for the updater's hourly retry. The timer stays stopped
until you start it.

On success, run `sudo systemctl start cidx-auto-update.timer`. The command does not restart the server. The next tick
moves it to the new interpreter, possibly only restarting it on the current checkout first
(`DEPLOY-GENERAL-234`); a later tick then deploys the release. The new runtime uses the new checkout until that
deployment reinstalls it from the live one, so keep the new checkout until the deployment has succeeded.

### Publishing a release

The updater fetches the branch and exports the exact fetched commit with `git archive`. Each unit account
runs its interpreter's `python -m pip wheel --no-deps` on a private temporary copy. Pip evaluates the
project's package metadata, including `Requires-Python`. When both units use the same account and
interpreter, they share one check. A pip error refuses the release with `DEPLOY-GENERAL-232`. The checkout
and installed Python environments stay on the current release.

The process running the timer must match the updater unit's Python major and minor version. Before publishing
a new commit, the updater and the installer alike probe `/proc/<MainPID>/exe` as the server account when
systemd reports a main PID, through the same check in `python_runtime.py`. When the running server's major or
minor version differs from its unit, neither publishes. The updater restarts the server on the current
checkout and defers publication to a later tick (`DEPLOY-GENERAL-234`). The installer runs
`sudo systemctl restart cidx-server` on the current checkout and stops; run it again once the server is up.

After admission, Git fast-forwards to the fetched commit and the normal deployment steps handle the dependency
install, smoke check, and restarts. The integration release's updater entry point imports independently of the
new in-tree packages, and its executor installs them as described in
[Installing the release](#installing-the-release).

### Installing the release

Every install of the project, by the updater (steps 1.1, 1.8 and 2) and by the installer, runs the arguments
`src/code_indexer/server/auto_update/release_install.py` builds from the checkout's `pyproject.toml`:
`pip install -c <checkout>/constraints/server-py311.txt -e '.[cluster]'` followed by the directory of every in-repo package the root project depends on
by path, in `[project] dependencies` or in the installed `cluster` extra (`packages/cidx-sdk`, the backends and
the feature add-ons). It reads `pyproject.toml` with a small TOML subset (Python 3.9 has no `tomllib`). If
`[project]` writes its optional dependencies in another form (a dotted `optional-dependencies.*` key, an inline
table, or a table header with quoted names or spaces around the dot), the install fails with an error and never skips a package.

The directories are named on purpose. The root project references each in-repo package as
`name @ {root:uri}/packages/...`, and pip 26.1 and earlier (26.2 is the first version that rebuilds it)
installs such a reference from the wheel it cached for that URL at an earlier deploy when the package version
is unchanged, so changed code never reached the server.
Pip builds a directory named on the command line from source. Third-party packages keep using pip's cache.

After the install, the same file runs `verify` in the target interpreter, under the unit's account. For every
in-repo package it compares each installed file with the checkout byte for byte (an editable install must point
at the checkout directory) and reports a module that exists in the checkout but was not installed. A mismatch is
logged as `DEPLOY-GENERAL-237` and the install counts as failed.

A node that was deployed with stale package copies heals on its next deployment: step 2 rebuilds every in-repo
package from the checkout, and step 1.1 treats an updater interpreter with stale package code like one lacking
the release. No manual step is needed.

#### Pinned third-party versions

`constraints/server-py311.txt` names the exact version of every third-party package of a server environment, as
validated for the release. `pyproject.toml` keeps version ranges, because the `cidx` CLI installs into arbitrary
environments. Every server install applies the file with pip's `-c`: the installs above, the
[Python runtime](#python-runtime) heal and the `Dockerfile`. The CI `test` job applies it too, so its Python 3.11 leg
runs the smoke tests on the server versions (this file does not pin the `dev` tools). A later upstream release
therefore does not change what an install of an existing release gets. The file does not pin `code-indexer` and the in-repo `cidx-*` packages
(installed from the checkout), `hnswlib` (installed from the git commit pinned in `pyproject.toml`), `pip`,
`setuptools` or `pybind11` (the build tool step 1.6 installs when it rebuilds hnswlib).

**The pins apply to the supported Python 3.11 runtime only.** Each one carries the marker
`python_version == "3.11"`, and pip skips a constraint whose marker does not match. A server on Python 3.10 or 3.12
installs unpinned, with no message: a new environment gets the newest versions the ranges in `pyproject.toml` allow
on that day, and an existing one keeps each installed version that is still in range.

An environment whose versions drifted returns to the pinned ones at its next install with the file, because pip
replaces an installed version that does not satisfy a constraint. For the server and a separate CLI environment that
is the next deployment. If the file is missing, pip fails and so does the install.

An updater with its own Python environment is different: step 1.1 installs into it only when the updater's code
changed, or when its installed release or in-repo packages differ from the checkout. Drifted third-party versions
alone do not trigger that install, so such an environment converges at the next deployment of a new version. A forced
redeploy of the same version does not converge it.

The first deployment that brings the file is started by the previous release's updater code, so step 1.1 installs into
a separate updater environment without the pins; the next new version applies them. The server and a separate CLI
environment converge in the first deployment, which the restarted updater finishes on the new code.

#### Regenerating the constraints file

Update the file on `development` in the same change as the dependency. To move one package, edit its pin and go to
step 3. To refresh every version, start at step 1. Run the commands with bash in a clean checkout.

1. Install the release without constraints into a fresh Python 3.11 environment:

   ```bash
   helper=src/code_indexer/server/auto_update/release_install.py
   python3.11 -m venv ~/.tmp/cidx-pins
   ~/.tmp/cidx-pins/bin/python -m pip install -e '.[cluster]' \
     $(python3 $helper pip-args --repo . | grep '^packages/')
   ~/.tmp/cidx-pins/bin/python -m pip check
   ```

2. Print the pins with their marker, and replace the pin lines of `constraints/server-py311.txt` with them. Keep the
   header:

   ```bash
   ~/.tmp/cidx-pins/bin/python -m pip freeze | grep -E '^[A-Za-z0-9._-]+==' \
     | sed 's/$/; python_version == "3.11"/'
   ```

3. Install with the constraints into a second fresh environment, and compare the result with the file. The comparison
   must print nothing. A line that starts with `>` is an installed package without that pin, usually a new transitive
   dependency: add it. A line that starts with `<` is a pin nothing installs: remove it.

   ```bash
   helper=src/code_indexer/server/auto_update/release_install.py
   python3.11 -m venv ~/.tmp/cidx-pins-check
   ~/.tmp/cidx-pins-check/bin/python -m pip install $(python3 $helper pip-args --repo .)
   ~/.tmp/cidx-pins-check/bin/python -m pip check
   diff <(grep -v '^#' constraints/server-py311.txt | sort) \
     <(~/.tmp/cidx-pins-check/bin/python -m pip freeze | grep -E '^[A-Za-z0-9._-]+==' \
       | sed 's/$/; python_version == "3.11"/' | sort)
   ```

4. Run `tests/unit/server/auto_update/test_server_constraints.py`. It fails when a requirement declared by the root
   project, its `cluster` extra or an in-repo package has no pin, or a pin outside its range. It does not see
   transitive dependencies; step 3 does.
5. Run the test gates and validate the release on staging. Only then does the change reach production. When the
   CI `test` job runs, it installs with the file and runs `pip check`; it does not make the comparison of step 3.

### Verify the bridge on each node

The pre-bridge updater loads its own code before it deploys the bridge. The next tick running bridge code can
heal the runtimes. Every node must take the bridge release before the release that raises the Python floor:
a pre-bridge updater has no gate, so a node that skips the bridge fast-forwards to the higher-floor release on
its old interpreter and its server fails to start. Publish the bridge first and keep it the branch tip until
both checks below pass on every node.

- Query authenticated `GET /api/system/health` directly on each node and check `system.python_version`.
- Check `systemctl show --property=ExecStart cidx-auto-update.service` for the timer's configured Python,
  and confirm a successful tick in its journal.

When the installer updates an existing checkout, it requires the requested branch to be checked out and runs
the configured live units' pip checks and, for a new commit, the running-server check against an export before
fast-forwarding. Before fetching, it copies
`python_runtime.py` from the outgoing checkout to a private temporary file. It runs that copy for both the check
and the later interpreter selection, so a release that no longer ships the helper can still be checked. A
checkout without the helper predates the bridge, so the installer refuses it: let the auto-updater install the
bridge release first.

## Restart and drain

After a successful deployment, and for every restart request, `restart_server()`:

1. Mints a short-lived admin JWT from the server's own signing secret (`~/.cidx-server/.jwt_secret` in standalone
   mode, the `cluster_secrets` table in cluster mode) and calls `POST /api/admin/maintenance/enter` on the server
   URL taken from `applied_launch.json` or the live `ExecStart`.
2. Polls `GET /api/admin/maintenance/drain-status` every 10 seconds until it reports `drained: true`, for at most
   the server's recommended drain timeout (`GET /api/admin/maintenance/drain-timeout`: 1.5 x
   `resource_config.git_refresh_timeout`, 5400 seconds with the 3600-second default; 7200 seconds when the endpoint
   cannot be reached). It stops waiting after three consecutive connection errors (the server is already down).
   On timeout it logs each running job at WARNING and continues.
3. Runs `sudo systemctl restart cidx-server`.

Maintenance mode is held in the memory of the server process, so the restart clears it.

Limitation in the current code: drain status counts running and queued jobs only from job trackers registered
with the maintenance service (`MaintenanceState.register_job_tracker`), and no production code registers one. The
drain step therefore reports `drained: true` at once, and jobs still running when the restart happens are
interrupted. They are marked `interrupted` when the server starts again (they do not count as failures in
`/health`). Resubmit them, or schedule deployments when no long job is running. See
[Maintenance and Jobs](maintenance-and-jobs.md).

## Restart requests and launch settings

`host`, `port`, `workers` and `log_level` are runtime settings (Web UI, Configuration, Server section). Changing
them does not restart anything. The values reach the running process this way:

- The Web UI restart action (`POST /admin/restart`, elevation required) writes `~/.cidx-server/launch.json` with
  the target values and, under systemd, writes `~/.cidx-server/restart.signal`. In cluster mode it instead
  advances a shared restart generation; each node's server sees the generation ahead of its
  `applied_launch.json`, writes `launch.json` and its own `restart.signal`.
- The next auto-update run (case 2 above) rewrites the `cidx-server` `ExecStart` flags from `launch.json`
  (`_ensure_launch_config("APPLY")`), restarts the server, and records the applied values and generation in
  `applied_launch.json`. If the values fail validation the restart is skipped.
- A normal code deployment uses `applied_launch.json` (step 3), so it never applies a saved but not yet requested
  change.

A server whose requested generation stays ahead of the applied one logs, after about ten consecutive 30-second
polls, a WARNING ending in `check cidx-auto-update service status`. That message means the auto-update timer is
missing or stopped on that node.

## pace-maker

pace-maker throttles Claude CLI usage. Installation and enforcement are separate:

- **Installation (bootstrap).** The installer and step 12 clone `claude-pace-maker` into the service user's home
  (`~/claude-pace-maker`), or pull it if present, and run its `install.sh` with `NONINTERACTIVE=1`. On a fresh
  clone they run `pace-maker off`, so a new node starts with the master switch off. Updates never change
  pace-maker's own configuration. Both record the checkout path as the bootstrap key `pace_maker_clone_path` in
  `config.json`. Any failure is logged and the deployment continues.
- **Enforcement (runtime).** The runtime setting `pace_maker_mode` (Web UI configuration, default `disabled`) is
  checked before every Claude CLI invocation by `ClaudeInvoker.invoke()` and by Research Assistant background runs
  (`enforce_pace_maker_config()` in `src/code_indexer/server/services/pace_maker_guard.py`). Codex invocations are
  not guarded.

| `pace_maker_mode` | Behaviour before each Claude CLI call |
|-------------------|---------------------------------------|
| `disabled` | Never touches pace-maker |
| `on` | Ensures pacing-only mode: master on, 5-hour and weekly limits on; tempo, intent validation, TDD, reminders, Langfuse, memory localization and danger-bash off. Corrects drift and logs a WARNING |
| `off` | Turns the master switch off if pace-maker reports itself active |

The guard never raises and does nothing when the `pace-maker` command is not on `PATH`.

## Operator rules

Do:

- Keep `cidx-auto-update.timer` enabled on every node. Without it the node never updates, Web UI restarts and
  launch-setting changes never apply.
- Install each node with the branch its environment tracks (`--branch`, `--auto-update-branch`, or
  `cidx server install-auto-update --branch`), and keep the checkout on that branch.
- Change bootstrap keys in `config.json` and restart promptly; change everything else in the Web UI. Every Web UI
  settings save rewrites `config.json` from the bootstrap values the running process loaded at its start, so do
  not save settings between editing `config.json` and the restart.
- Watch a deployment with `journalctl -u cidx-auto-update -f`.

Do not:

- Commit or leave uncommitted changes in the server checkout. Keep it eligible for a fast-forward to the verified commit.
- Edit the `ExecStart` flags, managed `Environment=` lines or `MALLOC_ARENA_MAX` of `cidx-server` by hand, or edit
  `launch.json`/`applied_launch.json`; the next run rewrites them.
- Rely on the drain step to protect long-running jobs (see [Restart and drain](#restart-and-drain)).
- Restart `cidx-server` with anything other than systemd.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Node never advances to the new version | `systemctl list-timers cidx-auto-update.timer`; `systemctl show cidx-auto-update.service -p Environment` for the tracked branch |
| Same deployment repeats every minute | `~/.cidx-server/auto-update-status.json` says `failed`; the journal shows the failing step and its `DEPLOY-GENERAL-*` code |
| Failed deployment is not retried | `auto-update-status.json` has `retry_after`: pip was refused permission. See [Which account runs pip](#which-account-runs-pip) |
| `Could not obtain auth token for maintenance mode` | The JWT secret is not readable by the unit's user, or (cluster) `postgres_dsn` is missing; the restart still happens |
| `cannot resolve cidx-server URL` | Neither `applied_launch.json` nor a `cidx-server` unit with `--host/--port` exists; re-run the installer |
| Web UI restart does nothing | The timer is not running, or the signal aged past 120 seconds before a run picked it up |
| `DEPLOY-GENERAL-231` | Read the journal for the failed provisioning, verification or unit operation, or for an environment file that sets `PATH`. Check `python-runtime-status.json` for the last heal result. |
| `DEPLOY-GENERAL-232` | The checkout stayed at its current revision. Read the Git, pip or interpreter error in the journal. |
| `DEPLOY-GENERAL-234` | The running server needs to restart on the current checkout before a new commit can be published. |
| `DEPLOY-GENERAL-237` | An in-repo package installed in the named interpreter differs from the checkout; the message lists the files. See [Installing the release](#installing-the-release). |

Confirm the applied version with authenticated `GET /health` and its `version` field. Authenticated
`GET /api/system/health` reports the server interpreter in `system.python_version`. The server environment's
`cidx --version` prints its installed CLI version.
