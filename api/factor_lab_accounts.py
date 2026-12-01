"""Resolve per-market Paper accounts while keeping legacy data in place."""
from pathlib import Path
from typing import Any

from api.factor_lab_paper import FactorLabPaperError, FactorLabPaperLedgerStore


PAPER_CURRENCIES = {"us": "USD", "hk": "HKD", "cn": "CNY"}


def _read_existing(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    value = FactorLabPaperLedgerStore._read_json(path)
    if not value:
        raise FactorLabPaperError(f"paper_account_legacy_corrupt:{path.name}")
    return value


def legacy_account_market(root: Path) -> str | None:
    ledger = _read_existing(root / "paper_ledger.json")
    config = _read_existing(root / "paper_worker_config.json")
    report = _read_existing(root / "paper_worker_report.json")
    markets = set()
    if ledger:
        if ledger.get("mode") != "paper":
            raise FactorLabPaperError("paper_account_legacy_mode_invalid")
        if ledger.get("market"):
            markets.add(ledger["market"])
        for row in (ledger.get("processed_handoffs") or {}).values():
            if row.get("market"):
                markets.add(row["market"])
        # Early ledgers did not always persist the market at the top level.
        for symbol in (ledger.get("positions") or {}):
            suffix = symbol.rsplit(".", 1)[-1].upper()
            market = {"US": "us", "HK": "hk", "SH": "cn", "SZ": "cn"}.get(suffix)
            if market:
                markets.add(market)
    if config and config.get("market"):
        markets.add(config["market"])
    if report and (report.get("session") or {}).get("market"):
        markets.add(report["session"]["market"])
    if len(markets) > 1 or markets - PAPER_CURRENCIES.keys():
        raise FactorLabPaperError("paper_account_legacy_market_conflict")
    if markets:
        return next(iter(markets))
    if ledger or config or report or (root / "paper_events.jsonl").exists():
        raise FactorLabPaperError("paper_account_legacy_market_unknown")
    return None


def paper_account(root: Path, market: str | None = None) -> tuple[Path, str]:
    if market is not None and market not in PAPER_CURRENCIES:
        raise FactorLabPaperError("invalid_market")
    legacy = legacy_account_market(root)
    selected = market or legacy or "us"
    # Keeping the original files and locks means an existing legacy worker
    # cannot race a copied ledger. No data is moved, duplicated or reset.
    return (root if selected == legacy else root / "paper_accounts" / selected), selected
