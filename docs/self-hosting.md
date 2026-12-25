# Self-hosting Lovenest

Use Git, Bash and standard Unix tools on Linux or macOS, plus a running Docker
daemon (Engine 25.0 or newer) and Docker Compose 2.20.2 or newer. Startup-only
health polling uses `start_interval`; deployment also requires `up --wait` and
`--wait-timeout`. Docker Desktop, OrbStack, or Docker Engine with the Compose
plugin can provide these.
This flow builds from source; it does not require host Python, Node, uv or lefthook.
The upstream `install.sh` targets Securo rather than this fork.

## First install

```bash
git clone --branch lovenest https://github.com/ADolkun/lovenest.git
cd lovenest
tools/deploy/setup.sh
```

Setup creates `.env` from `.env.example` with mode `600` and random application,
database, and optional-agent secrets. It never replaces an existing `.env` or
prints the secrets. It then builds and starts the production stack, waits for
backend health, and checks the frontend, its API proxy, and the tax planner.
Open the printed URL (by default http://localhost:3000) and create the first
administrator account in the setup screen. No bank or identity-provider account
is required. Local authentication works by default.

To configure before the first start:

```bash
tools/deploy/setup.sh --env-only
# Edit .env in your editor.
tools/deploy/deploy.sh
```

For example, set both `FRONTEND_PORT=3132` and
`FRONTEND_URL=http://localhost:3132` when changing the frontend port. Set
`BACKEND_PORT` or `TAX_PLANNER_PORT` if their defaults conflict. For a domain,
set `FRONTEND_URL` to its HTTPS URL and configure your reverse proxy and OIDC
callback URLs accordingly. The backend and tax planner ports stay bound to
localhost; the frontend reaches the planner over the Compose network at `/tax`.

Bank sync, OIDC and agents remain optional; `.env.example` documents their keys.
Agents require both `AGENTS_ENABLED=true` and `COMPOSE_PROFILES=agents`, plus a
random `AGENTS_MCP_JWT_SECRET`. The deployment command respects those settings
and does not enable the agents profile by itself.

## Update and inspect

```bash
git switch lovenest
git pull --ff-only
tools/deploy/deploy.sh
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs --tail=100
```

The deploy command uses the production Compose file and its existing project
name, `securo`. Run it from the main checkout. Linked worktrees share hooks and
the same stack name and cannot deploy through these helpers. Host developer
dependencies and their hooks are covered separately in
[CONTRIBUTING.md](../CONTRIBUTING.md#development-environment-build-from-source).

Deployments take an exclusive lock, return a nonzero status on failure, and keep
logs in `.git/lovenest-deploy/logs/`. `last-success` records the Git revision,
completion time, and whether manual deployment included local changes. Helpers
do not prune images, build caches, or volumes. Review Docker disk use and remove
unused assets separately when appropriate.

To stop while keeping database and uploaded data:

```bash
docker compose -f docker-compose.prod.yml down
```

Do not add `--volumes` unless you intend to delete persistent data. Keep `.env`
and regular PostgreSQL backups outside the clone as well. For a backup while
the database is running:

```bash
mkdir -p backups
docker compose -f docker-compose.prod.yml exec -T db pg_dump -U postgres -d securo > backups/securo.sql
```

That file contains financial data; restrict access and store an off-machine
copy. The app's own workspace backups (its **Backups** page) are ZIP files in
`data/backups/` inside the clone, or in `BACKUP_HOST_PATH`; scheduled ones are off
until a workspace turns them on. Copy them off the machine too. Existing PostgreSQL 16 installations need the explicit
[PostgreSQL upgrade](postgres-upgrade.md) before deploying. The helpers refuse
to start a new empty PostgreSQL 18 volume over a detected old `pgdata` layout;
they do not migrate the database automatically. Preserve an existing database's
password rather than changing `.env` alone to rotate it.

## Nightly backup (macOS)

`tools/backup/backup.sh` writes a database dump, the uploaded files with the
assistant's knowledge files, the deployment config (`.env`,
the Compose file, `secrets/`) and the files of a companion app, kept in a folder
named lovenest-extras beside the clone (a missing one is logged as an error), to
`backups/`, and keeps 14 of each. Schedule it daily with a launchd agent, or run it by hand with
`/bin/bash tools/backup/backup.sh`. While the database does not answer it keeps
trying until the next scheduled time, which it takes to be `02:30`; it never
starts OrbStack or the containers. It shows a notification when the newest good
dump, or a failing files archive's newest good one, is over 36 hours old, and
`backups/backup.log` says what happened. The
`LOVENEST_*` variables at the top of the script change the folders and timings.
The files are read from the running backend right after the dump, into a
`securo-files-….tgz` with the dump's time in its name. With
`STORAGE_PROVIDER=s3` the uploads are in the bucket, not in that archive.

To restore a dump, which **replaces everything in the current database**, paste
the whole block. It stops at the first failure, and drops the current database
only after the dump has loaded beside it. If the load fails,
`tools/deploy/deploy.sh` starts the app again on the unchanged database. On a new
machine, first unpack the settings into the clone with
`tar xzf backups/securo-config-….tgz .env secrets`.

```bash
(
  set -euo pipefail
  dump=backups/securo-db-YYYYMMDD-HHMMSS.sql.gz
  gunzip -c "$dump" | tail -n 8 | grep -xF -- '-- PostgreSQL database dump complete' >/dev/null ||
    { echo "Not a complete dump: $dump" >&2; exit 1; }
  compose() { docker compose -f docker-compose.prod.yml "$@"; }
  compose --profile '*' stop
  compose up -d --wait db
  compose exec -T db dropdb -U postgres --if-exists --force securo_restore
  compose exec -T db createdb -U postgres securo_restore
  gunzip -c "$dump" | compose exec -T db psql -U postgres -d securo_restore -q -v ON_ERROR_STOP=1 --single-transaction
  compose exec -T db dropdb -U postgres --if-exists --force securo
  compose exec -T db psql -U postgres -q -c 'ALTER DATABASE securo_restore RENAME TO securo'
  tools/deploy/deploy.sh
)
```

Then, with the app running, put back the files archive of the same time, or the
nearest one if that night has none. It adds and overwrites files and removes
none:

```bash
files=backups/securo-files-YYYYMMDD-HHMMSS.tgz
tar tzf "$files" >/dev/null &&
  docker compose -f docker-compose.prod.yml exec -T backend tar xzf - -C /app/data <"$files"
```

## Optional rebuild after pulls

Automatic deployment is **off by default**. Enable it only on the main checkout
that hosts your running stack:

```bash
tools/deploy/install-pull-hook.sh enable
tools/deploy/install-pull-hook.sh status
```

The default branch is `lovenest`; `enable branch-name` selects another branch.
The hook runs after a merge or a fast-forward pull that updates the checkout.
An already-up-to-date pull does not run it. It skips other branches, detached
HEADs, linked worktrees, and checkouts with staged, unstaged or untracked files.
Ignored `.env` files do not make the checkout dirty. Rebase pulls do not invoke
the post-merge hook; use `tools/deploy/deploy.sh` after a rebase.

```bash
SKIP=deploy-lovenest git pull --ff-only  # skip deployment once
tools/deploy/install-pull-hook.sh disable
```

The installer stores the opt-in, branch and absolute checkout path in local Git
config, and installs a small local dispatcher, a native Git hook. It does not
start a deployment or install developer dependencies. A checkout that is also
used for development, with its hooks installed through lefthook, gets no
dispatcher: the `deploy-lovenest` job in `lefthook.yml` runs the tracked guard on
every merge. A later `lefthook install` over the native hook moves it to
`post-merge.old`, which lefthook does not run, and the same job takes over.
`status` names the dispatcher, and fails when lefthook's hook cannot find lefthook
(`uv` is missing, or `tools/.venv` cannot be installed), since pulls would then
deploy nothing. `tools/dev/sync-deps.sh` followed by
`uv run --locked --project tools lefthook install` repairs it.

Lovenest's hooks no longer use prek. A host that had them installed must run
`prek uninstall -t pre-commit -t post-checkout -t post-merge -t post-rewrite` once:
the hooks' config is gone, so they print an error on every pull. On a deploy-only
host that is all; it puts the native dispatcher back. Then check with
`tools/deploy/install-pull-hook.sh status`. `LEFTHOOK_EXCLUDE=sync-deps` skips
developer dependency sync on a lefthook checkout.

Custom hooks, symlinks, or `core.hooksPath` are refused without being changed. For
manual integration, keep your existing dispatcher and invoke the tracked
`tools/deploy/post-merge.sh` from it. Set the local config explicitly:

```bash
git config --local lovenest.deployRoot "$(git rev-parse --show-toplevel)"
git config --local lovenest.deployBranch lovenest
git config --local lovenest.deployOnPull true
```

The tracked guard still checks the opted-in checkout, branch and clean tree.

Pulls that only change `docs/`, `.github/`, or the top-level README, CONTRIBUTING,
CODE_OF_CONDUCT, SECURITY, LICENSE or AGENTS files can skip the image build and
restart. The comparison is against the last **successful deployment**, not just
the previous pull. Skipping requires a clean successful ancestor, unchanged
resolved Compose settings (including `.env`, shell overrides and profiles), all
expected images still present with the same identities, and the same running
containers. Healthchecks and the frontend/API/tax HTTP probes must also pass.
Unknown paths and any failed deployment attempt take the normal deployment path.
The first deployment after upgrading this tooling also runs normally to create
the new verification receipt. A skip does not rewrite the deployed revision.

`tools/deploy/deploy.sh` always forces the normal build/start/readiness flow.
Only the pull hook uses its `--if-needed` fast path. Images are built once each
(backend, frontend and tax planner); worker, beat and optional MCP containers
reuse the backend image. Startup still waits for migrations and backend health,
then checks the frontend, API proxy and tax planner before recording success.

The backend image excludes local runtime `data/`, test files, Python bytecode
and build leftovers. Runtime data stays in the existing named volumes; required
`app/data/` category definitions remain in the image. The build does not remove
local data, Docker volumes, or caches.

## Troubleshooting

- **Missing Docker/Compose or stopped daemon:** install/start Docker and rerun
  the same setup command; existing `.env` is preserved.
- **Placeholder secret:** edit the named key in `.env`; setup does not overwrite
  existing configuration. `openssl rand -hex 32` can generate a replacement.
- **Build/start/readiness failed:** inspect the deployment log and Compose logs,
  resolve the reported problem, then rerun `tools/deploy/deploy.sh`. A failed
  deployment may already have restarted some services.
- **No rebuild after a pull:** check hook `status`, the current branch and
  `git status --short`; an up-to-date pull, rebase or skipped/dirty checkout needs
  a manual deploy. After moving a clone, rerun the hook installer to update its
  stored path.
- **Deployment lock remains:** inspect `.git/lovenest-deploy.lock/pid` and confirm
  that process is no longer deploying before removing the stale lock directory.

## Deployment progress and timing

Deployment prints a compact summary: preparation, image build, service
startup/health, HTTP checks and final verification, followed by the URL and total
time. On capable interactive terminals, build and startup phases show a moving
bar, elapsed time and a short activity label on one line. The bar moves back and
forth: it indicates ongoing work, not a completion percentage. Terminal width is
checked each frame; narrow terminals get a compact spinner. The line is cleared
on completion, failure or interruption, without hiding the cursor or changing
terminal modes. In plain mode these phases show `RUNNING` immediately, then append
an elapsed-time update every five seconds while Docker is working. Updates use
fixed activity labels (such as `backend: exporting image` or
`backend: waiting for readiness`) from Docker's latest unfinished steps. Unknown
output falls back to a waiting message. These are activity reports, not a
percentage or an estimated finish time; raw commands, container names and
application output stay in the full log. Dependency bytecode is compiled once in the cached dependency layer. This adds
image size and first-build work to reduce Python startup time; ordinary source
changes do not repeat that compilation. Application bytecode is not precompiled
during each build.

Startup checks poll every second during the existing 30-second
grace period, then return to the normal five-second interval. Migration ordering,
health requirements, shutdown grace and readiness timeouts are unchanged.

Full command output stays in the printed `.git/lovenest-deploy/logs/` log. Each
phase has UTC start/end markers and whole-second elapsed time; a neighboring
`.timings.tsv` file records the same measurements, including the total. The
`Start + health` phase includes container replacement, migrations and Compose's
readiness wait; it does not claim to separate those operations. Timings cover the
deployment command, not other Git hooks such as dependency sync.

Successful commands do not flood the terminal. Failures identify the failed
phase, print up to 12 recent error/tail lines and the full log path, and return a
nonzero exit code. Logs and timing files are private to the current user. To
watch detailed output while a deployment runs, use `tail -f` on its log.

Color and animation are only used on a capable interactive terminal. Pipes, CI,
`TERM=dumb`, `NO_COLOR`, or unavailable terminal sizing use plain, append-only
text. Set `LOVENEST_PROGRESS=plain` to request that behavior explicitly (for
example, with a screen reader). Status words and timings remain visible without
color. Animation uses only carriage return and current-line erase; it never
moves over previous output or changes cursor visibility.
