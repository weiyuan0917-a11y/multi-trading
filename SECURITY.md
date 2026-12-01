# Security

## Local configuration and credentials

Keep broker credentials, market-data keys, webhook secrets, and personal account data outside Git. Copy .env.example to the ignored .env file or use the operating system's secret store. Never paste secret values into issues, pull requests, logs, or diagnostic reports.

The API binds to loopback by default. Live trading endpoints can submit or cancel orders through configured broker adapters. Do not expose the API directly to a public network. If remote access is required, put it behind network access controls and a properly configured TLS reverse proxy, and review the broker permissions available to the process.

Run scripts/check-community-boundary.ps1 -Strict before preparing a public release. The checker scans the working tree for excluded paths, local data, installer artifacts, and common hard-coded credential patterns. It does not scan Git history or replace credential rotation.

## Reporting a vulnerability

Please report security issues privately to the project maintainer using the contact details in the repository profile. Do not include live credentials or personal account data in the report. If a credential has been exposed, revoke or rotate it with the provider immediately.
