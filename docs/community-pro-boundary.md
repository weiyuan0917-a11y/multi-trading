# Public repository scope

This repository contains the self-hosted MultiTrading application, including research and backtesting code, broker connectors, account configuration, automated workers, and live-order functionality. The default API binding is local loopback. Deployments that change the bind address must add suitable network access controls.

The public source excludes end-user identity, device-session, product-license, payment, and subscription service implementations. It also excludes customer installer packages and local customer or developer data. Those exclusions do not remove broker integration or trading functionality from the public application.

Broker secrets and user-specific settings are values supplied by each operator at runtime. Keep them in an ignored .env file or an operating-system secret store. Do not commit credential values, local account records, logs, runtime state, or generated binaries.

The repository's Apache-2.0 license applies to source code as described in LICENSE. Third-party dependencies retain their own terms; see THIRD_PARTY_NOTICES.md. Product names and visual marks remain subject to NOTICE and TRADEMARKS.md.

Run scripts/check-community-boundary.ps1 -Strict before publishing. The gate checks the current working tree for excluded service modules, local data, installer artifacts, and common hard-coded credentials. It does not inspect Git history.
