# Public release checklist

Use this checklist before publishing a release. The repository includes live broker connections and order operations, so review both source changes and the exact runtime configuration that will ship.

## Source scope

- Keep end-user identity, device-session, product-license, payment, and subscription service modules out of this repository.
- Keep customer installers, payment QR assets, compiled customer bundles, and release signing material out of the tree.
- Broker connectors, broker account configuration, strategy workers, live order routes, and trading MCP tools are part of the public application.
- Keep the default API binding on 127.0.0.1. Document any deliberate change to the network exposure.

## Local data and credentials

- Do not include .env files, private keys, tokens, webhook credentials, account records, owner data, audit exports, database files, logs, or worker runtime files.
- Keep configuration examples blank or use unmistakable placeholders. Review test fixtures for realistic credentials before release.
- Do not include local MCP client configuration because it can contain machine paths, owner identifiers, or confirmation tokens. Publish only reusable examples.
- Review staged and untracked files, including hidden files, before creating a commit.

## Verify the release candidate

From the repository root, run:

    ./scripts/check-community-boundary.ps1 -Strict
    python -m pytest -q tests

The strict boundary scan skips files protected by `.gitignore`, such as local account credentials and caches, while still checking tracked files. Do not force-add local secrets or runtime data.

Then review the complete diff and confirm the app starts with the documented dependencies. If any credential was ever committed, revoke or rotate it; the release checker does not inspect Git history.
