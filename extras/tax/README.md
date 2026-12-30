# Tax planner development

## Which workspace the figures come from

With `HUB_WORKSPACE_ID` and `INVESTMENT_WORKSPACE_ID` both set, someone who
belongs to both gets one picture whichever is selected:

| Figure | Read from |
|---|---|
| Total income (the hint for pay), write-offs | hub |
| Capital gains, dividends and other investment income, balances, contributions | investment |
| Interest | both; see below |

On the investment side interest leaves out dividend lines that name a held ticker,
credits the hub already counts, and accounts whose wallets are all untaxed. An
account with no wallet counts, and the page names that amount: it may be a bank
or a cash-only IRA or HSA.

Someone who belongs to one of them gets that one. With one id or none, the
selected workspace answers for everything. `_sources` in `app.py` decides which workspace.

## Running it

Use uv with the Python version in `.python-version`:

```bash
cd extras/tax
uv sync --locked
uv run --no-sync python -m unittest discover -v
# Serve the API locally (Docker also supplies Alpine.js for the complete UI).
uv run --no-sync uvicorn app:app --host 127.0.0.1 --port 8088
```

This is an application project; its modules run directly from this directory.
The tests use Python's standard library unittest runner and synthetic inputs.
The ledger query tests in `test_app_ledger.py` skip unless
`TAX_TEST_DATABASE_URL` points at a disposable Postgres; they create only TEMP
tables, for example:

```bash
docker run -d --rm --name tax-test-pg -e POSTGRES_PASSWORD=t -p 127.0.0.1:55432:5432 postgres:18
TAX_TEST_DATABASE_URL=postgresql://postgres:t@127.0.0.1:55432/postgres \
  uv run --no-sync python -m unittest discover -v
```
Docker bundles Alpine.js and installs the same locked dependencies into `/opt/venv`.

After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`.
To review available dependency upgrades, run `uv lock --upgrade`, then rerun the tests.
