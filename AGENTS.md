# Agent instructions for ADolkun/lovenest

Downstream product fork of `securo-finance/securo`. Keep this workflow intact.

## Branches

- `main`: clean mirror of `securo-finance/securo:main`. Do not develop here or target Lovenest PRs here. Sync by fast-forward only.
- `lovenest`: product/default branch. Branch Lovenest work from here and open PRs into `ADolkun/lovenest:lovenest`.
- Upstream Securo fixes: branch from clean `main`/`upstream/main` and PR to `securo-finance/securo:main` separately.

## Normal PR flow

```bash
git fetch origin upstream
git switch lovenest
git pull --ff-only origin lovenest
git switch -c <type>/<short-description>
# make focused changes
git add <changed-files>
git commit -m "<type>: <short imperative summary>"
git push -u origin HEAD
gh pr create --repo ADolkun/lovenest --base lovenest --head <branch>
```

Use Conventional Commit titles, e.g. `docs: update branch workflow`. Commit messages carry no co-author or assistant attribution lines.

## Upstream sync flow

```bash
git fetch upstream origin
git switch main
git merge --ff-only upstream/main
git push origin main

git switch lovenest
git pull --ff-only origin lovenest
git switch -c sync-main-into-lovenest-YYYYMMDD
git merge origin/main
git push -u origin HEAD
gh pr create --repo ADolkun/lovenest --base lovenest --head sync-main-into-lovenest-YYYYMMDD
```

Before merging a new Securo release, start with the comparison kit in `~/.ai-plan/lovenest/sync-kit/` (its `README.md` first; it exists on the maintainer's Mac only). It asks every read route of the live version, the merge and upstream's release on a copy of the data and explains each figure that differs. Run the backend tests on PostgreSQL as well, above all `backend/tests/api_contract/`: the default SQLite accepts queries PostgreSQL refuses.

Take upstream's dependency changes in `pyproject.toml` and `package.json` as `>=` floors, never lowering ours, and do not merge the locks: start from ours and rebuild them with `backend/scripts/lock.sh`, `uv lock` in `extras/tax/`, and `npm install --package-lock-only` in `frontend/` with the npm of its Docker image.

`renovate.json` is upstream's with a few changes of ours; keep them on a sync (`git diff upstream/main -- renovate.json`). `constraints.npm` holds Renovate on npm 11, the npm of the Node image and CI: npm 12 refuses to lock a package with bundled dependencies until a release carries npm/cli#9800.

Merge upstream-sync PRs with a merge commit, not squash/rebase. When the `check` group refuses new upstream code, fix it, or list it with a reason in that check's allowlist or an inline disable. Type errors in upstream's own tests that we have not changed go in `backend/pyrefly-baseline.json` instead: once every other error is fixed, `(cd backend && uv run --no-sync pyrefly check --update-baseline)` rewrites it.

## Knowledge Authority & Routing

Route a question to the source that owns that kind of fact. This is not a precedence order.

- Executable behaviour and data shape: code, Alembic migrations (`backend/alembic/versions/`), `backend/app/schemas/`, tests.
- Repository rules: this file.
- Path-scoped guidance: `.claude/rules/`.
- Task workflows and tool reference: `.claude/skills/`.
- Domain vocabulary: `CONTEXT.md`.
- Decisions: `docs/lovenest/adr/` (the fork's, cited as "Lovenest ADR NNNN"), `docs/adr/` (upstream's, cited as "ADR NNNN"; upstream-owned).
- Doc routing: `docs/README.md`.
- Upstream-owned versus fork-owned files: `git diff --stat upstream/main...HEAD -- <path>` is empty for a file that is still upstream's. Each edit to an upstream-owned file costs a conflict on every sync.
- Advisory, verify before acting: plans, `HANDOFF.md`, `CONTINUE-HERE.md`, agent memory.

### Scoped instruction map

Claude Code loads a rule when you read a file matching its `paths`. In a client that does not, read each matching rule yourself.

- `backend`: `backend/**`
- `backend-tests`: `backend/tests/**`, `backend/pyproject.toml`
- `frontend`: `frontend/**`
- `frontend-ui`: `frontend/src/components/**`, `frontend/src/pages/**`
- `frontend-tests`: `frontend/src/**/*.test.ts`, `frontend/src/**/*.test.tsx`, `frontend/src/test/**`, `frontend/vitest.config.ts`

### Writing scoped rules

A rule loads into every session that touches a matching file, so it holds only what the code cannot say: a convention or pitfall, with the reason when it is not obvious.

- Name the function, file, setting or workflow that owns a fact instead of copying its value. Copied lists and limits go stale without failing a check.
- How a component works belongs in `docs/` or a comment beside the code.
- A change that makes a rule or doc wrong fixes it in the same PR. `doc_refs` (stack-intel) lists the docs and rules that name a file, route or symbol you changed.

## Development Commands

Run from the repository root. All Python goes through `uv run --no-sync` after a locked sync (the hooks and CI use `uv run --locked`); `CONTRIBUTING.md` has the full list.

```bash
(cd backend && uv sync --locked --group dev)        # install
(cd frontend && npm ci)
(cd extras/tax && uv sync --locked)
(cd backend && uv run --no-sync ruff check .)       # lint
(cd frontend && npm run lint)
(cd backend && uv run --no-sync pyrefly check)         # type gate
(cd frontend && npm run typecheck)
(cd backend && uv run --no-sync python scripts/check_migration_chain.py)  # migration chain
uvx -p 3.14 'stack-intel[locked]@latest' doc-check  # docs, links, agent files
uvx -p 3.14 'stack-intel[locked]@latest' capture --if-stale  # backend/scripts/lock.sh runs this; starts the app only when the capture is stale (CI runs `capture --check`)
docker compose up -d                                # dev stack
```

Keep each checkout's installs in step with its lockfiles after a branch switch, pull, rebase or `git worktree add`. Hooks are per clone (its worktrees share them), and nothing runs until they are installed. `lefthook.yml` defines them. Pre-commit lints staged files and pre-push runs the `check` group, the same list CI's `Checks` job runs. A clone that had the earlier prek hooks must remove them first: their config is gone, so they fail every commit. Then, once per clone from the repository root (also a clone whose hooks came from a lefthook on PATH), install the hooks with the lefthook locked in `tools/uv.lock`:

```bash
prek uninstall -t pre-commit -t post-checkout -t post-merge -t post-rewrite  # only if prek's hooks were installed
tools/dev/sync-deps.sh
uv run --locked --project tools lefthook install
```

Run the install again when `lefthook.yml` gains a hook or its `rc` or `lefthook` line changes. An agent runs it neither in the checkout that deploys on a pull nor in any worktree of that checkout: they share its hooks.

A `lovenest` work branch cut before the hooks came from `tools/uv.lock` needs `lovenest` merged in before it can commit.

Claude Code runs the hooks in `.claude/settings.json` and enables the `stack-intel` MCP server once you trust the folder.

`tools/dev/sync-deps.sh` runs `uv sync --locked` in `backend/`, `extras/tax/` and `tools/`, and `npm ci` in `frontend/` when its manifest or lockfile changed. Run it by hand after a fresh clone, or skip it for one command with `LEFTHOOK_EXCLUDE=sync-deps git checkout <branch>`. `lefthook.yml` extends `.stack-intel/lefthook.yml`, which `stack-intel init` writes: its pre-commit hook runs `doc-impact`, which fails on a doc reference the staged change breaks. The generated pre-push `doc-check` script is skipped in `lefthook.yml` because the `check` group runs it. `backend/scripts/lock.sh` refreshes `.stack-intel/library-capture.json` after a re-lock; run `capture --if-stale` by hand after a change to a library `include_router(...)` or a captured binding.

`docker-compose.yml` and `docker-compose.prod.yml` both use the project name `securo`, the live stack. Do not bring a stack up from a worktree while the live one is running.

**Per-run test command (one file):**

```bash
(cd backend && uv run --no-sync pytest tests/test_<name>.py -W error)
(cd frontend && npx vitest run src/<path>.test.ts)
```

Postgres-backed backend tests need `POSTGRES_TEST_URL`. They isolate themselves (a schema per test through `postgres_sessions`, a temporary database per migration test in `backend/tests/test_recovery_evidence_integration.py`), so one disposable container serves every worktree. Never point it at the `securo` stack's database. The PostgreSQL cases in `backend/tests/test_instance_secrets.py` drop and recreate tables in the `public` schema, so do not run that file from two worktrees at once.

```bash
docker run -d --rm --name lovenest-test-pg -e POSTGRES_USER=securo_test -e POSTGRES_PASSWORD=securo_test \
  -e POSTGRES_DB=securo_test -p 127.0.0.1:55433:5432 pgvector/pgvector:pg18
export POSTGRES_TEST_URL=postgresql+asyncpg://securo_test:securo_test@127.0.0.1:55433/securo_test
```

`SUITE_DATABASE=postgres` also runs the SQLite tests on that server, in a database per pytest process (`backend/tests/pg_suite.py`). CI's `backend-postgres` job runs the contract sweep and the tests this fork wrote or changed that way; `backend/tests/own_tests.py` says which those are, and `SUITE_ONLY_OURS=1` selects them locally.

A line you add must also pass ruff's `ALL`, pyrefly's `strict` preset and the rules in `.standards/`, less what `.standards/rules.toml` and `.standards.toml` leave off; `uv run --locked --project tools python .standards/new_lines.py` checks that alone.

Python files only this fork has are also formatted at 120 columns (`uv run --locked --project tools ruff format <file>`; `tools/checks/format.sh` checks them). Upstream's files keep their layout, and so do migrations up to 193: those up to 140 have run, and 141 to 193 are upstream's under this repository's numbers. Old lines of files only this fork has, those migrations apart, meet the same rules, except the size rules in `.standards/rules.toml`. An `[[off]]` in `.standards.toml` names each other exception, with its reason.

Shell scripts only this fork has are linted and formatted by `tools/checks/shell.sh`.

A change to SimpleFIN, or to the connecting and syncing all providers share (`backend/app/services/connection_service.py`), is tried in the running app before review: add its own situation to `SITUATIONS` in `tools/dev/try_sync.py`, run `uv run --locked --project tools python tools/dev/try_sync.py` and show the answer in the hand-back.
It runs every situation in an empty app with a made-up SimpleFIN bridge, apart from the live one; `--checkout <worktree at the commit before>` gives the answer from before the change.

Before a PR, run the smallest relevant check and report it clearly:

```bash
docker compose -f docker-compose.prod.yml config --quiet
uv run --locked --project tools lefthook run check  # lint, types, lock files, docs, workflows, shell
(cd backend && uv run --no-sync pytest --cov=app --cov-report=term-missing --cov-fail-under=60)  # backend tests
(cd frontend && npm run build)  # frontend build
```

<!-- stack-intel:begin agents -->

## Which tool answers what

- Which backend handler a frontend call hits, and orphaned routes: stack-intel `route_match`, `route_unmatched`.
- Which guards a route has, and which routes a dependency guards: stack-intel `di_deps`, `di_reverse`.
- Which classes implement a Python Protocol, and the near misses: stack-intel `protocol_implementers`.
- Whether docs and agent files still match the code: `uvx -p 3.14 'stack-intel[locked]@latest' doc-check`.
- What a change touches in docs and agent files: `uvx -p 3.14 'stack-intel[locked]@latest' doc-impact`.
- Definitions, references and callers of a Python or TypeScript name in repository files: stack-intel `symbol_resolve`, `symbol_refs`. Rename impact, types of expressions, errors while editing, every other language and installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; confirm a no-references answer with `rg`.
- If uv finds no solution for `stack-intel[locked]`, use `uvx -p 3.14 stack-intel@latest`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->

The block above is generated: `doc-sync` writes it, and `doc-check` fails when it is edited by hand. Read `.claude/skills/stack-intel-reference/SKILL.md` when a tool errors, returns empty, or you need its blind spots.

- probe (`search_code`, `extract_code`) for a concept when you do not know the identifier. `path` must be absolute; keep it narrow; `exact: true` for identifiers.
- Claude Code shows stack-intel's tools as `mcp__stack-intel__<tool>`; `jsx_usage` lists a component's render sites, `doc_refs` the docs that mention a file, route or symbol, and `status` the blind spots. Replies that lead with `ⓘ` or `⚠ INCOMPLETE` name what the answer may miss; confirm with `rg` or LSP.

### Using LSP

- Positions are 1-based and must sit on the name. A wrong column returns nothing.
- The first call per language can come back empty or partial; retry once.
- Run Python calls one at a time: pyrefly cancels a pending request when another file opens.
- LSP does not see `Depends(...)` as a call, nor calls through a `Protocol` to the implementing class. Use `di_reverse` and `symbol_resolve` for those, and check the receiver's type before dropping an `rg` hit.

### Prerequisites

Every checkout and worktree needs `backend/.venv` and `frontend/node_modules`; the sync hook above provides them, and without them LSP and the frontend tools quietly return less. stack-intel provisions its own TypeScript on first use (cache shared by all checkouts), so its frontend tools answer `frontend_provisioning` for a few seconds once. probe comes from your user-level MCP config, not from this repo.

### Before committing

Check callers and DI consumers of what you changed (`di_reverse` for a dependency, LSP or `rg` for a function), and run `doc-check` when you touched a route, a symbol that docs name, or an agent file.

### Briefing subagents

A subagent does not necessarily see this file. In Claude Code, Explore and Plan get `.stack-intel/agent-card-subagent.json` from a hook. For any other subagent, put the routing lines it needs in its brief: which tool answers which question, the absolute-path rule for probe, and "retry LSP once".

## Safety

- Do not commit secrets, `.env`, backups, local credentials, or ignored handoff files.
- `HANDOFF.md` and `CONTINUE-HERE.md` are local operational docs and intentionally gitignored.
- Keep `docker-compose.prod.yml` project name as `securo` unless explicitly migrating Docker volumes/networks.
- Local image tags: `lovenest-backend:0.28.0-lovenest`, `lovenest-frontend:0.28.0-lovenest`.

## Upstream Securo contributor guide

Below is upstream Securo's `AGENTS.md`, kept verbatim in one block so each sync merges upstream's edits without conflicts. Where it disagrees with the sections above, the sections above win. In particular:

- `docker compose up --build` from any checkout or worktree starts the live `securo` stack; see Development Commands above.
- Installs and type checks follow this fork: `uv sync --locked --group dev` and `uv run --no-sync pyrefly check`, not `uv sync --all-extras` and `ty check`.
- The fork's CI is `.github/workflows/lovenest-ci.yml`. It shards the backend suite its own way, without `pytest-split`.
- The ADR numbers it cites are upstream's, in `docs/adr/`. The fork's own decisions are in `docs/lovenest/adr/`, with numbers that overlap upstream's.

# Securo

An open-source, self-hosted personal finance manager. This file is for contributors and their coding agents: the rules the code keeps and where each feature lives. Start with `README.md` and `CONTRIBUTING.md`. The reasons behind the rules are in `docs/adr/` (cited below as ADR NNNN); read the ones that touch the area you are changing.

## Stack

FastAPI, SQLAlchemy (async), Alembic and Celery on Redis in `backend/`; React 19, TypeScript, Vite, Tailwind 4, TanStack Query and react-router in `frontend/`; PostgreSQL with the `vector` extension. Docker Compose runs everything: frontend on :3000, backend on :8000.

## Rules the code keeps

- **The workspace is the data boundary** (ADR 0002). Financial tables carry `workspace_id`; routes take `WorkspaceContext` from `current_workspace` or `current_writable_workspace`; services filter by `ctx.id`. Queries that read rows shared from other workspaces add `in_bound_workspace(...)`. New code never relies on `workspace_autostamp`. `tests/test_workspace_boundary_schema.py` fails on a table without `workspace_id` unless it is listed there with a reason.
- **Every mutating route has a write gate** (ADR 0003): it depends on `current_writable_workspace`, directly or through `require_module_write`, or sits in the test's `ALLOWLIST` with a reason. `tests/test_write_permission_coverage.py` fails otherwise. Roles are `owner`, `editor`, `viewer`, plus the virtual `manager`.
- **Optional means one switch, off by default, free when off** (ADR 0004): a setting in `backend/app/core/config.py`, no imports, routes, jobs or containers when off (Compose profiles for services), documented in `.env.example` and the README.
- **Feature areas are modules** (ADR 0005), listed in `module_service.py` and `frontend/src/lib/modules.ts`; their routes use `require_module` or `require_module_write`.
- **Logic lives in services** (ADR 0011). Routers parse, check access, call a service, return a schema. What counts as income or expense is defined once, in `backend/app/services/_query_filters.py`.
- **Money is exact** (ADR 0008): `Numeric(15, 2)` and `Decimal`, never `float`. Every row keeps its `currency`; cross-currency sums use `amount_primary`, and balances use `amount_account` for a row in another currency than its account (ADR 0027).
- **"Today" comes from `app_today()`** (ADR 0009), never `date.today()`. Stored timestamps are UTC.
- **Migrations are one numbered line** (ADR 0010): next number after the head, `down_revision` the previous one; a merged migration is never edited. `tests/test_schema_matches_migrations_postgres.py` fails when the migrations and the models disagree; fix it with a migration, never by adding to `tests/schema_drift_baseline.txt`.
- **Every outbound call is gated, and there is no telemetry** (ADR 0016). A new external call needs a switch and a superseding ADR for the list.
- **Files go through `get_storage_provider()`** with keys that start with the workspace id (ADR 0019).
- **New routes are closed to access tokens** until mapped in `backend/app/core/access_token_scopes.py` (ADR 0012).
- **Every interface change follows `docs/DESIGN.md`** (ADR 0075). Read the guide before editing frontend UI. Apply its rules to the screen and dialogs you touch: shared controls, dropdowns, hints, accessible labels, contrast in both themes, hover/disabled states and layout stability. Check them before calling the work done; record any changed convention in the guide in the same pull request.
- **An account shows the name the person gave it.** `Account.name` is the bank's and comes back on every sync; what the person sees (labels, reports, search, sorting, exports) is `Account.shown_name`, or `account_shown_name()` from `app/models/account.py` in a query, and `getAccountName` in the frontend. An empty `display_name` counts as none. `tests/test_account_shown_name.py` fails on a new `Account.name` in `app/` unless the line is listed there with a reason.
- **Every user-facing string is translated.** Add each key to `frontend/src/locales/en.json` and every other locale file; `src/locales/i18n.test.ts` fails on a missing or extra key or a placeholder mismatch.
- **A new architecture decision, or a change to one, comes with an ADR** (`docs/adr/README.md`).
- **Conventional commits** (`feat:`, `fix:`, `docs:`, `refactor:`), one feature or fix per pull request, backend tests for new behavior.

## Commands

```bash
docker compose up --build                 # full stack; migrations run in the one-shot `migrate` service
docker compose run --rm migrate           # apply a new migration to a running stack
docker compose restart celery-worker      # the worker does not hot reload

cd backend && uv sync --all-extras        # first time
uv run pytest                             # CI requires coverage >= 60%
uv run pytest tests/test_some_file.py     # one file while fixing
uv run pytest tests/api_contract -n auto  # route contract sweep
uv run ruff check . && uv run ty check .
./scripts/lock.sh                         # after changing dependencies; commit uv.lock

cd ../frontend && npm run lint && npm run build && npm test
```

Run lint, type check and the tests you touched before calling work done; CI runs the rest.

## Tests

- **Backend** (`backend/tests/conftest.py`): in-memory SQLite by default, schema from `Base.metadata.create_all` (not from migrations), pgvector shimmed to JSON, Redis and external FX sync mocked, `AGENTS_ENABLED` forced on. Fixtures: `session`, `client`, `test_user`, `test_workspace`, `auth_headers`, `viewer_auth_headers`, `admin_auth_headers`, `test_account`, `test_transactions`, `test_categories`, `test_rules`. Files matching `tests/*_postgres.py` use `postgres_sessions` and need `POSTGRES_TEST_URL` (skipped locally without it, required in CI).
- **CI shards** (`.github/workflows/ci.yml`): the backend suite runs in four parallel jobs split by `pytest-split`, balanced by `backend/.test_durations`. New tests are given the average duration, so the balance drifts slowly; when one shard runs well past the others, refresh it from a CI run's own timings with `.github/ci/merge_test_durations.py` (usage in its docstring). The Backend Tests check combines the shards' coverage and enforces the 60% floor.
- **Contract sweep** (`backend/tests/api_contract/`): every OpenAPI route and method against the expected status in `baseline.json`, as owner and as viewer.
- **Frontend** (`frontend/vitest.config.ts`): a `node` project for `src/lib/*.test.ts` and a jsdom `dom` project for the rest, setup in `src/test/setup.ts`. Render with `renderWithProviders` from `src/test/utils.tsx` (real English strings). The API is stubbed with `vi.mock('@/lib/api', ...)`; there is no MSW. `src/pages/pages.contract.test.ts` and `src/components/components.contract.test.ts` import every page and component to catch modules that break on import.

## Map: backend

Paths are under `backend/`.

- **Wiring**: routers included in `app/main.py`; Celery app and beat schedule in `app/worker.py` (ADR 0007); CLI `app/cli.py`; settings `app/core/config.py` (`get_settings`), flags `app/core/feature_flags.py`; database `app/core/database.py` (`Base`, `get_async_session`); rate limits `app/core/rate_limit.py`; text holding U+0000 refused for every route in `app/core/nul_guard.py` (the path, the query string and JSON bodies up to its `SCAN_LIMIT`; other bodies, bigger ones and those under `/api/webhooks/` are left to their handlers to validate).
- **Workspace context**: `app/core/workspace_context.py` (`current_workspace`, `current_writable_workspace`, `WorkspaceContext`), `app/core/shared_scope.py` (`in_bound_workspace`), `app/core/module_gate.py`, `app/core/app_clock.py` (`app_today`, `today_in`).
- **Workspaces, members, modules**: router `app/api/workspaces.py`; `app/services/workspace_service.py` (`require_membership`, `add_member`, `update_member_role`, `archive_workspace`), `app/services/module_service.py` (`resolve_modules`), per-account module lists on a managed instance `app/services/module_limit_service.py` (ADR 0054); suspending one (ADR 0052) `app/services/workspace_status_service.py` (`write_hold`, `in_active_workspace`, `is_suspended`), the operator suspending an account (ADR 0060) `app/services/account_suspension_service.py`; model `app/models/workspace.py`. Joining takes an invitation the person accepts (ADR 0062): owner routes in `app/api/workspaces.py`, the invitee's in `app/api/invitations.py`, `app/services/invitation_service.py`, model `app/models/workspace_invitation.py`, page `frontend/src/pages/invitation.tsx`. Tests `tests/test_workspace*.py`, `tests/test_module_*.py`, `tests/test_write_permission_*.py`.
- **Auth**: `app/core/auth.py` (fastapi-users, JWT, `current_active_user`); routers `app/api/custom_auth.py` (login, 2FA step), `oidc_auth.py`, `passkeys.py` (+ `app/core/webauthn.py`), `two_factor.py`, `access_tokens.py`, `setup.py`; the session or 2FA step a sign-in answers with `app/services/session_service.py` (`issue_session`, also used by a first-access password); `app/services/access_token_service.py`, scopes `app/core/access_token_scopes.py`, OIDC-only switch `app/core/auth_policy.py`. Tests `tests/test_auth_api.py`, `test_oidc_auth.py`, `test_passkeys.py`, `test_two_factor.py`, `test_access_tokens.py`.
- **Accounts and balances**: router `app/api/accounts.py`; `app/services/account_service.py` (`get_account_with_balances`, `get_running_balances`, `get_account_balance_history`, `close_account`); model `app/models/account.py`. (`balance_service.py` is group balances, not accounts.) Tests `tests/test_account*.py`.
- **Credit cards and bills**: `app/services/credit_card_service.py` (`get_cycle_dates`, `compute_effective_date`), bills through `account_service.get_credit_card_bills`; model `app/models/credit_card_bill.py`; accounting mode in `app/services/admin_service.py` (ADR 0018); refund or payment by the bank's word, `Transaction.card_credit_kind` (ADR 0083), helpers in `app/services/card_credits.py`, a refund the bank names linked to its purchase on sync in `app/services/card_refund_service.py` (`link_card_refunds`); whether a bill was paid (ADR 0085) `app/services/card_bill_status_service.py` (`settle_bills`, `get_current_settlements`), shown through `frontend/src/lib/card-bill-status.ts`. Tests `tests/test_card_bill_settlement.py`, `tests/test_card_credit_kind.py`, `tests/test_card_refund_link.py`, `tests/test_credit_card_accounting_mode.py`, `tests/test_accounts_shared_line_bills.py`.
- **Loans and mortgages**: router `app/api/mortgage_payments.py`; `app/services/loan_schedule.py` (`build_schedule`), `app/services/mortgage_service.py`, `account_service.get_loan_schedule`. Tests `tests/test_loan_*.py`, `tests/test_mortgage_payments_*.py`.
- **Transactions**: router `app/api/transactions.py` (CRUD, calendar, transfers, counterparts); `app/services/transaction_service.py` (`create_transaction`, `update_transaction`, `create_transfer`, `create_installment_series`, `bulk_update_category`); model `app/models/transaction.py`. Tests `tests/test_transaction*.py`, `tests/test_transfer_api.py`.
  - Splits between people: `app/services/split_service.py` (`replace_splits`), model `transaction_split.py`.
  - Category lines (ADR 0017): `app/services/category_line_service.py` (`replace_lines`, `materialize`), models `transaction_category_line.py`, `recurring_transaction_category_line.py`. Tests `tests/test_category_lines_*.py`, `tests/test_category_parts_structure.py`.
  - Transfer detection (ADR 0018): `app/services/transfer_detection_service.py` (`detect_transfer_pairs`), exposed in `app/api/connections.py`; policy `app/services/reconciliation_policy.py`. A card purchase a connection also reports on the account it was debited from is set aside by `app/services/card_mirror_service.py` (`ignore_mirrored_card_charges`). Test `tests/test_card_mirror.py`.
  - Reimbursements and refunds (ADR 0033): router `app/api/reimbursements.py`; `app/services/reimbursement_service.py` (`replace_allocations`, `find_candidates`), netting `app/services/reimbursement_netting.py` (`reimbursement_offset_parts`); model `reimbursement_allocation.py`. Tests `tests/test_reimbursement_*.py`.
  - Attachments: router `app/api/attachments.py`, `app/services/attachment_service.py`. Calendar: `transaction_calendar_service.py`. Matching: `transaction_match_service.py`, `text_similarity.py`.
- **Import**: router `app/api/import_transactions.py` (`/api/transactions/import/*`); `app/services/import_service.py` (`parse_csv`, `parse_ofx`, `parse_qif`, `parse_camt`, `import_transactions`); undo through `app/api/import_logs.py` and `app/services/import_log_service.py`. Tests `tests/test_import_*.py`.
- **Document reading** (ADR 0037, part of the agents module, reads with a workspace's chosen LLM connection): router `app/api/document_extractions.py` (`/api/document-ai/*`); `app/services/document_extraction_service.py` (upload, run, receipts, confirmation), `app/services/document_reader.py` (PDF text or page images to the model, prompts, validation, balance check), `app/services/document_ai_settings_service.py` (the workspace's connection), `app/services/document_ai_capabilities.py` (does the model read images); model `app/models/document_extraction.py`; task `app/tasks/document_tasks.py`. Images reach the model through `ImagePart` in `app/agents/providers/base.py`. Tests `tests/test_document_ai.py`.
- **Categories**: routers `app/api/categories.py`, `category_groups.py`; `app/services/category_service.py`, `category_group_service.py`, `category_defaults.py` (localized defaults), `category_statement_service.py`. Tests `tests/test_categor*.py`.
- **Payees**: router `app/api/payees.py`; `app/services/payee_service.py` (`get_or_create_payee`, `merge_payees`). Tests `tests/test_payee*.py`.
- **Rules**: router `app/api/rules.py`; `app/services/rule_service.py` (`apply_rules_to_transaction`, `apply_all_rules`, `preview_rule`), `rule_engine.py` (`evaluate_conditions`, `apply_rule_actions`), `rule_packs.py` (packs in `app/data/rule_packs/`); installed packs follow their updates at startup (ADR 0079), `rule_packs.refresh_installed_pack` (record on `Workspace.rule_packs_applied`), task `app/tasks/rule_pack_tasks.py`. An agent for what no rule matched (ADR 0076, agents module): router `app/api/category_fallback.py`, `app/services/category_fallback_service.py` (`run`, `accept`), task `app/tasks/category_fallback_tasks.py`, model `app/models/category_suggestion.py`. Tests `tests/test_rule*.py`, `tests/test_category_fallback.py`.
- **Recurring**: router `app/api/recurring_transactions.py`; `app/services/recurring_transaction_service.py` (`generate_pending`), `recurring_detector_service.py`, `recurring_match_service.py`; records created from patterns when transactions land (ADR 0077) `app/services/recurring_detection_service.py` (`detect_and_create_recurring`, `queue_detection`), models `app/models/recurring_detection.py`; task `app/tasks/recurring_tasks.py`. Tests `tests/test_recurring*.py`.
- **Budgets and goals**: routers `app/api/budgets.py`, `goals.py`; `app/services/budget_service.py` (`get_budget_vs_actual`, `get_budget_rollover_summary`, `get_budget_suggestions`), `goal_service.py`. Tests `tests/test_budget*.py`, `tests/test_goal*.py`.
- **Reports, dashboard, forecast**: routers `app/api/reports.py`, `dashboard.py`, `forecast.py`; `app/services/report_service.py`, `dashboard_service.py`, `cashflow_forecast_service.py`; income and expense semantics in `app/services/_query_filters.py`, where a credit in a category without `is_income` is money back on it (ADR 0086). Tests `tests/test_report*.py`, `tests/test_dashboard*.py`, `tests/test_cashflow_forecast.py`, `tests/test_category_income_flag.py`.
- **Search**: router `app/api/search.py`, `app/services/search_service.py` (`search_all`).
- **Assets**: routers `app/api/assets.py`, `asset_groups.py`; `app/services/asset_service.py`, `asset_transaction_service.py`, `asset_import_service.py`, `custom_benchmark_service.py`; prices `app/providers/market_price.py`, `tesouro_direto.py`, with Yahoo calls cached per symbol and throttled per instance in `app/providers/market_data_guard.py`; task `app/tasks/asset_tasks.py`. Tests `tests/test_asset*.py`, `tests/test_tesouro_direto_*.py`, `tests/test_market_data_guard.py`. Filling in a holding's days before it was added from market closes (ADR 0080, on a user's click): router `app/api/price_history.py`, `app/services/price_history_service.py` (`list_gaps`, `fill_from_symbol`, `remove_filled`), closes from `get_daily_closes` in `app/providers/market_price.py`; frontend `components/price-history-fill.tsx`; test `tests/test_price_history_backfill.py`.
- **Collections**: router `app/api/collections.py`, `app/services/collection_service.py`.
- **Shared expense groups**: router `app/api/groups.py`; `app/services/group_service.py`, `settlement_service.py`, `group_summary_service.py`, `balance_service.py` (`compute_balances`). Tests `tests/test_group*.py`, `tests/test_settlement_service*.py`.
- **Bank connections and sync** (ADR 0006, ADR 0023): router `app/api/connections.py`; `app/services/connection_service.py` (`sync_connection`, `handle_oauth_callback`), `provider_settings.py`; providers `app/providers/base.py`, `pluggy.py`, `enable_banking.py`, `simplefin.py`, registry `app/providers/__init__.py`; task `app/tasks/sync_tasks.py`. Pluggy's webhook, mounted only with `PLUGGY_WEBHOOK_SECRET`: router `app/api/webhooks.py`, `app/services/pluggy_webhook_service.py` (`signature_is_valid`, `work_for`, `refresh_item_status`), test `tests/test_pluggy_webhook.py`. New providers are plugins (ADR 0023): contract `app/plugins/contract.py`, `app/plugins/provider.py` (`PluginPayloadProvider`), plugin connections `app/plugins/connections.py`. Tests `tests/test_connection*.py`, `tests/test_providers*.py`, `tests/test_sync_*.py`, `tests/test_provider_plugins.py`.
- **FX rates** (ADR 0008): routers `app/api/fx_rates.py`, `currencies.py`; `app/services/fx_rate_service.py` (`sync_rates`, `convert`, `stamp_primary_amount`); reading stamps in the viewer's currency `app/services/viewer_currency.py` (`viewer_currency`); provider `app/providers/openexchangerates.py`; task `app/tasks/fx_rate_tasks.py`. Tests `tests/test_fx_rates.py`, `tests/test_viewer_currency_shared_workspace.py`.
- **Reconciliation**: router `app/api/reconciliation.py`; `app/services/reconciliation_engine.py` (`evaluate`, pure), `reconciliation_service.py`, `reconciliation_policy.py`, `reconciliation_rule_service.py`, `reconciliation_suggestion_service.py`, `reconciliation_history_service.py`. Tests `tests/test_reconciliation*.py`.
- **Invoices**: routers `app/api/invoices.py`, `invoice_attachments.py`, `invoice_schedules.py`, `products.py`, `public_invoices.py` (shared link, no auth); `app/services/invoice_service.py` (`issue_invoice`, `allocate`, `derive_state`), `invoice_schedule_service.py` (`generate_due`), `product_service.py`, `invoice_document.py`, `invoice_pdf.py`; task `app/tasks/invoice_schedule_tasks.py`. Tax ids by country: `app/fiscal/` (packs in `app/fiscal/jurisdictions/*.toml`). Tests `tests/test_invoice*.py`, `tests/test_fiscal_*.py`.
- **Admin and settings**: router `app/api/admin.py` (users, instance settings, provider settings, timezone, email state); `app/services/admin_service.py`; the record of administrative actions on accounts in `app/api/access_log.py` and `app/models/admin_access_log.py` (ADR 0042); widget layouts `app/api/ui_layouts.py`. Tests `tests/test_admin_*.py`.
- **Per-account limits on a managed instance** (ADR 0049, ADR 0055): operator routes `app/api/operator.py` (behind `OPERATOR_TOKEN`), the account's own standing `app/api/quotas.py`; `app/services/quota_service.py` (`check_fit`, `check_sync`, `set_excess_date`, `standing`); model `app/models/user_quota.py`; sidebar notice `frontend/src/components/quota-excess-banner.tsx`. Tests `tests/test_user_quotas.py`, `tests/test_quota_excess.py`.
- **Operator of a managed instance**: router `app/api/operator.py` (behind `MANAGED_INSTANCE` and the operator token); opening an account `app/services/operator_account_service.py` (ADR 0051), closing one `app/services/account_closing_service.py` (ADR 0059) on top of `app/services/user_removal_service.py` (ADR 0047). Tests `tests/test_operator_accounts.py`, `tests/test_operator_close_account.py`.
- **First-run conversation** (ADR 0072): router `app/api/onboarding.py`; the tree and the answers `app/services/onboarding_service.py`, the first finding and its proposals `app/services/onboarding_discovery_service.py`, the first steps' progress `app/services/getting_started_service.py` (`GET /api/dashboard/getting-started`); the assistant's part `app/agents/api/onboarding.py`; its first look once the first data lands (ADR 0078) `app/agents/services/first_look_service.py`, task `app/agents/tasks/first_look.py`. Tests `tests/test_onboarding.py`, `tests/test_agents_onboarding.py`, `tests/test_getting_started.py`, `tests/test_first_look.py`.
- **Notifications** (ADR 0041): router `app/api/notifications.py`; `app/services/notification_service.py` (`evaluate_workspace`, `connection_changed`, `_raise`), channels outside the app `app/services/notification_channels.py` (`Channel`, `queue`, `deliver`); model `app/models/notification.py`; task `app/tasks/notification_tasks.py`. Tests `tests/test_notifications.py`, `tests/test_notification_channels.py`.
- **Email** (ADR 0044, ADR 0046): routers `app/api/password_reset.py` (recovery routes); `app/services/email_service.py` (`send_email` dispatching on `EMAIL_PROVIDER`, `deliver`, `password_reset_email`, `validate_templates`); templates stored in `app_settings` under `email_templates` (`admin_service.get_email_templates`). Tests `tests/test_password_reset_email.py`, `tests/test_email_providers.py`.
- **Export and backup**: router `app/api/export.py`, `app/services/backup_service.py`. Test `tests/test_export_api.py`.
- **Storage** (ADR 0019): `app/providers/storage.py`, `local_storage.py`, `s3_storage.py`, `get_storage_provider` in `app/providers/__init__.py`.
- **Plugins** (ADR 0015; the catalog offers the newest release that runs, ADR 0089): router `app/api/plugins.py`; `app/plugins/` (`service.py`, `manifest.py`, `index.py`, `sync.py`, `runner.py`, `vault.py`, `provenance.py`); sandbox `plugin_runner/`; task `app/tasks/plugin_tasks.py`; example bank sync plugin `examples/plugins/demo-bank/` (synced in `tests/test_example_provider_plugin.py`). Tests `tests/test_*_plugins.py`, `tests/test_plugin_runner.py`.
- **AI agents** (ADR 0014): `app/agents/` (`app/agents/api/`, `app/agents/services/`, `app/agents/runtime/executor.py`, `app/agents/providers/`, `app/agents/mcp/client.py`, `app/agents/tasks/ingest.py`); on a managed instance, the one assistant per workspace and the closed builder (ADR 0064) `app/agents/services/managed_assistant.py`; MCP server `mcp_server/` (`mcp_server/registry.py`, `mcp_server/auth.py`, `mcp_server/tools/`). Tests `tests/test_agents_*.py`, `tests/test_mcp_*.py`.
- **Migrations**: `alembic/versions/NNN_name.py`; chain check `scripts/check_migration_chain.py`.

Every path cited in this file and in `docs/adr/` is checked by `.github/ci/check_doc_paths.py` in CI: when you rename or move a file, update the map in the same pull request.

## Map: frontend

Paths are under `frontend/src/`.

- **Routes**: all in `App.tsx`, pages lazy loaded. Guards in `components/`: `protected-route.tsx`, `admin-route.tsx`, `module-route.tsx`, `agents-route.tsx`, `plugins-route.tsx`.
- **Shell**: `components/app-layout.tsx` (sidebar, header, user menu, command palette, notification bell `components/notification-bell.tsx`, global chat, onboarding tour, update banner); sidebar items `lib/nav-items.ts` (`visibleNavItems`); `components/workspace-switcher.tsx`, `collection-selector.tsx`, `command-palette.tsx`.
- **Contexts** (`contexts/`): `useAuth()` (user, token, login, logout), `useWorkspace()` (current workspace, role, `canWrite`, `hasModule`, `switchWorkspace`), `useCollectionFilter()` (active collection's accounts).
- **API client**: `lib/api.ts`, one axios instance on `/api` with `Authorization` and `X-Workspace-Id` headers, grouped by resource (`api.transactions.*`, `api.budgets.*`, ...). DTO types in `types/index.ts`. Error messages in `lib/api-errors.ts`, `lib/api-error-translations.ts`.
- **Queries**: keys are inline arrays named after the resource (`['accounts']`, `['groups', id, 'balances']`); shared invalidation in `lib/invalidate-queries.ts` (`invalidateFinancialQueries`, `invalidateCategoryQueries`). A workspace switch resets the whole cache.
- **Formatting**: money and numbers `lib/format.ts` (`formatCurrency`, `parseAmountInput`); dates `lib/date-utils.ts`, `lib/report-period.ts`; privacy mode `hooks/use-privacy-mode.ts`.
- **i18n**: setup `lib/i18n.ts` (en and pt-BR bundled, others lazy); strings in `locales/*.json`, one `translation` namespace keyed by feature; parity test `locales/i18n.test.ts`.
- **UI kit**: `components/ui/` (shadcn style on Radix: button, dialog, select, popover, table, tabs, tooltip, sonner toasts, ...); shared pickers `category-select.tsx`, `currency-select.tsx`, `payee-select.tsx`, `icon-picker.tsx`. Theme `components/theme-provider.tsx`, tokens `index.css` and `lib/themes.ts`. Icon-only buttons need an accessible label (jsx-a11y rule is an error). How controls behave (hints instead of `title`, contrast, hover) is in `docs/DESIGN.md` (ADR 0075); update it when you change a convention.
- **Charts**: Recharts in the pages that use them and `components/dashboard-widgets.tsx`; Sankey `components/reports/CashflowSankey.tsx`. Widget catalog and layouts `lib/library.ts`, `hooks/use-layout.ts`.
- **Pages** (`pages/`), each with its components in `components/`:
  - Dashboard `dashboard.tsx` (`widget-grid.tsx`, `dashboard-widgets.tsx`, `transaction-drill-down.tsx`).
  - Transactions `transactions.tsx` (`transaction-dialog.tsx`, `transactions-filter-bar.tsx`, `transfer-dialog.tsx`, `transaction-category-lines-section.tsx`, `transaction-attachments.tsx`).
  - Accounts `accounts.tsx`, `account-detail.tsx` (`bank-connect-dialog.tsx`, `loan-schedule-card.tsx`); bank OAuth return `oauth-callback.tsx`.
  - Import `import.tsx` (`import-review-table.tsx`, `import-history.tsx`, `asset-import-panel.tsx`, `document-statement-summary.tsx`); document reading hook `hooks/use-document-extraction.ts`, receipts `receipt-scan-dialog.tsx`, workspace connection `document-ai-settings-section.tsx` (also set from `agent-connections.tsx`).
  - Rules and reconciliation `rules.tsx` (`rule-dialog.tsx`, `components/reconciliation-*.tsx`); the rules' last line `category-fallback-row.tsx` and its suggestions in the waiting list `category-suggestions-queue.tsx` (ADR 0076).
  - Categories `categories.tsx`; payees `payees.tsx`; collections `collections.tsx`; budgets `budgets.tsx`; goals `goals.tsx`; recurring `recurring.tsx`.
  - Assets `assets.tsx` (`custom-benchmark-dialog.tsx`); reports `reports.tsx` (`components/reports/`).
  - Shared expense groups `groups.tsx`, `group-detail.tsx`.
  - Invoices `invoices.tsx`, `invoice-detail.tsx`, `invoice-schedules.tsx`, `invoice-schedule-detail.tsx`, `products.tsx` (`invoice-ui.tsx`, `invoice-line-editor.tsx`, `invoice-document.tsx`); public shared invoice `shared-invoice.tsx` (`/i/:token`, no auth).
  - Notifications `notifications.tsx` (`notification-item.tsx`, `notification-preferences.tsx`, texts `lib/notification-text.ts`).
  - Workspace settings `workspace-settings.tsx`; admin `pages/admin/settings.tsx` (`components/provider-settings*.tsx`).
  - Plugins `plugins.tsx`, `plugin-detail.tsx` (`components/plugin-*.tsx`); agents `agents-list.tsx`, `agent-detail.tsx`, `agent-connections.tsx` (`components/agents/`, streaming `lib/agents-stream.ts`).
  - Auth `login.tsx`, `register.tsx`, `setup.tsx` (first run), `oidc-callback.tsx`.
- **First sign-in** (ADR 0072): the conversation `components/onboarding-conversation.tsx`, then the first steps on the dashboard `components/getting-started-card.tsx` (order in `lib/getting-started.ts`). The older sidebar tour `components/onboarding-tour.tsx` (targets marked with `data-tour="..."`) still runs for accounts that confirmed their first access before the conversation existed.
