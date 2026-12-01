"""Build a read-only broker environment preflight for option strategy instances.

This report joins owner-scoped strategy configuration with the local account
registry. Default mode is read-only and does not create broker contexts or
probe the broker; explicit ``--probe`` may establish read-only quote/trade
contexts in the current process. It never changes a paper marker, starts a
worker, or submits an order. A configured credential is not treated as proof
that the account is paper or live.
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from api.brokers import capability_summary
from api.runtime_bridge import setup_account_detail, setup_longport_diagnostics
from api.services.account_registry import get_account_registry
from api.services.runtime_monitor_service import _paper_account_declared
from api.services.strategy_workspace_repository import StrategyWorkspaceRepository


_OWNER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,79}")


def _owner(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _OWNER_RE.fullmatch(normalized):
        raise ValueError("owner_required")
    return normalized


def _safe_account_row(row: dict[str, Any], detail: dict[str, Any] | None = None) -> dict[str, Any]:
    provider = str(row.get("broker_provider") or "").strip().lower()
    account = detail.get("account") if isinstance(detail, dict) else {}
    credentials = account.get("credentials") if isinstance(account, dict) else {}
    credentials = credentials if isinstance(credentials, dict) else {}
    configured_fields = sorted(key for key, value in credentials.items() if key.endswith("_configured") and bool(value))
    capability = capability_summary(provider)
    return {
        "account_id": row.get("account_id"),
        "broker_provider": provider,
        "is_default": bool(row.get("is_default")),
        "status": row.get("status"),
        "quote_ready": bool(row.get("quote_ready")),
        "trade_ready": bool(row.get("trade_ready")),
        "manual_disconnected": bool(row.get("manual_disconnected")),
        "last_error_present": bool(str(row.get("last_error") or "").strip()),
        "last_init_at": row.get("last_init_at"),
        "credentials_configured": bool(configured_fields),
        "configured_credential_fields": configured_fields,
        "option_auto_supported": bool(capability.get("option_auto_supported")),
        "capabilities": capability,
    }


def _diagnostic_summary(diagnostics: dict[str, Any]) -> dict[str, Any]:
    return {
        "owner_id": diagnostics.get("owner_id"),
        "owner_scoped": bool(diagnostics.get("owner_scoped")),
        "account_registered": bool(diagnostics.get("account_registered")),
        "default_account_id": diagnostics.get("default_account_id"),
        "broker_provider": diagnostics.get("broker_provider"),
        "quote_ctx_ready": bool(diagnostics.get("quote_ctx_ready")),
        "trade_ctx_ready": bool(diagnostics.get("trade_ctx_ready")),
        "probe": diagnostics.get("probe") if isinstance(diagnostics.get("probe"), dict) else {},
        "alert_level": diagnostics.get("alert_level"),
    }


def _instance_report(
    *,
    root: Path,
    owner: str,
    instance: str,
    accounts: list[dict[str, Any]],
    details: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    repo = StrategyWorkspaceRepository(root, owner, instance)
    config = repo.scoped(f"qqq_{instance}/live_worker_config.json", legacy_fallback=True)
    account_id = str(config.get("account_id") or "").strip()
    provider = str(config.get("broker_provider") or "").strip().lower()
    account = next((row for row in accounts if str(row.get("account_id") or "").strip() == account_id), None)
    account_detail = details.get(account_id) if account_id else None
    safe_account = _safe_account_row(account, account_detail) if account else None

    blockers: list[str] = []
    if not config:
        blockers.append("configuration_missing")
    if not account_id:
        blockers.append("account_binding_missing")
    elif account is None:
        blockers.append("account_not_registered")
    else:
        if not safe_account["credentials_configured"]:
            blockers.append("broker_credentials_incomplete")
        if not safe_account["quote_ready"] or not safe_account["trade_ready"]:
            blockers.append("broker_context_not_ready")
        if not safe_account["option_auto_supported"]:
            blockers.append("option_auto_not_supported")
    if not _paper_account_declared(config):
        blockers.append("paper_account_not_declared")

    # The local registry has no authoritative Longbridge paper/live identity.
    # Keep this false even when credentials and contexts are ready.
    blockers.append("broker_environment_unverified")
    return {
        "instance": instance,
        "configuration": {
            "present": bool(config),
            "account_id": account_id or None,
            "broker_provider": provider or None,
            "dry_run": config.get("dry_run") if config else None,
            "paper_declared": _paper_account_declared(config),
        },
        "account": safe_account,
        "broker_environment": {
            "status": "unverified",
            "verified": False,
            "source": "local_registry_and_configuration",
            "reason": "broker_environment_identity_not_exposed_by_local_registry",
        },
        "status": "blocked",
        "blockers": list(dict.fromkeys(blockers)),
        "repository_issues": list(repo.issues),
    }


def build_preflight(
    *,
    root: Path,
    owner_id: str,
    now: datetime | None = None,
    accounts: list[dict[str, Any]] | None = None,
    details: dict[str, dict[str, Any]] | None = None,
    diagnostics: dict[str, Any] | None = None,
    account_loader: Callable[[str, str], dict[str, Any]] | None = None,
    probe: bool = False,
) -> dict[str, Any]:
    root, owner = root.resolve(), _owner(owner_id)
    registry = get_account_registry() if accounts is None else None
    if diagnostics is None:
        diag = setup_longport_diagnostics(probe=probe, owner_id=owner)
    else:
        diag = diagnostics
    # Contexts are process-local. Refresh the registry after a probe so the
    # report reflects the ready state created in this same process.
    account_rows = accounts if accounts is not None else registry.list_accounts(owner_id=owner)
    if probe and registry is not None:
        account_rows = registry.list_accounts(owner_id=owner)
    safe_rows: list[dict[str, Any]] = []
    loaded_details = dict(details or {})
    loader = account_loader or setup_account_detail
    for row in account_rows:
        if not isinstance(row, dict):
            continue
        account_id = str(row.get("account_id") or "").strip()
        if account_id and account_id not in loaded_details:
            try:
                loaded_details[account_id] = loader(account_id, owner)
            except Exception:
                loaded_details[account_id] = {}
        safe_rows.append(_safe_account_row(row, loaded_details.get(account_id)))

    reference = now or datetime.now(timezone.utc)
    diag_probe = diag.get("probe") if isinstance(diag, dict) else {}
    probe_requested = bool(probe or (isinstance(diag_probe, dict) and diag_probe.get("requested")))
    diag_summary = _diagnostic_summary(diag if isinstance(diag, dict) else {})
    instances = [
        _instance_report(root=root, owner=owner, instance=instance, accounts=account_rows, details=loaded_details)
        for instance in ("0dte", "1dte")
    ]
    return {
        "schema": "strategy_workspace.broker_preflight.v1",
        "owner_id": owner,
        "generated_at": reference.isoformat(),
        "read_only": True,
        "broker_probe_requested": probe_requested,
        "broker_connection_verified": bool(diag_summary["quote_ctx_ready"] and diag_summary["trade_ctx_ready"]),
        "broker_account_verified": False,
        "end_to_end_accepted": False,
        "diagnostics": diag_summary,
        "accounts": safe_rows,
        "instances": instances,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--probe", action="store_true", help="建立一次只读 broker context 并记录连接结果")
    args = parser.parse_args()
    root = args.root.resolve()
    output = args.output.resolve()
    if not output.is_relative_to(root / "output"):
        parser.error("--output must be inside the repository output directory")
    report = build_preflight(root=root, owner_id=args.owner, probe=args.probe)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), "accounts": len(report["accounts"]),
                      "broker_probe_requested": report["broker_probe_requested"],
                      "broker_connection_verified": report["broker_connection_verified"], "broker_account_verified": False,
                      "end_to_end_accepted": False}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
