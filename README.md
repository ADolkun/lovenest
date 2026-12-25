<h1 align="center">lovenest</h1>
<p align="center">
  <a href="https://www.gnu.org/licenses/agpl-3.0"><img src="https://img.shields.io/badge/License-AGPL--3.0-blue.svg" alt="License: AGPL-3.0" /></a>
  <a href="https://github.com/securo-finance/securo"><img src="https://img.shields.io/badge/fork%20of-Securo-5865F2.svg" alt="Fork of Securo" /></a>
</p>

<p align="center">
<strong>lovenest</strong> is a self-hosted personal and household finance hub — a friendly downstream fork of <a href="https://github.com/securo-finance/securo">Securo</a>. It runs entirely on your own infrastructure, giving you and your household full visibility into accounts, spending, and habits without surrendering your financial data to third parties. lovenest tracks upstream Securo closely and layers on a few deployment and login customizations on top.
</p>

## Attribution

**lovenest is built on [Securo](https://github.com/securo-finance/securo), licensed under [AGPL-3.0](LICENSE).**

The core application — every feature listed below — is the work of the Securo project and its contributors. lovenest is a thin **customization and deployment layer** on top of that work: it does not reimplement the app, and it does not claim Securo's features as its own. Upstream copyright and the AGPL-3.0 license are preserved in full (see [LICENSE](LICENSE)).

If you want the canonical project, its docs, demo, and community, go to **[Securo](https://github.com/securo-finance/securo)** ([website](https://usesecuro.com/) · [roadmap](https://www.usesecuro.com/roadmap) · [docs](https://docs.usesecuro.com/) · [demo](https://demo.usesecuro.com/)).

## What lovenest adds

On top of upstream Securo, this fork contributes:

- **OIDC-primary login layout** — surfaces single-sign-on as the primary path on the login screen, suited to households running their own identity provider (Authentik, Pocket ID, etc.).
- **Google OIDC `at_hash` sign-in fix** — accepts Google-issued `id_token`s that carry an `at_hash` claim, fixing a sign-in failure with Google as the OIDC provider. *(Contributed upstream as Securo PR #350.)*
- **SimpleFIN credit-card balance-sign normalization** — normalizes the balance sign for credit-card accounts synced via SimpleFIN so balances read correctly. *(Contributed upstream as Securo PR #351.)*
- **Coinbase bank sync**: crypto balances and trade history through a read-only API key.
- **Watch-only crypto wallets** (optional, `ONCHAIN_ENABLED`) — balances from public chain nodes, token lists from CoinGecko, prices from Coinbase, Jupiter and DefiLlama.
- **Built-from-source deployment** — runs the production stack built locally from this repository rather than from prebuilt upstream images (see [Quickstart](#quickstart)).

The two sign-in / sync fixes above were submitted back to Securo as pull requests #350 and #351, so they may already be present in upstream releases.

## Quickstart

lovenest needs **Git, Bash, and Docker with the Compose plugin** (supporting
`up --wait`). Node, Python, and bank-provider accounts are not needed on the host.
Clone the product branch, then run the fork's setup command:

```bash
git clone --branch lovenest https://github.com/ADolkun/lovenest.git
cd lovenest
tools/deploy/setup.sh
```

Setup creates a private `.env` with random secrets, builds the production images
from source, and waits for the app to be ready. It preserves an existing `.env`.
Open **http://localhost:3000** and complete the first-admin setup. Bank sync, OIDC,
and AI agents can be configured later; they are optional.

For custom ports or a domain, run `tools/deploy/setup.sh --env-only`, edit `.env`,
then run `tools/deploy/deploy.sh`. See [self-hosting](docs/self-hosting.md) for
updates, optional rebuilds after pulls, logs, backups, and troubleshooting.
The upstream `install.sh` installs Securo; use `tools/deploy/setup.sh` for Lovenest.

Upgrading an install that ran PostgreSQL 16? Run `scripts/upgrade-postgres.sh` once after pulling and before `up`; see [Upgrading PostgreSQL](docs/postgres-upgrade.md).

Balances, budgets, due dates, and recurring transactions use the application timezone configured in **Admin Settings → Date and time**. Each workspace can override it in **Workspace settings**. Without a saved setting, the application uses `TZ`, then the host timezone, then UTC.

See [automatic bank synchronization](docs/automatic-bank-sync.md) to set the minimum polling interval, including PSD2 limits of four accesses a day.

## Branch model

- **`main`** mirrors upstream Securo.
- **`lovenest`** is the working and default branch, carrying the lovenest customizations described above.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow.

## Upstream Securo README

Everything below is Securo's README, kept verbatim so each sync merges upstream's edits. Where it differs from the sections above, the sections above win: install and update Lovenest with its own [Quickstart](#quickstart), not the commands below.

<p align="center">
  <img src="docs/logo.svg" width="200" alt="Securo logo" />
</p>
<h1 align="center">Securo</h1>
<p align="center">
  <a href="https://www.buymeacoffee.com/usesecuro"><img src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support%20Securo-FFDD00?logo=buymeacoffee&logoColor=black" alt="Buy Me a Coffee" /></a>
  <br />
  <a href="https://github.com/securo-finance/securo/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/securo-finance/securo/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="CI" /></a>
  <img src="https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/tassionoronha/ae627b744aaa2ba89d850ea541c311be/raw/coverage.json" alt="Coverage" />
  <a href="https://github.com/securo-finance/securo/pkgs/container/securo-frontend"><img src="https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/tassionoronha/ae627b744aaa2ba89d850ea541c311be/raw/downloads.json" alt="Downloads" /></a>
  <br />
  <a href="https://artifacthub.io/packages/search?repo=securo"><img src="https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/securo" alt="Artifact Hub" /></a>
  <a href="https://www.gnu.org/licenses/agpl-3.0"><img src="https://img.shields.io/badge/License-AGPL--3.0-blue.svg" alt="License: AGPL-3.0" /></a>
  <a href="https://discord.gg/rUqTKtQ9S4"><img src="https://img.shields.io/badge/Discord-Join%20the%20community-5865F2?logo=discord&logoColor=white" alt="Join our Discord" /></a>
  <br />
  <a href="https://usesecuro.com/">Website</a> · <a href="https://demo.usesecuro.com/">Demo</a> · <a href="https://github.com/securo-finance/securo-android-app">Android</a> · <a href="https://www.usesecuro.com/roadmap">Roadmap</a> · <a href="https://docs.usesecuro.com/">Docs</a> · <a href="https://discord.gg/rUqTKtQ9S4">Discord</a> · <a href="https://cal.com/tassio/15min">Talk to the maintainer</a>
</p>

<h3 align="center">Your money in order, your mind at peace.</h3>

<p align="center">
Securo is an open-source finance manager for your personal life and your small business. It helps you reach your financial goals without losing sleep over money. Your banks, cards, investments and budgets come together in one place, your transactions are categorized and you see where your money is going. It runs on your own server, so your data stays yours.
</p>

<p align="center">
📱 <strong>Android app (beta):</strong> a native client for your Securo server. Build it from <a href="https://github.com/securo-finance/securo-android-app">securo-android-app</a>. iOS is in the works.
</p>

## Quick Start

**Linux & macOS** (uses Docker or Podman; installs Docker if neither is present):

```bash
curl -fsSL https://usesecuro.com/install.sh | bash
```

Run the same command again from the same folder to update; it finds the folder it created before, keeps the environment file and the data, and pulls the new version.

**Windows:** Install [Docker Desktop](https://www.docker.com/products/docker-desktop/), then:

```bash
git clone https://github.com/securo-finance/securo.git && cd securo
docker compose up --build
```

Open [http://localhost:3000](http://localhost:3000) and create an account. That's it.

<p align="center">
  <img src="docs/screenshot.png" width="800" alt="Securo dashboard" />
</p>

## Features

- Multi-account management with running balances
- Transaction management with search, filters, and CSV export
- File import (OFX, QIF, CAMT, CSV)
- Auto-categorization rules engine
- Recurring transactions, budgets, and loan/financing tracking
- Goals and savings targets with progress tracking
- Asset management with valuation tracking and growth rules
- Portfolio performance: time-weighted returns, compared against market indices from Yahoo Finance and the Índice DI from the Central Bank of Brazil (Ipeadata as a fallback). These are only contacted when you search for or compare against an index; `PERFORMANCE_BENCHMARKS_ENABLED=false` turns them off
- Holdings added after they were bought can have the missing days filled in from their symbol's daily closes on Yahoo Finance, on request, so their value and return follow the market from the first purchase.
- Reports: Net Worth and Income vs Expenses with category sparklines
- Notifications in the app for what needs you, each kind on or off per person
- Multi-currency support with automatic FX conversion
- Multi-user support with workspaces, roles, and an admin panel
- Passkeys, two-factor authentication (TOTP), and OIDC single sign-on
- Bank sync via providers (Pluggy, Enable Banking, SimpleFIN, extensible)
- AI Agents (optional): self-hosted LLM chat with tool-use over your data

### Reporting dates and bank balances

Synchronized transactions can have a reporting-date override without changing
the bank's booking date. Clear the override to restore automatic attribution;
later bank syncs preserve the override.

Reporting periods and transaction-list dates follow the override. Account
running balances and posted cash-flow balance movements still follow the bank
date (or the effective movement date in accrual mode). A posted expense
attributed to a future period appears in that period's cash-flow outflow, but
is not deducted from the projected balance a second time. Pending card rows
retain their manually selected bill date for forecast outflow and projected
balance timing, including in cash mode.

The calendar offers separate reporting-date and bank-date views. Moved rows
retain their original bank date in the transaction list.

## Optional capabilities

Everything beyond the core is off by default and costs nothing until you turn it on. Full setup guides live in the [documentation](https://docs.usesecuro.com/):

- **Bank sync**: Pluggy (Brazil) and Enable Banking (European PSD2 banks), with credentials in `.env` or under **Admin Settings → Bank connections**; a native app returns from a bank's page to an address listed in `PLUGGY_APP_OAUTH_REDIRECT_URIS` (comma-separated, default `com.usesecuro.securoapp://pluggy-oauth`, empty turns it off); SimpleFIN (US and international) with `SIMPLEFIN_ENABLED=true` and a setup token per connection. [Guides](https://docs.usesecuro.com/docs/features/bank-sync/)
- **Login & security**: passkeys, TOTP two-factor and OIDC single sign-on; password recovery by email with `EMAIL_ENABLED`. [Guide](https://docs.usesecuro.com/docs/features/security/)
- **Exchange rates**: automatic currency conversion with an Open Exchange Rates app id in `OPENEXCHANGERATES_APP_ID`. [Details](https://docs.usesecuro.com/docs/deployment/docker/)
- **Timezone**: the day turns over at midnight in the application timezone, set in Admin Settings, with per-workspace overrides. [Details](https://docs.usesecuro.com/docs/features/workspaces/)
- **Attachment storage**: local disk by default, or a private S3-compatible bucket with `STORAGE_PROVIDER=s3`. [Guide](https://docs.usesecuro.com/docs/deployment/docker/#storing-attachments-in-s3)
- **Plugins**: community plugins from a catalog with `PLUGINS_ENABLED=true`; plugins with code also need the `plugins` Compose profile and `PLUGINS_RUNNER_URL`. [Guide](https://docs.usesecuro.com/docs/features/plugins/)
- **AI agents**: self-hosted assistants over your data, with tools, MCP servers, routines and memory, with `AGENTS_ENABLED=true`. [Guide](https://docs.usesecuro.com/docs/features/agents/)
- **Document reading**: PDF statements and receipt photos read by one of your AI providers, picked in the workspace settings. [Guide](https://docs.usesecuro.com/docs/features/agents/#document-reading)
- **Voice input**: dictate chat messages through a transcription model, turned on per workspace under **Voice input**. [Guide](https://docs.usesecuro.com/docs/features/agents/#voice-input)
- **Agent for what the rules miss**: with agents on, an agent can suggest or set the category no rule matched, chosen on the last line of the rules. ([ADR 0076](docs/adr/0076-an-agent-for-what-the-rules-miss.md))
- **Hosted instances**: `MANAGED_INSTANCE`, with `ACCOUNT_MANAGEMENT_URL` (account link), `MANAGED_ASSISTANT_*` (one assistant per workspace) and `MANAGED_CATEGORY_FALLBACK*`, is for operators running Securo as a service; see `.env.example`.

## AI-Assisted Development

Parts of this codebase were built with help of AI. All code is human-reviewed and no data leaves your environment.

Contributing with AI is welcome. We review the author, not the tool: whatever wrote the diff, you own its quality, its fit with where Securo is going, and everything that happens after it merges. See [Using AI](CONTRIBUTING.md#using-ai).

## Support Securo

Securo is free and open source, and it runs entirely on your own infrastructure. If it helps you, a coffee keeps development going:

<p align="center">
  <a href="https://www.buymeacoffee.com/usesecuro"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" width="160" alt="Buy Me a Coffee" /></a>
</p>

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and guidelines.

Not sure where to start, or want to talk something through first? [Book 15 minutes](https://cal.com/tassio/15min) — no agenda needed. Something broken, an idea, or just what you think of Securo, all welcome.

## License

This project is licensed under the [GNU Affero General Public License v3.0](LICENSE).

This means you can freely use, modify, and distribute this software, but any modifications — including when used as a network service (SaaS) — must also be released under the AGPL-3.0.
