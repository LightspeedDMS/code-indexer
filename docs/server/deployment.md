# CIDX Server Deployment

This guide installs a single CIDX Server node (standalone mode, SQLite storage) on Linux with systemd. It covers
what the installer does, the files and units it creates, the bootstrap `config.json`, the first start, and the
seeded administrator account.

Related guides:

- Multi-node cluster (PostgreSQL, shared storage): [Cluster Setup](cluster-setup.md)
- Upgrading an installed node: [Upgrading](upgrading.md)
- The auto-updater the installer provisions: [Auto-Update](auto-update.md)
- Health endpoints, logs and metrics: [Observability](observability.md)

## Requirements

- Linux with systemd. The installer detects `dnf`, `yum` or `apt-get` (Rocky Linux, RHEL, Ubuntu).
- A regular user account with `sudo` rights. The installer refuses to run as root and calls `sudo` only for
  package installs, `/etc/systemd/system` writes and `systemctl`.
- Python 3.10 to 3.12 (`requires-python = ">=3.10,<3.13"` in `pyproject.toml`). On a host whose
  `python3` is older the installer installs `python3.11` with the package manager and runs
  the server from `~/.cidx-python/venv-3.11` (see [Auto-Update](auto-update.md#python-runtime)).
- A C/C++ compiler (`gcc`, `g++`): the custom hnswlib fork is compiled at install time. The installer installs it.
- Outbound HTTPS to:
  - your embedding provider (VoyageAI or Cohere);
  - GitHub: the repository, the hnswlib fork, pace-maker, and ripgrep release downloads;
  - the Python package index (`pip install`);
  - and, for the first auto-update deployment (see [Auto-Update](auto-update.md#deployment-steps)):
    `nodejs.org` (pinned Node.js tarball), `sh.rustup.rs` plus the Rust toolchain servers rustup downloads from
    and the crates registry used by `cargo` to build `xray-cli`, the npm registry (Claude CLI, Codex CLI,
    scip-python), and `claude.ai/install.sh` (Claude CLI installer). The Rust toolchain and `xray-cli` build step
    is fatal: without that access the deployment stops and the server is not restarted.

## Install

The installer is `scripts/install-cidx-server.sh` in this repository. It is idempotent: re-running it on an
installed node checks the fetched release with each service account's interpreter and pip, fast-forwards to the verified
commit and re-applies each step. See [Python runtime](auto-update.md#python-runtime).

Preview every action first. `--dry-run` prints the package installs, clone, pip commands, `config.json`, systemd
units and service restart without executing any of them:

```bash
bash scripts/install-cidx-server.sh --dry-run
```

Then install:

```bash
bash scripts/install-cidx-server.sh --branch master --port 8000 --voyage-key <voyage-api-key>
```

| Flag | Default | Meaning |
|------|---------|---------|
| `--branch` | `master` | Branch to clone and, unless `--auto-update-branch` is given, the branch the auto-updater tracks |
| `--port` | `8000` | Port written into the `cidx-server` unit's `ExecStart` and the initial `config.json` |
| `--voyage-key` | none | Written into the unit as `Environment="VOYAGE_API_KEY=..."` (optional, see [Embedding provider keys](#embedding-provider-keys)) |
| `--install-dir` | `~/code-indexer` | Where the repository is cloned |
| `--repo-url` | the public GitHub repository | Repository to clone |
| `--repo-token` | none | Token for a private repository, stored in `~/.git-credentials` (mode 600), never in the remote URL |
| `--auto-update-branch` | value of `--branch` | Branch the auto-updater tracks (`CIDX_AUTO_UPDATE_BRANCH`) |
| `--workers` | `1` | uvicorn worker count in `ExecStart` |
| `--dry-run` | off | Print what would happen, change nothing |

Cluster flags (`--node-id`, `--postgres-dsn`, `--clone-backend`, `--cow-daemon-*`, `--nfs-*`, `--cow-local-bind`)
are covered in [Cluster Setup](cluster-setup.md). Run `bash scripts/install-cidx-server.sh --help` for the full list.

### What the installer does (standalone)

In order, as printed by `--dry-run`:

1. Installs system packages: `git nfs-utils gcc gcc-c++ python3-pip python3-devel jq` (dnf/yum, after enabling
   EPEL and CRB) or `git nfs-common gcc g++ python3-pip python3-dev libpq-dev jq` (apt).
2. Clones the repository into `--install-dir`. For an existing clone on the requested branch, it exports the
   exact fetched commit and checks it with each service account's interpreter and pip before fast-forwarding.
   The check runs the runtime helper copied from the checkout before fetching; a checkout without it is refused.
   It initializes the `third_party/hnswlib` submodule.
3. Selects a compatible interpreter with pip or provisions the Python 3.11 venv. Installs the release exactly as the
   auto-updater does, with the same
   [pinned third-party versions](auto-update.md#pinned-third-party-versions)
   ([Installing the release](auto-update.md#installing-the-release)), then stops if an in-repo package differs
   from the checkout. PostgreSQL checks and the cluster summary use that Python too.
4. Creates `~/.cidx-server/data/golden-repos`, `~/.cidx-server/logs` and `~/.cidx-server/locks`, and writes a
   default `~/.cidx-server/config.json` only if none exists.
5. Clones and installs pace-maker into `~/claude-pace-maker`; on a fresh install it switches pace-maker's master
   switch off and records `pace_maker_clone_path` in `config.json` (see [Auto-Update](auto-update.md#pace-maker)).
6. Writes `/etc/systemd/system/cidx-server.service` and enables it.
7. Adds a `safe.directory = *` entry to the service user's global git config.
8. Installs `cidx-auto-update.service` and `cidx-auto-update.timer` from
   `src/code_indexer/server/auto_update/templates/` and starts the timer.
9. Restarts `cidx-server` and polls `GET http://localhost:<port>/docs` until it returns HTTP 200 (up to 30 seconds).

The installer opens a firewalld port only in cluster mode. On a standalone node open the port yourself if a
firewall is active:

```bash
sudo firewall-cmd --permanent --add-port=8000/tcp
sudo firewall-cmd --reload
```

## Installed layout

| Path | Contents |
|------|----------|
| `~/code-indexer/` | Repository checkout the server runs from (`WorkingDirectory`, `PYTHONPATH=<checkout>/src`) |
| `~/.cidx-server/config.json` | Bootstrap configuration (see below) |
| `~/.cidx-server/data/cidx_server.db` | Users, settings (runtime configuration row), jobs, golden-repo metadata |
| `~/.cidx-server/groups.db`, `oauth.db`, `refresh_tokens.db` | Groups and audit log, OAuth clients, refresh tokens (the SCIP dependency audit, formerly `scip_audit.db`, is a table of the server database since the `scip` feature's migration 1) |
| `~/.cidx-server/logs.db` | Application log database (see [Observability](observability.md)) |
| `~/.cidx-server/.jwt_secret` | JWT signing secret (standalone mode) |
| `~/.cidx-server/.token_encryption_key` | Key for stored git credentials, CI tokens and LLM lease state (created automatically, mode 0600; cluster nodes share a key in the database instead); back it up with the database |
| `~/.cidx-server/.encryption_key_salt` | Legacy; still needed to read credentials stored by older versions until the server has rewritten them; back it up with the database while it exists |
| `~/.cidx-server/data/golden-repos/` | Golden repository clones and their indexes |
| `~/.cidx-server/data/activated-repos/` | Per-user activated repositories |
| `~/.cidx-server/launch.json`, `applied_launch.json` | Target and applied host/port/workers (written by the server and the auto-updater) |
| `~/claude-pace-maker/` | pace-maker checkout |

The server data directory is `~/.cidx-server` unless the `CIDX_SERVER_DATA_DIR` environment variable is set.

## systemd units

`/etc/systemd/system/cidx-server.service`, as written by the installer (port 8000, one worker):

```ini
[Service]
Type=simple
User=<install user>
WorkingDirectory=<install dir>
Environment="PATH=<selected venv bin if applicable><home>/.cargo/bin:<home>/.local/bin:/usr/local/bin:/usr/bin:/usr/local/sbin:/usr/sbin"
Environment="PYTHONPATH=<install dir>/src"
Environment="CIDX_SERVER_MODE=1"
Environment="CIDX_ISSUER_URL=http://localhost:8000"
Environment="CIDX_REPO_ROOT=<install dir>"
Environment="CIDX_AUTO_UPDATE_BRANCH=master"
ExecStart=<absolute selected Python> -m uvicorn code_indexer.server.app:app --host 0.0.0.0 --port 8000 --log-level info --workers 1 --no-server-header
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=cidx-server
```

The installer puts the selected venv's `bin` directory followed by `:` at the start of PATH when it uses a venv.
The auto-update service starts with the same absolute interpreter. On subsequent ticks the updater checks both
effective units and the Python behind bare `cidx` on the server PATH.

`CIDX_ISSUER_URL` is the OAuth issuer the server advertises in its discovery documents
(`/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource`). If MCP or OAuth clients reach
the server through a public URL, set it to that URL, for example with a drop-in (`sudo systemctl edit cidx-server`):

```ini
[Service]
Environment="CIDX_ISSUER_URL=https://cidx.example.com"
```

The auto-updater manages parts of this unit on every deploy (the `--host`/`--port`/`--workers` flags of
`ExecStart`, `PATH` entries, `CIDX_REPO_ROOT`, `MALLOC_ARENA_MAX`); see [Auto-Update](auto-update.md). Do not edit
those by hand.

Service management:

```bash
sudo systemctl status cidx-server
sudo systemctl restart cidx-server
journalctl -u cidx-server -f
```

## Bootstrap configuration (config.json)

`~/.cidx-server/config.json` holds only the settings the server needs before its database is open. Everything else
is a runtime setting stored in the database and changed through the Web UI configuration screen (`/admin/config`).
The authoritative bootstrap list is `BOOTSTRAP_KEYS` in `src/code_indexer/server/services/config_service.py`:

| Key | Purpose |
|-----|---------|
| `server_dir` | Server data directory |
| `storage_mode` | `sqlite` (standalone, default) or `postgres` (cluster) |
| `postgres_dsn` | PostgreSQL connection string (cluster) |
| `cluster` | `node_id` (cluster node identity) and `sharding_enabled` |
| `clone_backend`, `cow_daemon`, `ontap`, `content_service` | Clone backend for versioned snapshots and activations (cluster storage; `content_service` for `delegated` activation clones) |
| `pace_maker_clone_path` | pace-maker checkout path, written by the installer and the auto-updater |
| `enable_malloc_arena_max`, `enable_malloc_trim` | glibc memory mitigations (both default `true`) |
| `server_threadpool_size`, `mcp_dispatch_pool_size`, `query_executor_pool_size` | Startup thread-pool sizes |
| `fault_injection_enabled`, `fault_injection_nonprod_ack` | Fault-injection harness gate (non-production only, see [Fault Injection](fault-injection.md)) |
| `enable_graph_channel_repair`, `graph_repair_*` | Dependency-map graph repair switches |
| `enable_predeactivation_leak_scan`, `orphan_trash_sweep_per_startup_cap` | Startup cleanup controls |

Bootstrap keys are read at startup; restart the service after changing one.

### Feature add-ons (`enabled_features`)

A feature add-on's server side (MCP tools, REST routes, migrations, settings) runs only when the add-on is installed
AND named in `enabled_features`; its settings that must be known before the database opens go in
`feature_bootstrap_settings`. X-Ray (`cidx-xray`) and SCIP (`cidx-scip`) are such add-ons, both installed by
default and in the image: without `"xray"` below the server has no X-Ray tools or routes, and without `"scip"` it has
no SCIP tools, `/scip` routes or query-page mode and builds no SCIP indexes (`cidx xray` and `cidx scip` still work).

**Upgrades and fresh installs keep every installed add-on on.** When `config.json` has no `enabled_features` key
(a node upgraded from a release without add-ons, or a fresh install: both `scripts/install-cidx-server.sh` and
`cidx install-server` write `config.json` without it), the server, once at startup and before it loads features,
records every installed add-on (the `code_indexer.features` entry points, sorted) as `enabled_features` in
`config.json` and logs one INFO line naming them. With several uvicorn workers only one of them writes: the check and
the write run under an exclusive advisory lock on `.config.json.lock` next to `config.json`, and every other worker
re-reads the file under that lock and finds the key. Every worker then reloads its configuration from the file, so
each one loads the recorded add-ons and none writes an older copy back. Nothing to do on upgrade. An explicit value is never changed: `[]`
keeps every add-on off, and a list keeps exactly those on. `cidx install-server --force` rewrites `config.json`
without the key too, so it replaces an explicit value and the next start records every installed add-on again. If
the server cannot write `config.json`, or the file is not valid JSON or not a JSON object, startup stops with an
error naming the file. To turn an add-on off, set `enabled_features` explicitly. A server started with no `config.json` at all writes the full default,
`enabled_features: []` included (no add-ons).

```json
{
  "enabled_features": ["xray", "scip"],
  "feature_bootstrap_settings": {
    "xray": {"xray_backend": "delegated"},
    "scip": {"scip_backend": "delegated-plugin"}
  }
}
```

`xray_backend` is `local` (xray-cli in this pod, the default) or `delegated` (the X-Ray backend plugin, no
fallback). A `config.json` still carrying a top-level `"xray_backend"` keeps working: it is moved into
`feature_bootstrap_settings.xray` on load. The same holds for SCIP: a top-level `"scip_backend"` is moved into
`feature_bootstrap_settings.scip`, and the SCIP query limits stored under `scip_config` into the feature's runtime
settings ([cidx-scip](../architecture/cidx-scip.md)).

The wiki is an add-on too (`cidx-wiki`, installed by default and in the image). Without `"wiki"` in
`enabled_features` the server serves no `/wiki` pages, no `wiki_article_analytics` tool and no wiki toggles on the
repository pages; repository `wiki_enabled` flags and the wiki tables are kept. An upgraded deployment keeps it on
(recorded at startup, above); its settings (`wiki_config`) move into
`feature_settings.wiki` on load. See [cidx-wiki](../architecture/cidx-wiki.md).

Shared technical memories are an add-on too (`cidx-memory`, installed by default and in the image). Without
`"memory"` in `enabled_features` the server has no `create_memory` / `edit_memory` / `delete_memory` tools, no
`/api/v1/memories` routes and no `relevant_memories` in `search_code` responses; the memory files already in
`cidx-meta/memories` stay, are still indexed with the catalog and are still filtered per caller by the catalog
doors. An upgraded deployment keeps it on (recorded at startup, above); its retrieval settings (`memory_retrieval_config`) move into `feature_settings.memory` on load. See
[cidx-memory](../architecture/cidx-memory.md).

The dependency map is an add-on too (`cidx-depmap`, installed by default and in the image). Without `"depmap"` in
`enabled_features` the server has no `depmap_*` / `trigger_dependency_analysis` tools, no
`/admin/dependency-map` page or routes, no scheduled analysis and no fact check of generated repository
descriptions; the documents in `cidx-meta/dependency-map` and the dependency-map tables stay. An upgraded
deployment keeps it on (recorded at startup, above); its settings
(the `dependency_map_*`, `refinement_*`, `dep_map_fact_check_enabled`, `fact_check_timeout_seconds` and
`dep_map_auto_repair_enabled` fields of `claude_integration_config`) move into `feature_settings.depmap` on load.
See [cidx-depmap](../architecture/cidx-depmap.md).

### Stateless pods: delegated search and SCIP build

A pod with no golden-repos mount (the server deployment) forwards work to the services that own the data. These
bootstrap keys select it; none has a silent fallback to local files.

| `config.json` key | Value on a stateless pod | Behaviour |
|---|---|---|
| `search_backend` | `delegated` | Semantic, FTS and hybrid queries (single- and multi-repo) go to the search backend. **Temporal queries are refused** (`TEMPORAL_SEARCH_NOT_DELEGATED`): the backend carries no temporal parameters. |
| `feature_bootstrap_settings.scip.scip_backend` (with `"scip"` enabled; a legacy top-level `scip_backend` is moved there) | `delegated-plugin` | SCIP builds run in the execution backend’s `scip` run profile, which returns the index bytes; cidx writes `index.scip` under the index root and builds the `.scip.db`. Needs the SCIP plugin (`code_indexer.scip_backend` entry point) in the image, `CIDX_EXAMPLE_URL` on the cidx pod. |

```json
{
  "search_backend": "delegated",
  "enabled_features": ["scip"],
  "feature_bootstrap_settings": {"scip": {"scip_backend": "delegated-plugin"}}
}
```

`scip_backend: delegated` (the execution backend’s `sandbox_scip` writing `index.scip` onto the shared golden volume) and
`scip_build_stateless` were removed. A pod still set to `delegated` fails at startup with a message naming the
migration: set `delegated-plugin` as above, or `local`. A leftover `scip_build_stateless` key is ignored.

SCIP queries are not delegated: every pod reads the `index.scip.db` files of the index it serves (checked out by
`index_store_backend: delegated`), with the caller's repository access applied as on any pod.
`scip_query_backend` was removed. A `config.json` that sets it to anything but `local` stops startup with a
message saying to delete it; a leftover `local`, and a leftover `scip_sandbox` block, are ignored.

Every settings save in the Web UI rewrites `config.json` from the bootstrap values the running process loaded at
its start. A hand edit made after the server started is therefore overwritten by the next save. Edit
`config.json`, then restart the server promptly, without saving any settings in between.

`host`, `port`, `workers` and `log_level` are not bootstrap keys. The installer writes them into the initial
`config.json` only as first-boot seeds. On the first start the server copies every non-bootstrap key into the
runtime configuration row in the database (filling `host`, `port` and `workers` from the unit's `ExecStart` when
`config.json` lacks them), then rewrites `config.json` to bootstrap keys only. The original file is kept as
`~/.cidx-server/config-migration-backup/config.json.pre-centralization`. From then on change these four values in
the Web UI (Configuration, Server section). Saving them restarts nothing:

- `host`, `port` and `workers` are flags of the unit's `ExecStart`. They change only when a restart is requested
  through the Web UI (`POST /admin/restart`, the restart action) or, in cluster mode, by the cluster-wide restart
  generation bump that action makes. The auto-updater then rewrites `ExecStart` and restarts the server. A manual
  `systemctl restart cidx-server` or a routine code deployment keeps the current flags.
- `log_level` is read from `~/.cidx-server/launch.json`, which every settings save rewrites, so it applies at the
  next restart of any kind. `launch.json` is per node: in cluster mode the node that served the save rewrites its
  own file at once, and every other node rewrites its file when it next re-reads the shared configuration (every
  30 seconds).

See [Auto-Update](auto-update.md#restart-requests-and-launch-settings).

## Embedding provider keys

The server needs a VoyageAI or Cohere API key to index and query. Two sources exist:

- Web UI, Configuration, Provider API Keys. A key stored there is exported to the server process environment at
  startup and takes precedence.
- The process environment, for example `VOYAGE_API_KEY` written into the unit by `--voyage-key`. Used when the Web
  UI field is empty.

## First start and the administrator account

When no account named `admin` exists at startup, the server creates one with the `admin` role and a default
password defined in `UserManager.seed_initial_admin` (`src/code_indexer/server/auth/user_manager.py`). Treat a
server that still accepts that password as unauthenticated: the account can register golden repositories, read
every repository and manage users.

Before the server is reachable from any untrusted network:

1. Log in to the Web UI at `http://<host>:8000/admin` as `admin`.
2. Change the password in the Web UI user settings, or through the REST API:

   ```bash
   TOKEN=$(curl -s -X POST http://localhost:8000/auth/login \
     -H "Content-Type: application/json" \
     -d '{"username": "admin", "password": "<current password>"}' | jq -r .access_token)

   curl -s -X PUT http://localhost:8000/api/users/change-password \
     -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"old_password": "<current password>", "new_password": "<new password>"}'
   ```

3. Confirm the old password no longer authenticates.

Change the password of the `admin` account rather than deleting the account. Enabling TOTP MFA on administrator
accounts adds step-up elevation for sensitive operations; see [Login and Elevation](auth/login-and-elevation.md).

## Verify the installation

```bash
systemctl status cidx-server
systemctl list-timers cidx-auto-update.timer
curl -s http://localhost:8000/healthz
```

`/healthz` is unauthenticated and returns `{"status": "healthy"}` (HTTP 200), `{"status": "degraded"}` (HTTP 200)
or `{"status": "unhealthy"}` (HTTP 503). See [Observability](observability.md) for what each status means.

## Ports and network

One port (default 8000) serves everything: REST API, MCP (`/mcp`), the Web UI (`/admin`), OAuth endpoints and the
OpenAPI page (`/docs`). The default comes from the installer (`PORT=8000`) and the `ServerConfig.port` default.

To serve TLS, terminate it at a reverse proxy and forward to the node:

```nginx
server {
    listen 443 ssl;
    server_name cidx.example.com;

    ssl_certificate     /etc/ssl/certs/cidx.crt;
    ssl_certificate_key /etc/ssl/private/cidx.key;

    # Maintenance-mode switches are for the local auto-updater only.
    location = /api/admin/maintenance/enter { return 403; }
    location = /api/admin/maintenance/exit  { return 403; }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

The two maintenance endpoints accept only loopback peers (`require_localhost`). A proxy on the same host connects
from loopback, so the proxy itself must refuse those paths; see [Maintenance and Jobs](maintenance-and-jobs.md).
When the proxy publishes a public URL, set `CIDX_ISSUER_URL` to it (see [systemd units](#systemd-units)).

`cidx install-server` writes `host: 0.0.0.0` into the initial `config.json`, so a local `cidx server start` listens
on every interface. On a laptop set `host` to `127.0.0.1` (before the first start, while it is still a first-boot
seed; afterwards in the Web UI) unless the server should be reachable from the network.

## Backups

Stop the service (or use `sqlite3 <db> ".backup <dest>"` per database) for a consistent copy of:

- `~/.cidx-server/config.json` and `~/.cidx-server/.jwt_secret`
- `~/.cidx-server/.token_encryption_key` (and `~/.cidx-server/.encryption_key_salt` while it exists), together
  with the database. A restore without the key file cannot decrypt the stored git credentials and CI tokens; the
  server never replaces an existing key file, and credentials it cannot decrypt are kept, reported on health
  (DEGRADED) and shown as needing re-entry on the credential pages.
- `~/.cidx-server/data/cidx_server.db`
- `~/.cidx-server/groups.db`, `oauth.db`, `refresh_tokens.db`

### Stored-secret key (12.90 and later)

- The upgrade is one-way for stored credentials: 12.89 and earlier cannot read the format 12.90 writes. After a
  downgrade, stored git credentials and CI tokens show as unconfigured (or `????`); nothing is deleted, and
  upgrading again restores access.
- Back up `~/.cidx-server/.token_encryption_key` together with the database.
- Keep `~/.cidx-server/.encryption_key_salt` until the startup log line `Stored-secret sweep ...` reports
  `remaining=0` for every table (on every node in a cluster).
- Startup aborts when the key file exists but cannot be used (not a regular file, not owned by the server user,
  or corrupt). Wider permissions are reset to 0600 with a warning.
- A legacy key file the server user cannot read (`.encryption_key_salt`, `.jwt_secret`) is left untouched and
  skipped with one warning naming the file; startup and reads continue with the other keys. A credential that
  only that file decrypts is neither marked as needing re-entry nor rewritten: it reads as unavailable and is
  counted under `errors=N` in the sweep line until the file is readable by the server user, then the next start
  reads and rewrites it. `errors=N` also counts rows the sweep could not process for any other reason; they are
  left unchanged and retried at the next start.
- Solo servers and clusters whose nodes all run 12.90 or later write only the new format. In a cluster that still
  has an older node, saving a git credential or CI token on a node whose `.encryption_key_salt` is missing or
  unreadable is refused with an error saying the upgrade is in progress; retry once every node runs 12.90 or
  later (or make the file readable). Cluster startup does not create `.encryption_key_salt` while `.jwt_secret`
  is unreadable.

### Stored-secret key (12.90 and later)

- The upgrade is one-way for stored credentials: 12.89 and earlier cannot read the format 12.90 writes. After a
  downgrade, stored git credentials and CI tokens show as unconfigured (or `????`); nothing is deleted, and
  upgrading again restores access.
- Back up `~/.cidx-server/.token_encryption_key` together with the database.
- Keep `~/.cidx-server/.encryption_key_salt` until the startup log line `Stored-secret sweep ...` reports
  `remaining=0` for every table (on every node in a cluster).
- Startup aborts when the key file exists but cannot be used (not a regular file, not owned by the server user,
  or corrupt). Wider permissions are reset to 0600 with a warning.
- A legacy key file the server user cannot read (`.encryption_key_salt`, `.jwt_secret`) is left untouched and
  skipped with one warning naming the file; startup and reads continue with the other keys. A credential that
  only that file decrypts is neither marked as needing re-entry nor rewritten: it reads as unavailable and is
  counted under `errors=N` in the sweep line until the file is readable by the server user, then the next start
  reads and rewrites it. `errors=N` also counts rows the sweep could not process for any other reason; they are
  left unchanged and retried at the next start.
- Solo servers and clusters whose nodes all run 12.90 or later write only the new format. In a cluster that still
  has an older node, saving a git credential or CI token on a node whose `.encryption_key_salt` is missing or
  unreadable is refused with an error saying the upgrade is in progress; retry once every node runs 12.90 or
  later (or make the file readable). Cluster startup does not create `.encryption_key_salt` while `.jwt_secret`
  is unreadable.

`~/.cidx-server/data/golden-repos/` can be rebuilt by re-registering and re-indexing the repositories, at the cost
of the indexing time and embedding-provider calls; back it up if that cost matters.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Installer ends with `Health check FAIL: GET http://localhost:<port>/healthz did not return 200 within 30s` | `journalctl -u cidx-server --no-pager -n 30` |
| `No module named 'code_indexer'` in the journal | The unit's `PYTHONPATH` must point at `<install dir>/src` |
| Service exits immediately | Port already in use: `ss -ltnp | grep 8000` |
| A changed host, port or worker count in the Web UI never applies | No restart was requested through the Web UI restart action (a manual `systemctl restart` does not apply them), or the auto-update timer is not running: `systemctl status cidx-auto-update.timer` |
| Startup log ERROR about hnswlib missing `check_integrity()`/`repair_orphans()` | [Custom hnswlib Build](hnswlib-custom-build.md) |
| `/healthz` returns 503 | `GET /api/system/health` (authenticated) lists `failure_reasons`; see [Observability](observability.md) |
