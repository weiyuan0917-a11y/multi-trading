from __future__ import annotations

import json
import os
import threading
import uuid
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from typing import Any


UTC = timezone.utc
LOCAL_OPTION_HISTORY_DIR = Path("data") / "qqq_0dte" / "real_option_history"
LOCAL_KLINE_DIR = Path("data") / "klines"
_FILE_WRITE_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _configured_base_url() -> tuple[str, str]:
    for env_name in ("QQQ_CLOUD_COLLECTOR_BASE_URL", "LONGPORT_GATEWAY_BASE_URL"):
        value = str(os.getenv(env_name) or "").strip().rstrip("/")
        if value:
            return value, env_name
    return "", ""


def _timeout_seconds() -> float:
    try:
        return max(1.0, min(30.0, float(os.getenv("QQQ_CLOUD_COLLECTOR_TIMEOUT_SECONDS") or "6")))
    except Exception:
        return 6.0


def _read_token() -> str:
    for env_name in (
        "QQQ_CLOUD_COLLECTOR_READ_TOKEN",
        "QQQ_CLOUD_COLLECTOR_TOKEN",
        "LONGPORT_GATEWAY_READ_TOKEN",
        "LONGPORT_GATEWAY_TOKEN",
    ):
        value = str(os.getenv(env_name) or "").strip()
        if value:
            return value
    return ""


def _mask_host(host: str) -> str:
    raw = str(host or "").strip()
    if not raw:
        return ""
    try:
        parsed = ip_address(raw)
        if parsed.is_loopback or parsed.is_private:
            return raw
        if parsed.version == 4:
            parts = raw.split(".")
            return f"{parts[0]}.{parts[1]}.*.*" if len(parts) == 4 else raw
        text = parsed.compressed
        return f"{text[:6]}***"
    except Exception:
        pass

    parts = raw.split(".")
    if len(parts) <= 2:
        return f"{raw[:2]}***" if len(raw) > 4 else raw
    return f"{parts[0][:2]}***.{'.'.join(parts[-2:])}"


def _mask_base_url(base_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(base_url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        masked = _mask_host(host)
        netloc = f"{masked}{port}" if masked else parsed.netloc
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
    except Exception:
        return ""


def _is_self_backend_url(base_url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(base_url)
        host = str(parsed.hostname or "").lower()
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
        return host in {"127.0.0.1", "localhost", "::1"} and port == 8010
    except Exception:
        return False


def _json_get(base_url: str, path: str, *, params: dict[str, Any] | None = None, timeout: float | None = None) -> tuple[dict[str, Any] | None, str | None, int | None]:
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    url = f"{base_url}{path}{query}"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Accept", "application/json")
    token = _read_token()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("X-Api-Key", token)

    started = datetime.now(UTC)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or _timeout_seconds())) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            elapsed_ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
            data = json.loads(raw) if raw else {}
            if isinstance(data, dict):
                return data, None, elapsed_ms
            return None, "response_not_json_object", elapsed_ms
    except urllib.error.HTTPError as exc:
        elapsed_ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
        try:
            detail = exc.read().decode("utf-8", errors="ignore").strip()
        except Exception:
            detail = ""
        suffix = f": {detail[:240]}" if detail else ""
        return None, f"http_{int(getattr(exc, 'code', 0) or 0)}{suffix}", elapsed_ms
    except Exception as exc:
        elapsed_ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
        return None, str(exc), elapsed_ms


def _json_post(base_url: str, path: str, *, params: dict[str, Any] | None = None, timeout: float | None = None) -> tuple[dict[str, Any] | None, str | None, int | None]:
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    req = urllib.request.Request(f"{base_url}{path}{query}", data=b"{}", method="POST")
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    token = _read_token()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("X-Api-Key", token)
    started = datetime.now(UTC)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or _timeout_seconds())) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
            return (data if isinstance(data, dict) else None), None, int((datetime.now(UTC) - started).total_seconds() * 1000)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore").strip()
        return None, f"http_{int(exc.code)}{f': {detail[:240]}' if detail else ''}", int((datetime.now(UTC) - started).total_seconds() * 1000)
    except Exception as exc:
        return None, str(exc), int((datetime.now(UTC) - started).total_seconds() * 1000)


def _repo_root(root: Path | None = None) -> Path:
    return Path(root) if root is not None else Path(__file__).resolve().parents[2]


def _local_option_history_dir(root: Path | None = None) -> Path:
    return _repo_root(root) / LOCAL_OPTION_HISTORY_DIR


def _local_kline_cache_path(root: Path | None, symbol: str, kline: str, days: int) -> Path:
    stem = str(symbol or "QQQ.US").strip().upper().replace(".", "_").replace("-", "_")
    return _repo_root(root) / LOCAL_KLINE_DIR / f"{stem}__{str(kline).lower()}__d{int(days)}.json"


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with _FILE_WRITE_LOCK:
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_local_option_history_summary(root: Path | None = None) -> dict[str, Any]:
    directory = _local_option_history_dir(root)
    manifest = _read_json_file(directory / "manifest.json")
    files = manifest.get("files") if isinstance(manifest.get("files"), list) else []
    rows = [item for item in files if isinstance(item, dict)]
    # Prefer the files physically present on disk over a stale manifest.  This
    # keeps the data-quality panel aligned with the replay loader when a later
    # sync or collector process added days without rewriting the manifest.
    disk_rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*__QQQ_US__0dte__1m.json")) if directory.exists() else []:
        payload = _read_json_file(path)
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        symbols = payload.get("symbols") if isinstance(payload.get("symbols"), dict) else {}
        expiry = str(meta.get("expiry") or path.name[:10])[:10]
        if len(expiry) != 10:
            continue
        disk_rows.append(
            {
                "expiry": expiry,
                "file": path.name,
                "symbol_count": len(symbols),
                "bar_count": sum(len(items) for items in symbols.values() if isinstance(items, list)),
                "source": "cloud_collector",
            }
        )
    if disk_rows:
        rows = disk_rows
    dates = sorted(str(item.get("expiry") or "") for item in rows if str(item.get("expiry") or ""))
    local_db: dict[str, Any] = {}
    try:
        from api.services.qqq_0dte_option_history import local_option_history_summary

        local_db = local_option_history_summary(root, underlying="QQQ.US")
    except Exception:
        local_db = {}
    local_db_files = local_db.get("files") if isinstance(local_db.get("files"), list) else []
    local_dates = {
        str(item.get("expiry") or "")[:10]
        for item in local_db_files
        if isinstance(item, dict) and str(item.get("expiry") or "")
    }
    cloud_dates = set(dates)
    all_dates = sorted(cloud_dates | local_dates)
    if local_dates and cloud_dates:
        source = "local_quote_db_primary+cloud_archive_fallback"
    elif local_dates:
        source = "local_quote_db_primary"
    else:
        source = manifest.get("source") or ("cloud_archive" if cloud_dates else None)
    cloud_by_date = {
        str(item.get("expiry") or "")[:10]: item
        for item in rows
        if isinstance(item, dict) and str(item.get("expiry") or "")
    }
    local_by_date = {
        str(item.get("expiry") or "")[:10]: item
        for item in local_db_files
        if isinstance(item, dict) and str(item.get("expiry") or "")
    }
    selected_by_date = {**cloud_by_date, **local_by_date}
    return {
        "available": bool(all_dates),
        "path": str(directory),
        "days": len(all_dates),
        "start_date": all_dates[0] if all_dates else None,
        "end_date": all_dates[-1] if all_dates else None,
        "cloud_archive_days": len(cloud_dates),
        "local_quote_db_days": len(local_dates),
        "option_symbol_count": sum(int(item.get("symbol_count") or 0) for item in selected_by_date.values()),
        "bar_count": sum(int(item.get("bar_count") or 0) for item in selected_by_date.values()),
        "synced_at": manifest.get("synced_at"),
        "source": source,
        "local_quote_db_path": local_db.get("path"),
        "local_quote_db_stale_bar_count": int(local_db.get("stale_bar_count") or 0),
        "files": rows[-12:],
        "local_quote_db_files": local_db.get("files") or [],
    }


def _normalize_option_history_payload(value: Any, *, symbol: str, expiry: str) -> dict[str, Any]:
    data = value if isinstance(value, dict) else {}
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    symbols = data.get("symbols") if isinstance(data.get("symbols"), dict) else {}
    if str(meta.get("underlying") or "").upper() != symbol or str(meta.get("expiry") or "") != expiry or not symbols:
        raise ValueError("invalid_option_history_payload")
    return data


def _download_option_history_day(base_url: str, symbol: str, expiry: str) -> dict[str, Any]:
    exported, export_error, _ = _json_get(base_url, "/collector/options/history-file", params={"symbol": symbol, "expiry": expiry}, timeout=30)
    if not export_error and isinstance(exported, dict):
        return _normalize_option_history_payload(exported.get("data"), symbol=symbol, expiry=expiry)

    summary, summary_error, _ = _json_get(base_url, "/collector/options/klines", params={"symbol": symbol, "expiry": expiry}, timeout=20)
    if summary_error or not isinstance(summary, dict):
        raise RuntimeError(summary_error or "option_history_summary_failed")
    option_symbols = [str(item.get("option_symbol") or "").upper() for item in summary.get("symbols") or [] if isinstance(item, dict)]
    option_symbols = [item for item in option_symbols if item]
    if not option_symbols:
        raise RuntimeError("option_history_empty")

    def load_symbol(option_symbol: str) -> tuple[str, list[dict[str, Any]]]:
        payload, error, _ = _json_get(
            base_url,
            "/collector/options/klines",
            params={"symbol": symbol, "expiry": expiry, "option_symbol": option_symbol, "limit": 2000},
            timeout=20,
        )
        if error or not isinstance(payload, dict):
            raise RuntimeError(error or f"option_history_failed:{option_symbol}")
        items = payload.get("items") if isinstance(payload.get("items"), list) else []
        return option_symbol, [item for item in items if isinstance(item, dict)]

    symbols: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(load_symbol, option_symbol) for option_symbol in option_symbols]
        for future in as_completed(futures):
            option_symbol, items = future.result()
            if items:
                symbols[option_symbol] = items
    return {
        "meta": {
            **(summary.get("meta") if isinstance(summary.get("meta"), dict) else {}),
            "underlying": symbol,
            "expiry": expiry,
            "kline": "1m",
            "downloaded_at": _now_iso(),
            "download_source": "collector_options_klines_fallback",
        },
        "symbols": symbols,
    }


def _sync_underlying_kline_history_to_local(
    base_url: str,
    *,
    root: Path | None,
    symbol: str,
    kline: str = "1m",
    days: int = 180,
) -> dict[str, Any]:
    requested_days = max(1, min(3650, int(days)))
    payload, error, _ = _json_get(
        base_url,
        "/internal/longport/history-bars",
        params={"symbol": symbol, "kline": kline, "days": requested_days, "fresh": "true"},
        timeout=90,
    )
    if error or not isinstance(payload, dict):
        raise RuntimeError(error or "cloud_underlying_history_failed")
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    if not items:
        raise RuntimeError(str(payload.get("error") or "cloud_underlying_history_empty"))
    cache_path = _local_kline_cache_path(root, symbol, kline, requested_days)
    _write_json_atomic(cache_path, payload)
    dates = sorted({str(item.get("date") or "")[:10] for item in items if isinstance(item, dict) and len(str(item.get("date") or "")) >= 10})
    return {
        "ok": True,
        "file": cache_path.name,
        "bar_count": len(items),
        "day_count": len(dates),
        "date_range": [dates[0], dates[-1]] if dates else [],
        "source": payload.get("source") or "qqq_cloud_collector",
    }


def sync_option_history_to_local(
    *,
    root: Path | None = None,
    symbol: str = "QQQ.US",
    max_days: int = 60,
    refresh_today: bool = False,
) -> dict[str, Any]:
    base_url, source_env = _configured_base_url()
    if not base_url:
        raise RuntimeError("cloud_collector_not_configured")
    sym = str(symbol or "QQQ.US").strip().upper() or "QQQ.US"
    snapshot_error: str | None = None
    if refresh_today:
        _, snapshot_error, _ = _json_post(base_url, "/collector/options/snapshot", params={"symbol": sym}, timeout=30)
    cache, cache_error, _ = _json_get(base_url, "/cache/status", timeout=20)
    if cache_error or not isinstance(cache, dict):
        raise RuntimeError(cache_error or "cloud_option_cache_status_failed")
    remote_files = cache.get("option_files") if isinstance(cache.get("option_files"), list) else []
    selected = [
        item
        for item in remote_files
        if isinstance(item, dict) and str(item.get("underlying") or "").upper() == sym and str(item.get("expiry") or "")
    ]
    selected.sort(key=lambda item: str(item.get("expiry") or ""))
    selected = selected[-max(1, min(120, int(max_days or 60))):]
    if not selected:
        raise RuntimeError("cloud_option_history_not_available")

    directory = _local_option_history_dir(root)
    existing_manifest = _read_json_file(directory / "manifest.json")
    manifest_files = existing_manifest.get("files") if isinstance(existing_manifest.get("files"), list) else []
    manifest_by_expiry = {
        str(item.get("expiry")): item
        for item in manifest_files
        if isinstance(item, dict) and str(item.get("expiry") or "")
    }
    existing_dates = {
        path.name.split("__", 1)[0]
        for path in directory.glob("*__0dte__1m.json")
        if path.is_file() and len(path.name) >= 10
    }
    newest_remote_expiry = str(selected[-1].get("expiry") or "")
    pending = [item for item in selected if str(item.get("expiry") or "") not in existing_dates]
    if refresh_today and newest_remote_expiry:
        pending = [item for item in selected if str(item.get("expiry") or "") not in existing_dates or str(item.get("expiry") or "") == newest_remote_expiry]
    saved: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for item in pending:
        expiry = str(item.get("expiry"))
        try:
            payload = _download_option_history_day(base_url, sym, expiry)
            symbols = payload.get("symbols") if isinstance(payload.get("symbols"), dict) else {}
            bar_count = sum(len(rows) for rows in symbols.values() if isinstance(rows, list))
            file_name = f"{expiry}__{sym.replace('.', '_')}__0dte__1m.json"
            _write_json_atomic(directory / file_name, payload)
            saved_row = {"expiry": expiry, "file": file_name, "symbol_count": len(symbols), "bar_count": bar_count}
            saved.append(saved_row)
            manifest_by_expiry[expiry] = saved_row
        except Exception as exc:
            errors.append({"expiry": expiry, "error": str(exc)})

    manifest = {
        "schema": "qqq_0dte.real_option_history.v1",
        "source": "cloud_collector",
        "source_env": source_env,
        "symbol": sym,
        "synced_at": _now_iso(),
        "files": [manifest_by_expiry[key] for key in sorted(manifest_by_expiry)],
    }
    _write_json_atomic(directory / "manifest.json", manifest)
    underlying_sync: dict[str, Any] | None = None
    underlying_error: str | None = None
    try:
        underlying_sync = _sync_underlying_kline_history_to_local(
            base_url,
            root=root,
            symbol=sym,
            kline="1m",
            days=180,
        )
    except Exception as exc:
        underlying_error = str(exc)
    return {
        "ok": bool(saved),
        "action": "refresh_and_download" if refresh_today else "download",
        "source_env": source_env,
        "downloaded_days": len(saved),
        "already_present_days": len(selected) - len(pending),
        "failed_days": len(errors),
        "snapshot_error": snapshot_error,
        "underlying_sync": underlying_sync,
        "underlying_error": underlying_error,
        "errors": errors,
        "local_history": get_local_option_history_summary(root),
    }


def _parse_dt(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except Exception:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _age_seconds(value: Any) -> int | None:
    dt = _parse_dt(value)
    if dt is None:
        return None
    return max(0, int((datetime.now(UTC) - dt).total_seconds()))


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _file_name(path_value: Any) -> str:
    text = str(path_value or "").replace("\\", "/")
    return text.rsplit("/", 1)[-1] if text else ""


def _summarize_cache(cache: dict[str, Any] | None) -> dict[str, Any]:
    data = _as_dict(cache)
    files = [_as_dict(item) for item in _as_list(data.get("files"))]
    option_files = [_as_dict(item) for item in _as_list(data.get("option_files"))]

    def file_summary(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "file": _file_name(item.get("file")),
            "symbol": item.get("symbol") or item.get("underlying"),
            "kline": item.get("kline"),
            "days": item.get("days"),
            "count": item.get("count"),
            "symbol_count": item.get("symbol_count"),
            "saved_at": item.get("saved_at"),
            "age_seconds": _age_seconds(item.get("saved_at")),
        }

    recent_files = sorted(files, key=lambda x: str(x.get("saved_at") or ""), reverse=True)[:5]
    recent_option_files = sorted(option_files, key=lambda x: str(x.get("saved_at") or ""), reverse=True)[:5]
    return {
        "ok": bool(data.get("ok")) if data else False,
        "files_count": len(files),
        "option_files_count": len(option_files),
        "recent_files": [file_summary(item) for item in recent_files],
        "recent_option_files": [file_summary(item) for item in recent_option_files],
    }


def _status_from(
    *,
    configured: bool,
    health_ok: bool,
    quote_age: int | None,
    option_enabled: bool,
    option_age: int | None,
    errors: list[dict[str, str]],
) -> str:
    if not configured:
        return "not_configured"
    if not health_ok:
        return "offline"
    if errors:
        return "degraded"
    if quote_age is not None and quote_age > 180:
        return "stale"
    if option_enabled and option_age is not None and option_age > 240:
        return "stale"
    return "online"


def get_cloud_collector_status() -> dict[str, Any]:
    base_url, source_env = _configured_base_url()
    checked_at = _now_iso()
    configured = bool(base_url)
    if configured and _is_self_backend_url(base_url):
        return {
            "ok": True,
            "configured": True,
            "status": "misconfigured",
            "source_env": source_env,
            "base_url_masked": _mask_base_url(base_url),
            "checked_at": checked_at,
            "read_only": True,
            "errors": [
                {
                    "scope": "config",
                    "message": f"{source_env} points to the local backend port 8010, not the cloud collector.",
                }
            ],
        }

    if not configured:
        return {
            "ok": True,
            "configured": False,
            "status": "not_configured",
            "source_env": "",
            "base_url_masked": "",
            "checked_at": checked_at,
            "read_only": True,
            "errors": [],
        }

    errors: list[dict[str, str]] = []
    timeout = _timeout_seconds()
    health, health_error, health_latency_ms = _json_get(base_url, "/health", timeout=timeout)
    if health_error:
        errors.append({"scope": "health", "message": health_error})

    health_data = _as_dict(health)
    runtime = _as_dict(health_data.get("runtime"))
    options_config = _as_dict(health_data.get("options"))
    background_history = _as_dict(health_data.get("background_history"))
    latest_quote = _as_dict(runtime.get("last_quote"))
    latest_option_poll = _as_dict(runtime.get("last_option_poll"))
    latest_option_skip = _as_dict(runtime.get("last_option_skip"))
    credentials = _as_dict(health_data.get("credentials"))

    system: dict[str, Any] | None = None
    option_latest: dict[str, Any] | None = None
    option_quality: dict[str, Any] | None = None
    cache: dict[str, Any] | None = None
    if health_data:
        symbol = health_data.get("symbol") or "QQQ.US"
        # The monitor has a 12 second browser timeout.  Probe secondary details
        # concurrently and keep each probe short so a slow cache cannot block the page.
        probe_timeout = min(timeout, 3.0)
        probes = {
            "system": ("/system/status", None),
            "options_latest": ("/collector/options/latest", {"symbol": symbol, "limit": 12}),
            "options_quality": ("/collector/options/quality", {"symbol": symbol}),
            "cache": ("/cache/status", None),
        }
        probe_results: dict[str, tuple[dict[str, Any] | None, str | None]] = {}
        with ThreadPoolExecutor(max_workers=len(probes)) as executor:
            futures = {
                executor.submit(_json_get, base_url, path, params=params, timeout=probe_timeout): name
                for name, (path, params) in probes.items()
            }
            for future in as_completed(futures):
                name = futures[future]
                try:
                    data, error, _ = future.result()
                except Exception as exc:
                    data, error = None, str(exc)
                probe_results[name] = (data, error)

        system, system_error = probe_results.get("system", (None, "probe_missing"))
        option_latest, option_latest_error = probe_results.get("options_latest", (None, "probe_missing"))
        option_quality, option_quality_error = probe_results.get("options_quality", (None, "probe_missing"))
        cache, cache_error = probe_results.get("cache", (None, "probe_missing"))
        for scope, error, ignored_prefix in (
            ("system", system_error, "http_404"),
            ("options_latest", option_latest_error, "http_400"),
            # Older collectors do not expose quality yet; keep their monitor compatible.
            ("options_quality", option_quality_error, "http_404"),
            ("cache", cache_error, "http_404"),
        ):
            if error and not error.startswith(ignored_prefix):
                errors.append({"scope": scope, "message": error})

    quote_updated_at = latest_quote.get("quote_timestamp") or latest_quote.get("updated_at")
    option_poll_at = latest_option_poll.get("at")
    option_kline_meta = _as_dict(_as_dict(option_latest).get("kline_meta"))
    option_kline_saved_at = option_kline_meta.get("saved_at")
    quote_age = _age_seconds(quote_updated_at)
    option_age = _age_seconds(option_poll_at or option_kline_saved_at)
    health_ok = bool(health_data.get("ok"))
    option_enabled = bool(options_config.get("enabled"))

    return {
        "ok": True,
        "configured": True,
        "status": _status_from(
            configured=True,
            health_ok=health_ok,
            quote_age=quote_age,
            option_enabled=option_enabled,
            option_age=option_age,
            errors=errors,
        ),
        "source_env": source_env,
        "base_url_masked": _mask_base_url(base_url),
        "checked_at": checked_at,
        "read_only": True,
        "latency_ms": health_latency_ms,
        "health_ok": health_ok,
        "health": {
            "app": health_data.get("app"),
            "time": health_data.get("time"),
            "time_age_seconds": _age_seconds(health_data.get("time")),
            "symbol": health_data.get("symbol"),
            "kline": health_data.get("kline"),
            "days": health_data.get("days"),
            "quote_context_ready": bool(health_data.get("quote_context_ready")),
            "quote_context_error": health_data.get("quote_context_error"),
            "background_history": background_history,
        },
        "credentials": {"longbridge": _as_dict(credentials.get("longbridge"))},
        "quote": {
            "symbol": latest_quote.get("symbol") or health_data.get("symbol"),
            "available": bool(latest_quote.get("available")),
            "last": latest_quote.get("last"),
            "change_pct": latest_quote.get("change_pct"),
            "price_type": latest_quote.get("price_type"),
            "prev_close": latest_quote.get("prev_close"),
            "updated_at": quote_updated_at,
            "quote_timestamp": latest_quote.get("quote_timestamp") or quote_updated_at,
            "polled_at": latest_quote.get("polled_at"),
            "age_seconds": quote_age,
            "last_underlying_poll_at": runtime.get("last_underlying_poll_at"),
            "last_underlying_poll_error": runtime.get("last_underlying_poll_error"),
        },
        "options": {
            "enabled": option_enabled,
            "poll_seconds": options_config.get("poll_seconds"),
            "strike_window": options_config.get("strike_window"),
            "pool_max_symbols": options_config.get("pool_max_symbols"),
            "push_enabled": options_config.get("push_enabled"),
            "fallback_poll_seconds": options_config.get("fallback_poll_seconds"),
            "collect_window_et": options_config.get("collect_window_et"),
            "last_poll_at": option_poll_at,
            "last_poll_age_seconds": _age_seconds(option_poll_at),
            "last_poll_count": latest_option_poll.get("count"),
            "last_poll_expiry": latest_option_poll.get("expiry"),
            "last_poll_selected_count": latest_option_poll.get("selected_count"),
            "last_option_error": runtime.get("last_option_error"),
            "last_option_skip": latest_option_skip,
            "latest_available": bool(_as_dict(option_latest).get("available")),
            "latest_count": _as_dict(option_latest).get("latest_count"),
            "latest_expiry": _as_dict(option_latest).get("expiry"),
            "kline_saved_at": option_kline_saved_at,
            "kline_saved_age_seconds": _age_seconds(option_kline_saved_at),
            "kline_symbol_count": option_kline_meta.get("symbol_count"),
            "pool_count": _as_dict(option_latest).get("pool_count"),
            "push_subscribed_count": runtime.get("option_push_subscribed_count"),
            "push_last_at": runtime.get("option_push_last_at"),
            "push_last_error": runtime.get("option_push_last_error"),
            "quality": _as_dict(option_quality),
        },
        "system": _as_dict(system) if isinstance(system, dict) else None,
        "cache": _summarize_cache(cache),
        "local_option_history": get_local_option_history_summary(),
        "errors": errors,
    }
