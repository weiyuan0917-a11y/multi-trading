import json
import os
import sys
import threading
from datetime import datetime
from typing import Any, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
METRIC_FILE = os.path.join(ROOT, "logs", "auto_trader_metrics.jsonl")
TEST_METRIC_FILE = os.path.join(ROOT, "logs", "auto_trader_metrics.test.jsonl")
_LOCK = threading.RLock()
_MAX_METRIC_FILE_BYTES = max(
    1 * 1024 * 1024,
    int(os.getenv("MULTITRADING_METRICS_MAX_MB", "50") or "50") * 1024 * 1024,
)


def _metric_file() -> str:
    """Keep unit-test scans out of the customer-facing production metric stream."""
    explicit = str(os.getenv("MULTITRADING_METRICS_FILE") or "").strip()
    if explicit:
        return explicit
    is_test_runtime = bool(
        os.getenv("PYTEST_CURRENT_TEST")
        or os.getenv("MULTITRADING_TEST_MODE")
        or "pytest" in sys.modules
        or "unittest" in sys.modules
    )
    return TEST_METRIC_FILE if is_test_runtime else METRIC_FILE


def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def emit_metric(
    event: str,
    ok: bool = True,
    elapsed_ms: Optional[float] = None,
    tags: Optional[dict[str, Any]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> None:
    try:
        payload: dict[str, Any] = {
            "ts": datetime.now().isoformat(),
            "event": str(event),
            "ok": bool(ok),
        }
        if elapsed_ms is not None:
            payload["elapsed_ms"] = round(float(elapsed_ms), 3)
        if tags:
            payload["tags"] = dict(tags)
        if extra:
            payload["extra"] = dict(extra)
        line = json.dumps(payload, ensure_ascii=False, default=str)
        with _LOCK:
            target = _metric_file()
            _ensure_parent(target)
            try:
                if os.path.exists(target) and os.path.getsize(target) >= _MAX_METRIC_FILE_BYTES:
                    backup = f"{target}.1"
                    if os.path.exists(backup):
                        os.remove(backup)
                    os.replace(target, backup)
            except Exception:
                pass
            with open(target, "a", encoding="utf-8") as f:
                f.write(line)
                f.write("\n")
    except Exception:
        # 指标写入不能影响主链路。
        pass


def read_recent_metrics(limit: int = 200, event: Optional[str] = None) -> list[dict[str, Any]]:
    n = max(1, min(2000, int(limit)))
    with _LOCK:
        target = _metric_file()
        if not os.path.exists(target):
            return []
        try:
            with open(target, "rb") as f:
                f.seek(0, os.SEEK_END)
                position = f.tell()
                chunks: list[bytes] = []
                newline_count = 0
                while position > 0 and newline_count <= n * 4:
                    step = min(64 * 1024, position)
                    position -= step
                    f.seek(position)
                    chunk = f.read(step)
                    chunks.append(chunk)
                    newline_count += chunk.count(b"\n")
                lines = b"".join(reversed(chunks)).decode("utf-8", errors="ignore").splitlines()
        except Exception:
            return []
    out: list[dict[str, Any]] = []
    expected = str(event).strip() if event else ""
    for raw in reversed(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if not isinstance(row, dict):
            continue
        if expected and str(row.get("event", "")) != expected:
            continue
        out.append(row)
        if len(out) >= n:
            break
    out.reverse()
    return out
