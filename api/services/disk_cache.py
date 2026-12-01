from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import msgpack  # type: ignore
except Exception:  # pragma: no cover - exercised when the optional dependency is absent
    msgpack = None


CACHE_SCHEMA_VERSION = 1


def binary_cache_path(path: str | os.PathLike[str]) -> str:
    """Map the logical JSON cache name to its compact sibling."""
    raw = os.fspath(path)
    if raw.lower().endswith(".json"):
        return raw[:-5] + ".msgpack"
    return raw + ".msgpack"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _pack_payload(payload: Any) -> bytes:
    if msgpack is not None:
        return msgpack.packb(payload, use_bin_type=True)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")


def _unpack_payload(raw: bytes) -> Any:
    if msgpack is None:
        raise ValueError("msgpack_unavailable")
    return msgpack.unpackb(raw, raw=False, strict_map_key=False)


def _atomic_write(path: str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except OSError:
            pass


def _valid_envelope(value: Any, *, now: datetime | None = None) -> tuple[Any, dict[str, Any]] | None:
    if not isinstance(value, dict) or value.get("schema_version") != CACHE_SCHEMA_VERSION:
        return None
    payload = value.get("payload")
    checksum = str(value.get("checksum") or "")
    if checksum and hashlib.sha256(_pack_payload(payload)).hexdigest() != checksum:
        return None
    current = now or _now()
    expires_at = _parse_dt(value.get("expires_at"))
    if expires_at is not None and expires_at <= current:
        return None
    meta = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "created_at": value.get("created_at"),
        "expires_at": value.get("expires_at"),
        "cache_kind": value.get("cache_kind"),
        "format": "msgpack",
    }
    return payload, meta


def read_cache(
    path: str | os.PathLike[str],
    *,
    ttl_seconds: float | None = None,
) -> tuple[Any, dict[str, Any]] | None:
    """Read a versioned msgpack cache, falling back to the legacy JSON file."""
    logical = os.fspath(path)
    binary = binary_cache_path(logical)
    if msgpack is not None and os.path.isfile(binary):
        try:
            with open(binary, "rb") as handle:
                result = _valid_envelope(_unpack_payload(handle.read()))
            if result is not None:
                payload, meta = result
                if ttl_seconds is not None:
                    created_at = _parse_dt(meta.get("created_at"))
                    if created_at and (_now() - created_at).total_seconds() > max(0.0, float(ttl_seconds)):
                        return None
                return payload, meta
        except Exception:
            pass
    if not os.path.isfile(logical):
        return None
    try:
        with open(logical, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return None
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        expires_at = _parse_dt(meta.get("expires_at"))
        if expires_at is not None and expires_at <= _now():
            return None
        if ttl_seconds is not None:
            saved_at = _parse_dt(meta.get("saved_at") or payload.get("updated_at"))
            if saved_at and (_now() - saved_at).total_seconds() > max(0.0, float(ttl_seconds)):
                return None
        return payload, {"format": "json", "legacy": True}
    except Exception:
        return None


def write_cache(
    path: str | os.PathLike[str],
    payload: Any,
    *,
    ttl_seconds: float | None = None,
    cache_kind: str = "",
) -> str:
    """Atomically write msgpack when available, otherwise preserve JSON compatibility."""
    logical = os.fspath(path)
    now = _now()
    if msgpack is None:
        data = json.dumps(payload, ensure_ascii=False, indent=0, default=str).encode("utf-8") + b"\n"
        _atomic_write(logical, data)
        return logical
    expires_at = _iso(now + timedelta(seconds=max(0.0, float(ttl_seconds)))) if ttl_seconds is not None else None
    envelope = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "created_at": _iso(now),
        "expires_at": expires_at,
        "cache_kind": str(cache_kind or ""),
        "checksum": hashlib.sha256(_pack_payload(payload)).hexdigest(),
        "payload": payload,
    }
    target = binary_cache_path(logical)
    _atomic_write(target, msgpack.packb(envelope, use_bin_type=True))
    return target

