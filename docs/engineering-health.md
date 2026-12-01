# Engineering Health Checklist

This is a self-hosted trading workstation. Review changes in this order:

1. Application startup and recovery
2. Live-order safety and broker behavior
3. Backend and frontend module boundaries
4. Local secret and account-data handling
5. Dependency and license notices
6. Documentation encoding and accuracy

## Local verification

Run the repository's verification script before changing trading behavior:

```powershell
.\scripts\verify-local.ps1
```

Install development dependencies with `pip install -r requirements-dev.txt` when needed. The script runs the available Python checks and frontend type check.

## Live-order safety

The shared broker submit path supports `TRADE_KILL_SWITCH=1` (and `LIVE_TRADING_DISABLED=1`) to block submissions, and `TRADE_DRY_RUN=1` (and `LIVE_TRADING_DRY_RUN=1`) to return a synthetic order ID. Identical orders are deduplicated within `TRADE_IDEMPOTENCY_WINDOW_SECONDS` (default 20 seconds). The audit log defaults to `logs/trade_audit.jsonl`; local runtime output is ignored by Git.

Audit chains use a per-file process lock and local head checkpoint. The checkpoint detects later truncation or replacement, but an actor controlling the same machine could roll back both files. Export signed checkpoints to a separate trusted system when stronger tamper evidence is required. Damaged logs should remain available for explicit recovery; writers must not silently repair invalid records.

Order idempotency defaults to `data/trade/order_idempotency.sqlite3` and coordinates processes on one machine. Multi-host deployments need a shared transactional database before claiming cross-host deduplication.

## Runtime data

Keep broker credentials, account records, caches, ledgers, process state and logs outside version control. Store only placeholder values in tracked examples. Check new runtime paths with `git check-ignore -v <path>` and make sure corresponding example templates remain trackable.

## Backend boundaries

Keep `api/main.py` as the application composition root. Place business behavior in `api/services/`, `api/routers/`, `api/engine/` or broker adapters. Shared order submission checks belong in `api/services/trade_safety.py`.
