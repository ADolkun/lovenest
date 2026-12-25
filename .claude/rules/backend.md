---
paths:
  - "backend/**"
---

# Backend

- **Migrations form one line.** `backend/scripts/check_migration_chain.py` fails on a second head; CI runs it (`.github/workflows/lovenest-ci.yml`) and so does the `migration-chain` hook in `.pre-commit-config.yaml`. An upstream migration arriving in a sync is renumbered onto lovenest's head (`CONTRIBUTING.md`, "Adding a migration"); check first whether the fork already carries an equivalent migration.
- **Every migration can be undone.** `backend/tests/test_migration_round_trip_postgres.py` compares the schema after each downgrade with the one the upgrades built, on PostgreSQL; a change a downgrade keeps on an empty database on purpose is listed in its `KEPT` with the revision. A downgrade that fails is fixed in the migration itself, merged or not, since no later migration can change it.
- **Workspace scoping.** Routes take `ctx` from `current_workspace` (reads) or `current_writable_workspace` (writes), both in `app/core/workspace_context.py`, and pass `ctx.workspace.id` to services, which filter on `workspace_id`. Owner-only actions call `ctx.require_owner()`.
- **Optional modules.** A route that belongs to a workspace module uses `require_module` / `require_module_write` from `app/core/module_gate.py`. They answer 404, not 403, so a workspace without the module cannot tell it exists. Which modules a workspace has is decided in `app/services/module_service.py`, not in route code.
- **Flag-mounted routers.** The on-chain router (`ONCHAIN_ENABLED`) and the agents routers (`AGENTS_ENABLED`) are mounted conditionally in `app/main.py`. Add a router for a gated feature inside that block, so an install without the flag has no route and imports nothing.
- **Import boundaries.** `backend/.importlinter` keeps services free of FastAPI and Starlette, models and schemas free of services, and `app.api` imported by `app/main.py` alone. Its ignored imports are old cases; fix a new hit instead of adding to them, or give the reason when upstream brought it.
- **Lint contract.** Ruff's rule selection is explicit in `[tool.ruff.lint]` in `backend/pyproject.toml`; widen it deliberately, in its own change.
- **Type gate.** pyrefly is both the gate (`[tool.pyrefly]`, the `pyrefly` job of the `check` group in `lefthook.yml`) and the editor and agent language server. A suppression needs an error code and a reason; `pyrefly suppress --remove-unused=all` drops the dead ones. `backend/pyrefly-baseline.json` holds only the errors of upstream's own unchanged tests (`tools/checks/pyrefly_baseline.py`).
- **Added lines.** They must also pass the stricter `new-lines` job of the `check` group (`.standards/new_lines.py`), which ignores this project's rule selection. In files only this fork has, it checks old lines too, less the size rules; `[[off]]` in `.standards.toml` names each other exception.
- **Dependencies.** Change `pyproject.toml` and run `backend/scripts/lock.sh`; commit `uv.lock` with it, because CI uses `uv sync --locked`. `lock.sh` also refreshes `.stack-intel/library-capture.json`; commit that too, because CI runs `stack-intel capture --check`.
