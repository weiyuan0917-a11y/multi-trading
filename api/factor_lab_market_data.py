"""Owner-scoped reference-market snapshots for Factor Lab.

The snapshot is deliberately separate from a stock-universe fetch.  It keeps
benchmark bars and their provenance immutable so beta and industry-relative
factors can be added without silently mixing a benchmark into the tradable
candidate universe.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.factor_lab import _bars_to_frame


DEFAULT_INDEX_SYMBOLS = {
    "us": ["SPY.US"],
    "hk": ["HSI.HK"],
    "cn": ["000001.SH"],
}


class FactorLabIndexStore:
    def __init__(self, root: str | Path):
        self.root = Path(root) / "index_snapshots"

    def _path(self, market: str, snapshot_id: str) -> Path:
        return self.root / str(market).lower() / f"{snapshot_id}.json"

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".factor_index_", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            Path(temporary).replace(path)
        finally:
            temporary_path = Path(temporary)
            if temporary_path.exists():
                temporary_path.unlink(missing_ok=True)

    def save(
        self,
        *,
        market: str,
        bars_by_symbol: dict[str, list[Any]],
        source: str = "longbridge_daily_kline_or_public_fallback",
    ) -> dict[str, Any]:
        generated_at = datetime.now(timezone.utc).isoformat()
        normalized: dict[str, list[dict[str, Any]]] = {}
        fields: dict[str, dict[str, Any]] = {}
        for symbol, bars in sorted(bars_by_symbol.items()):
            frame = _bars_to_frame(bars)
            rows = []
            for dt, row in frame.iterrows():
                rows.append({"date": dt.date().isoformat(), **{key: float(row[key]) for key in frame.columns}})
            if rows:
                normalized[str(symbol)] = rows
                fields[str(symbol)] = {
                    "rows": len(rows),
                    "first_date": rows[0]["date"],
                    "last_date": rows[-1]["date"],
                    "fields": list(frame.columns),
                }
        body = {
            "version": "factor_lab_index_v1",
            "market": str(market).lower(),
            "generated_at": generated_at,
            "source": source,
            "symbols": sorted(normalized),
            "bars": normalized,
            "field_coverage": fields,
        }
        digest = hashlib.sha256(json.dumps(body, ensure_ascii=True, sort_keys=True).encode("utf-8")).hexdigest()
        snapshot_id = f"idx-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{digest[:10]}"
        payload = {**body, "snapshot_id": snapshot_id, "artifact_hash": digest}
        self._write_json(self._path(str(market), snapshot_id), payload)
        self._write_json(self._path(str(market), "latest"), payload)
        return payload

    def latest(self, market: str) -> dict[str, Any] | None:
        path = self._path(str(market), "latest")
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            return payload if isinstance(payload, dict) else None
        except (OSError, ValueError):
            return None
