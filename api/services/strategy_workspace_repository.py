"""Read-only legacy repository for the option strategy relationship graph.

No directory creation, fallback config repair, broker calls or worker controls.
IDs are deterministic migration identities, not a claim of durable migration.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any


class StrategyWorkspaceError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def mapping_id(kind: str, *parts: Any) -> str:
    raw = json.dumps(["strategy_workspace.legacy.v1", kind, *parts], ensure_ascii=False, sort_keys=True, allow_nan=False)
    return f"{kind}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"


def object_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def object_rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _invalid_constant(value: str) -> None:
    raise ValueError(f"non_finite_json:{value}")


class StrategyWorkspaceRepository:
    def __init__(self, root: Path, owner_id: str, instance: str) -> None:
        # Reject malformed identities instead of normalizing distinct IDs to one path.
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,79}", owner_id):
            raise StrategyWorkspaceError("owner_required")
        if instance not in {"0dte", "1dte"}:
            raise StrategyWorkspaceError("unsupported_instance")
        self.root = root.resolve()
        self.owner = owner_id
        self.instance = instance
        self.directory = self.root / "data" / "owners" / owner_id
        self.plan_id = mapping_id("plan", owner_id, instance, "default")
        self.issues: list[dict[str, str]] = []

    def issue(self, code: str, source: str) -> None:
        value = {"code": code, "source": source}
        if value not in self.issues:
            self.issues.append(value)

    def _read(self, path: Path, boundary: Path) -> dict[str, Any]:
        source = path.relative_to(self.root).as_posix()
        try:
            # Including the owner directory itself: junctions must not alias another owner.
            if boundary.resolve() != boundary or not path.resolve().is_relative_to(boundary):
                self.issue("path_outside_scope", source)
                return {}
            if not path.is_file():
                return {}
            value = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_invalid_constant)
            if not isinstance(value, dict):
                raise ValueError("object_required")
            # Also catch exponent overflows accepted by Python's JSON parser.
            json.dumps(value, allow_nan=False)
            return value
        except (OSError, ValueError, RecursionError):
            self.issue("source_unreadable", source)
            return {}

    def owned(self, value: dict[str, Any], *, scoped: bool) -> bool:
        owner = value.get("owner_id")
        return owner == self.owner or (scoped and owner in (None, ""))

    def scoped(self, relative: str, *, legacy_fallback: bool = False) -> dict[str, Any]:
        path = self.directory / relative
        scoped = True
        boundary = self.directory
        if not path.exists() and legacy_fallback:
            path, boundary, scoped = self.root / "data" / relative, self.root / "data", False
        row = self._read(path, boundary)
        if row and (not self.owned(row, scoped=scoped) or row.get("instance", self.instance) != self.instance):
            self.issue("record_scope_mismatch", relative)
            return {}
        return row

    def records(self, filename: str, key: str) -> list[dict[str, Any]]:
        relative = f"agent_strategy_lab/{filename}"
        path = self.directory / relative
        scoped = path.exists()
        if not scoped:
            path = self.root / "data" / relative
        value = self._read(path, self.directory if scoped else self.root / "data")
        if value and not self.owned(value, scoped=True):
            self.issue("record_scope_mismatch", relative)
            return []
        rows = value.get(key, [])
        if not isinstance(rows, list):
            self.issue("source_unreadable", relative)
            return []
        return [row for row in object_rows(rows) if self.owned(row, scoped=scoped) and row.get("instance") == self.instance]

    def runs(self) -> list[dict[str, Any]]:
        rows = self.records("runs.json", "runs")
        directory = self.directory / "agent_strategy_lab" / "plan_runs"
        if directory.resolve().is_relative_to(self.directory) and self.directory.resolve() == self.directory:
            for path in sorted(directory.glob("*.json")):
                row = self._read(path, self.directory)
                if row and self.owned(row, scoped=False) and row.get("instance") == self.instance:
                    rows.append(row)
        indexed: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()
        for row in rows:
            run_id = row.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                self.issue("run_id_missing", "runs")
                continue
            request = object_value(row.get("request"))
            if not self.owned(request, scoped=True) or request.get("instance", self.instance) != self.instance:
                self.issue("record_scope_mismatch", run_id)
                continue
            if run_id in indexed and indexed[run_id] != row:
                conflicts.add(run_id)
                self.issue("run_identity_conflict", run_id)
            indexed[run_id] = row
        return sorted((row for key, row in indexed.items() if key not in conflicts),
                      key=lambda row: (str(row.get("created_at") or ""), row["run_id"]), reverse=True)

    def runtime_records(self) -> list[dict[str, Any]]:
        result = []
        directory = self.directory / "worker_instances"
        if directory.resolve().is_relative_to(self.directory) and self.directory.resolve() == self.directory:
            for path in sorted(directory.glob("*/instance.json")):
                manifest = self._read(path, self.directory)
                if not self.owned(manifest, scoped=False) or manifest.get("worker_type") != f"qqq_{self.instance}":
                    continue
                runtime = self._read(path.parent / "runtime.json", self.directory)
                if runtime and (not self.owned(runtime, scoped=False) or any(runtime.get(k) != manifest.get(k) for k in ("account_id", "broker_provider"))):
                    self.issue("runtime_scope_mismatch", path.parent.name)
                    runtime = {}
                result.append({"manifest": manifest, "runtime": runtime})
        legacy = self._read(self.root / f".qqq_{self.instance}_live_worker.runtime.json", self.root)
        if legacy and self.owned(legacy, scoped=False) and not any(
            item["manifest"].get("account_id") == legacy.get("account_id")
            and item["manifest"].get("broker_provider") == legacy.get("broker_provider") for item in result
        ):
            result.append({"manifest": {}, "runtime": legacy})
        return result
