# MultiTrading

MultiTrading is a self-hosted platform for market data, quantitative research, backtesting, and automated trading. The public source includes broker connectors, account configuration, simulation workflows, and live-trading routes. It is intended to run under the operator's control on their own machine or server.

The project includes market-data collection, stock and options research, strategy development, backtests, risk controls, worker processes, a web interface, and MCP tools. Supported features depend on the configured data providers and broker SDKs.

## Run locally

Use Python 3.11 or newer and Node.js. From the repository root:

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt
    .venv\Scripts\python scripts/run_api.py

In another terminal:

    cd frontend
    npm install
    npm run dev

The API and web interface use local loopback addresses by default. Keep broker credentials and provider keys in an untracked local .env file or the operating system's secret store. Do not commit account data, tokens, logs, runtime state, or generated build output.

Before enabling a broker connection, review that provider's trading environment and order permissions. Verify settings in a simulation account first. Live orders may be submitted or cancelled by the running application; keep the API bound to localhost unless you have added network access controls appropriate for your deployment.

## Configuration

Copy .env.example to .env and fill only the settings required for your providers. The example contains blank values. The repository ignores local environment files and runtime account data.

Backend startup options are documented in scripts/README.md. Frontend dependencies and commands are in frontend/package.json. Optional integrations may require additional packages or provider-side setup.

## Documentation / 文档

See [docs/module-reference.md](docs/module-reference.md) for a detailed Chinese and English guide to the repository modules, their responsibilities, and how they work together. The existing feature matrix is in [docs/功能实现矩阵.md](docs/功能实现矩阵.md).

## Security and release checks

Before publishing changes, run:

    ./scripts/check-community-boundary.ps1 -Strict
    python -m pytest -q tests

The release check rejects excluded identity and commercial-service modules, local account data, installer artifacts, and detected credential values. It does not inspect Git history, so rotate any credential that may have been committed in an earlier revision.

See docs/community-pro-boundary.md and docs/community-hardening-checklist.md for the public repository scope and release checklist. Report security issues through the private contact channel listed in SECURITY.md.

## License

Copyright 2026 Multi-Trading contributors. Source code is released under Apache License 2.0; see LICENSE. Project names and logos remain subject to NOTICE and TRADEMARKS.md. Third-party software notices are in THIRD_PARTY_NOTICES.md.
