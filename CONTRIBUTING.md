# Contributing to lovenest

Thanks for your interest in contributing to **lovenest**!

## What lovenest is

lovenest is a downstream fork of [Securo](https://github.com/securo-finance/securo) — the
self-hosted personal finance app. It tracks upstream Securo closely and adds a small set of
changes on top:

- An **OIDC-primary login layout** (single sign-on front and center).
- A **Google OIDC `at_hash` fix** (also offered upstream as PR #350).
- A **SimpleFIN credit-card balance-sign fix** (also offered upstream as PR #351).

## Where to Start

New here? The smoothest first contribution is a small, self-contained one:

- Browse the [open issues](https://github.com/securo-finance/securo/issues), especially those labeled `good first issue` or `help wanted`, and pick something that already has a clear scope.
- Small bug fixes, docs improvements, and translation updates are always welcome and don't need any prior discussion, just open the PR.
- Comment on an issue to let others know you're picking it up, so two people don't work on the same thing.

Starting from an existing issue means the work is already something we want, so your PR has a clear path to being merged.

## Before Large or Core Changes

For anything bigger, a new feature, a refactor, or a change to a core mechanism (accounts, transactions, budgets, the rules engine, workspaces, sync, and similar), we'd love to talk it through **before** you write the code. It helps us confirm the idea fits the project's direction and that it's the right moment to build it, and it saves you from investing time in a PR that might not land.

Good ways to align first:

- Open a [feature request](.github/ISSUE_TEMPLATE/feature_request.md) describing what you'd like to build.
- Comment on the related issue if one already exists.
- Chat with us on [Discord](https://discord.gg/rUqTKtQ9S4).

Once there's a shared understanding, go ahead and build. Large PRs that arrive without any prior discussion are harder to review and sometimes don't align with where the project is heading, so a quick conversation up front is the best way to make your contribution count.

## Architecture Decisions

The rules the code keeps, and where each feature lives, are in [`AGENTS.md`](AGENTS.md). The reasons behind them are in [`docs/adr/`](docs/adr/README.md): short records of each decision, the code that carries it and the tests that keep it true. Read the ones that touch the area you are changing; if your change makes or changes an architecture decision, add an ADR in the same pull request.

## Using AI

Use it. We do. Parts of this codebase were written with AI. This isn't a policy against the tools.

It's a policy about ownership. **We don't review the AI, we review you.** When a PR arrives, the questions are the same as they've always been: does this person understand what they're proposing, can they explain why it's built this way, and will they still be around if it breaks. Whatever produced the diff doesn't change any of that.

So whatever you use, before you open the PR:

- **You own the approach, not just the output.** You decided the strategy and delegated the typing. If the model picked the architecture and you went along with it, you don't know the change well enough to defend it in review.
- **You're the quality gate.** The change holds to the standards of the code already here: naming, structure, tests, error handling. AI writes plausible code, and plausible isn't the bar.
- **It fits where the product is going.** A change can work and still be wrong for lovenest. Whether it belongs here is your call before it's ours.
- **You ran it.** Not "the tests should pass" — you ran them, you ran the app, you saw the change work.
- **The scope is what the issue asked for.** AI is generous with refactors nobody requested. Strip them. A thirty-file diff for a one-line bug goes back.
- **You're accountable after it merges.** If it breaks in three weeks, you're who we come to.

We won't ask which tools you used and we won't try to detect them. We'll read the code and ask questions. Contributors who understand their own work pass easily, and that was true long before any of this.

The same applies to issues. An issue produced by pointing a model at the repository and asking it to find problems is not a bug report. Tell us what you did, what happened, and what you expected.

## Development Workflow

All of the underlying application (FastAPI backend, React frontend, Celery workers, etc.) comes
from Securo. For questions about how the core app works, the upstream
[securo-finance/securo](https://github.com/securo-finance/securo) repo and docs are the source of
truth.

### License

lovenest is licensed under **AGPL-3.0**, the same copyleft license as Securo. AGPL-3.0 is
network-copyleft: if you run a modified version and let others interact with it over a network, you
must offer them the corresponding source. **By contributing, you agree your contributions are
licensed under [AGPL-3.0](LICENSE).**

## Branch model

This fork has a strict two-branch model. Read this before you open a PR.

```
 securo-finance/securo (upstream)
            │  git fetch upstream && git merge upstream/main
            ▼
          main ───────────────► (clean mirror of upstream; fast-forward only)
            │  maintainer merges main → lovenest
            ▼
       lovenest ◄────── PR ────── your-fork/feature-branch   ← ALL contributions land here
         (default branch + working branch)
```

- **`main`** is a clean mirror of upstream `securo-finance/securo` `main`. **Nobody commits to or
  opens PRs against `main`.** It only ever fast-forwards from upstream during a sync.
- **`lovenest`** is lovenest's working branch and the GitHub **default branch**. **All contributions
  target `lovenest`.**

### Contributor flow

1. Fork lovenest on GitHub with "Copy the `lovenest` branch only" unticked: the
   `new-lines` and formatting checks compare with `main`, at commit and at push.
2. Clone your fork and branch off `lovenest`:
   ```bash
   git clone https://github.com/your-username/lovenest.git
   cd lovenest
   git checkout lovenest
   git checkout -b feature/your-feature
   ```
3. Make your changes, run the checks below, and open a PR **into `lovenest`**.

A clone without `origin/main` gets it with
`git fetch https://github.com/ADolkun/lovenest.git main:refs/remotes/origin/main`.

## Development environment (build from source)

lovenest builds its production images locally. To run the app without host
development tools, use the [self-hosting setup](docs/self-hosting.md):

```bash
tools/deploy/setup.sh
```

The backend image uses `RUN --mount` (a dependency cache), which needs BuildKit. Docker Engine 23+ and Docker Desktop use it
by default, and Podman supports it too. The legacy builder (`DOCKER_BUILDKIT=0`) fails on it; unset that variable to build.

For development, install the Python/Node tools and dependencies described below.
The git hooks in `lefthook.yml` keep dependencies in sync after a checkout, merge or
rebase, lint staged files and check their formatting before a commit and run the whole `check` group before a
push. lefthook and the other check tools come from `tools/uv.lock`:

A clone that had the earlier prek hooks must remove them first, before
`lefthook install`: their config is gone, so they fail every commit and print an
error on every pull.

```bash
prek uninstall -t pre-commit -t post-checkout -t post-merge -t post-rewrite  # only if prek's hooks were installed
tools/dev/sync-deps.sh
uv run --locked --project tools lefthook install
# Run it again after `lefthook.yml` gains a hook it did not have, such as commit-msg,
# or its `rc` or `lefthook` line changes.
```

`uv run --locked --project tools lefthook run check` runs what the push hook and
CI's `Checks` job run. A clone whose hooks came from a `lefthook` on your PATH
runs the install command once more. A `lovenest` work branch cut before
`tools/uv.lock` existed needs `lovenest` merged in before it can commit.

A line you add must also pass ruff's `ALL`, pyrefly's `strict` preset and the rules
in `.standards/`, less what `.standards/rules.toml` and `.standards.toml` leave off; `uv run --locked --project tools python .standards/new_lines.py`
checks that alone.

Python files only this fork has are also formatted at 120 columns
(`uv run --locked --project tools ruff format <file>`). Upstream's files keep
their layout, and so do migrations up to 193: those up to 140 have run, and 141 to 193
are upstream's under this repository's numbers. Old lines of files only this fork has,
those migrations apart, meet the same rules, except the size rules in
`.standards/rules.toml`. An `[[off]]` in `.standards.toml` names each other exception,
with its reason.

Shell scripts only this fork has are linted and formatted by `tools/checks/shell.sh`.

`backend/pyrefly-baseline.json` holds the type errors of upstream's own tests that the
fork has not changed; `tools/checks/pyrefly_baseline.py` refuses any other file there.

In Claude Code, trust the folder once: that enables the `stack-intel` MCP server and
the hooks in `.claude/settings.json`.

If you have [mise](https://mise.jdx.dev/) installed, it can set up and drive both sides for you:

```bash
mise //...:install    # installs the pinned Python (.python-version) plus all backend and frontend deps
mise backend:install  # backend tools and deps only
mise backend:test     # backend tests
mise frontend:install # frontend deps
mise frontend:lint    # frontend lint
mise frontend:build   # frontend type check + build
```

The hooks are per clone and shared by worktrees. An enabled Lovenest pull
deployment keeps working under lefthook: `lefthook install` moves the native pull
hook aside, and the `deploy-lovenest` job in `lefthook.yml` runs the same guard.
Pull deployment is off until explicitly enabled and never runs from a linked
worktree. Both Compose files name the live `securo` stack, so do not start
one from a worktree while that stack is running.

An existing install that ran PostgreSQL 16 needs a one-time data migration first: run
`scripts/upgrade-postgres.sh` after pulling and before `up`. See
[docs/postgres-upgrade.md](docs/postgres-upgrade.md).

## Running the checks CI runs

Product CI has one required check, **CI gate**, which passes when every other
job passed or was skipped because its area did not change. PRs run the relevant
component's checks; changes limited to allowlisted root prose or Markdown under
`docs/` skip both suites. Shared, workflow, and unknown paths run both, and
uncertain change detection runs both or fails the check. Every push to
`lovenest` runs both full suites. The backend and frontend tests run split
across parallel jobs (`PYTEST_SHARD=i/n` for pytest, `--shard=i/n` for Vitest);
locally, run them whole. A `backend-postgres` job runs the contract sweep and the
tests this fork wrote or changed on PostgreSQL (`SUITE_DATABASE=postgres` with
`POSTGRES_TEST_URL`, and `SUITE_ONLY_OURS` for the selection). Reproduce the relevant checks locally before opening a
PR; when changing CI selection, also run `python3 .github/ci/test_changes.py`
from the repository root.

### Backend (Python version from `backend/.python-version`, run from `backend/`)

```bash
cd backend
uv sync --locked --group dev   # creates .venv and rejects an out-of-date uv.lock
uv run --no-sync ruff check .
uv run --no-sync pyrefly check
uv run --no-sync pytest -n auto --dist loadfile --cov=app --cov-report=term-missing --cov-fail-under=60

# After changing dependencies in pyproject.toml: regenerate the lock and
# commit uv.lock along with it (CI enforces this)
./scripts/lock.sh

# After adding a migration: check the revision chain is still a single line
uv run --no-sync python scripts/check_migration_chain.py
```

Product CI requires clean Ruff, type, migration-chain, and pytest checks.
The upstream `main` workflow also enforces **60%** coverage; the local command
above retains that coverage check, while product CI runs pytest without coverage.
CI and development use `uv sync --locked --group dev`; Docker uses
`uv sync --locked --no-dev`. Both install the project and its dependencies directly
from `uv.lock`. Run tools with `uv run --no-sync` after syncing so checks use the
same environment without resolving or installing dependencies again.
Add tests for new backend behavior.

The PostgreSQL report and concurrency tests use a separate disposable schema per
test. CI supplies a PostgreSQL 18 service through `POSTGRES_TEST_URL`;
missing configuration fails CI, while local runs skip these tests unless opted in.
To run them locally against a disposable database (never your application database):

```bash
docker run --rm -d --name securo-test-postgres -p 127.0.0.1:55432:5432 \
  -e POSTGRES_USER=securo_test -e POSTGRES_PASSWORD=securo_test \
  -e POSTGRES_DB=securo_test pgvector/pgvector:pg18
# Wait for this readiness check to succeed before running pytest.
docker exec securo-test-postgres pg_isready -h 127.0.0.1 -U securo_test -d securo_test
POSTGRES_TEST_URL=postgresql+asyncpg://securo_test:securo_test@127.0.0.1:55432/securo_test \
  uv run --no-sync pytest -n auto --dist loadfile \
  tests/test_investment_evidence_postgres.py tests/test_reports_postgres.py
docker stop securo-test-postgres
```

### Tax planner

The backend CI gate also validates the separate tax planner project:

```bash
cd extras/tax
uv sync --locked
uv run --no-sync python -m unittest discover -v
```

Commit `extras/tax/uv.lock` with dependency changes to its `pyproject.toml`.
Each Python project keeps its own `.venv` and `.python-version`. See
[tax planner development](extras/tax/README.md) for more.

### Adding a migration

Number the file after the current head and chain it there, so
`backend/alembic/versions/` sorts in apply order:

```python
revision: str = "089"
down_revision: Union[str, None] = "088"
```

lovenest's head is ahead of upstream's because this fork carries its own
migrations, so an upstream migration arriving in a sync is renumbered onto
lovenest's head rather than kept at the number Securo gave it. CI catches a
clash: the Migration Chain job runs against your branch merged with the base,
so it fails there rather than on someone's `alembic upgrade head`.

In the Docker stacks, migrations run in the one-shot `migrate` service, and
the backend, workers and MCP server refuse to start until the database is at
head. Restarting the backend does not apply a new migration; `up` (and
`tools/deploy/deploy.sh`) runs `migrate` first, or run
`docker compose -f docker-compose.prod.yml run --rm migrate`.

### Frontend (Node 26 LTS, from `frontend/`)

```bash
cd frontend
npm ci
npm run lint                   # ESLint (must be clean)
npm run build                  # type-check + production build (must succeed)
npm test                       # Vitest (must pass)
```

Vitest and Testing Library tests should render through `renderWithProviders`
from `@/test/utils`, which wires up TanStack Query, the router, and i18n.
Assert on user-visible behavior.

### Adding a frontend dependency

`frontend/.npmrc` disables package install scripts and skips releases younger than seven days.
The cooldown requires npm 11.10 or newer, which every Node 26 release bundles:

```bash
cd frontend && npm install <package>
```

npm records it as a `>=` floor (`save-prefix` in `.npmrc`), and `package-lock.json` pins the
installed version. Commit both. If the newest package release is less than a week old, wait or
explain the exception in the PR.

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org). Keep the subject imperative and
scoped to one change:

- `feat: make OIDC the primary login option`
- `fix: correct SimpleFIN credit-card balance sign`
- `fix(auth): validate Google OIDC at_hash`
- `docs: update contributor branch model`
- `refactor: simplify rule engine matching`

PR titles follow the same convention.

Leave co-author and assistant attribution lines out: the `commit-msg` hook refuses them.

## Pull request guidelines

- Open PRs against **`lovenest`** (never `main`).
- Keep PRs focused — one feature or fix each.
- Make sure both CI jobs pass: `ruff` + `pyrefly` + `pytest` clean, frontend lint + build + tests green.
- Add tests for new backend functionality.
- Update translations if you add user-facing strings (EN + PT-BR).
- The PR template asks **"Could this also benefit upstream Securo?"** — answer honestly (see below).

## Syncing upstream (maintainer)

Only the maintainer syncs upstream. The flow is:

```bash
git fetch upstream
git checkout main && git merge upstream/main     # fast-forward the mirror
git checkout lovenest && git merge main          # bring upstream changes into lovenest
docker compose -f docker-compose.prod.yml build  # rebuild images
```

## Contributing changes upstream

Some changes belong upstream, not just in lovenest — bug fixes and broadly useful features that
aren't specific to this fork's OIDC-first focus (the `at_hash` and SimpleFIN fixes are good
examples, submitted upstream as #350/#351). **If your change makes sense for Securo generally, flag
it in your PR** so the maintainer can offer it to
[securo-finance/securo](https://github.com/securo-finance/securo). Land it in lovenest's `lovenest`
first; upstreaming happens separately against Securo's own contribution process.

## Code of conduct

This project follows the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md). By
participating, you agree to uphold it.
