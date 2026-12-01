from __future__ import annotations

import base64
import json
import os
import hmac
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import shutil
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

load_dotenv()

APP_NAME = "multitrading-qqq-0dte-collector"
ET = ZoneInfo("America/New_York")
UTC = timezone.utc

DATA_DIR = Path(os.getenv("COLLECTOR_DATA_DIR") or "./data").expanduser().resolve()
DEFAULT_SYMBOL = (os.getenv("COLLECTOR_SYMBOL") or "QQQ.US").strip().upper()
DEFAULT_KLINE = (os.getenv("COLLECTOR_KLINE") or "1m").strip().lower()
DEFAULT_DAYS = max(1, min(3650, int(os.getenv("COLLECTOR_HISTORY_DAYS") or "180")))
POLL_SECONDS = max(10, int(os.getenv("COLLECTOR_POLL_SECONDS") or "60"))
BACKGROUND_HISTORY_DAYS = max(0, min(30, int(os.getenv("COLLECTOR_BACKGROUND_HISTORY_DAYS") or "3")))
BACKGROUND_HISTORY_KLINE = (os.getenv("COLLECTOR_BACKGROUND_HISTORY_KLINE") or DEFAULT_KLINE).strip().lower()
HISTORY_REFRESH_SECONDS = max(30, int(os.getenv("COLLECTOR_HISTORY_REFRESH_SECONDS") or "300"))
LONG_HISTORY_REFRESH_SECONDS = max(
    HISTORY_REFRESH_SECONDS,
    int(os.getenv("COLLECTOR_LONG_HISTORY_REFRESH_SECONDS") or "1800"),
)
ENABLE_OPTIONS = str(os.getenv("COLLECTOR_ENABLE_OPTIONS") or "0").strip().lower() in {"1", "true", "yes", "on"}
OPTION_STRIKE_WINDOW = max(1, min(100, int(os.getenv("COLLECTOR_OPTION_STRIKE_WINDOW") or "12")))
OPTION_POLL_SECONDS = max(3, int(os.getenv("COLLECTOR_OPTION_POLL_SECONDS") or "15"))
OPTION_POOL_MAX_SYMBOLS = max(8, min(500, int(os.getenv("COLLECTOR_OPTION_POOL_MAX_SYMBOLS") or "160")))
OPTION_POOL_PIN_SYMBOLS = tuple(
    symbol.strip().upper()
    for symbol in str(os.getenv("COLLECTOR_OPTION_POOL_PIN_SYMBOLS") or "").split(",")
    if symbol.strip()
)
OPTION_PUSH_ENABLED = str(os.getenv("COLLECTOR_OPTION_PUSH_ENABLED") or "1").strip().lower() in {"1", "true", "yes", "on"}
OPTION_PUSH_CANDLESTICK_ENABLED = str(os.getenv("COLLECTOR_OPTION_PUSH_CANDLESTICK_ENABLED") or "1").strip().lower() in {"1", "true", "yes", "on"}
OPTION_PUSH_STALE_SECONDS = max(5, int(os.getenv("COLLECTOR_OPTION_PUSH_STALE_SECONDS") or "45"))
OPTION_PUSH_MAX_CACHE_SYMBOLS = max(100, int(os.getenv("COLLECTOR_OPTION_PUSH_MAX_CACHE_SYMBOLS") or "1000"))
OPTION_FALLBACK_POLL_SECONDS = max(OPTION_POLL_SECONDS, int(os.getenv("COLLECTOR_OPTION_FALLBACK_POLL_SECONDS") or "30"))
OPTION_GAP_MAX_MINUTES = max(1, min(30, int(os.getenv("COLLECTOR_OPTION_GAP_MAX_MINUTES") or "2")))
OPTION_GAP_BACKFILL_ENABLED = str(os.getenv("COLLECTOR_OPTION_GAP_BACKFILL_ENABLED") or "1").strip().lower() in {"1", "true", "yes", "on"}
OPTION_GAP_BACKFILL_INTERVAL_SECONDS = max(30, int(os.getenv("COLLECTOR_OPTION_GAP_BACKFILL_INTERVAL_SECONDS") or "90"))
OPTION_GAP_BACKFILL_MAX_SYMBOLS = max(1, min(100, int(os.getenv("COLLECTOR_OPTION_GAP_BACKFILL_MAX_SYMBOLS") or "16")))
OPTION_EOD_AUDIT_ENABLED = str(os.getenv("COLLECTOR_OPTION_EOD_AUDIT_ENABLED") or "1").strip().lower() in {"1", "true", "yes", "on"}
OPTION_EOD_AUDIT_HHMM_ET = (os.getenv("COLLECTOR_OPTION_EOD_AUDIT_HHMM_ET") or "16:10").strip()
OPTION_EOD_BACKFILL_MAX_SYMBOLS = max(1, min(500, int(os.getenv("COLLECTOR_OPTION_EOD_BACKFILL_MAX_SYMBOLS") or "160")))
OPTION_COLLECT_START_HHMM_ET = (os.getenv("COLLECTOR_OPTION_COLLECT_START_HHMM_ET") or "09:25").strip()
OPTION_COLLECT_END_HHMM_ET = (os.getenv("COLLECTOR_OPTION_COLLECT_END_HHMM_ET") or "16:05").strip()
HISTORY_CHUNK_DAYS = max(0, min(30, int(os.getenv("COLLECTOR_HISTORY_CHUNK_DAYS") or "0")))
READ_TOKEN = str(os.getenv("COLLECTOR_READ_TOKEN") or "").strip()

app = FastAPI(title=APP_NAME, version="0.2.1")

_quote_ctx: Any = None
_quote_ctx_error: str = ""
_quote_ctx_lock = threading.RLock()
_runtime_lock = threading.RLock()
_file_write_lock = threading.RLock()
_runtime: dict[str, Any] = {
    "started_at": datetime.now(UTC).isoformat(),
    "last_poll_at": None,
    "last_poll_error": None,
    "last_underlying_poll_at": None,
    "last_underlying_poll_error": None,
    "last_background_history": None,
    "last_background_history_error": None,
    "last_history_fetch": None,
    "last_quote": None,
    "last_option_poll": None,
    "last_option_skip": None,
    "last_option_error": None,
}
_option_last_volume: dict[str, float] = {}
_option_pool_lock = threading.RLock()
_option_push_lock = threading.RLock()
_option_push_cache: dict[str, dict[str, Any]] = {}
_option_push_subscribed: set[str] = set()
_option_push_callbacks_bound = False
_option_last_fallback_poll_at: datetime | None = None
_option_last_backfill_at: datetime | None = None
_option_eod_audited_dates: set[str] = set()
_option_push_last_prune_monotonic = 0.0


def _prune_option_push_cache(now: datetime | None = None) -> None:
    global _option_push_last_prune_monotonic
    current = now or datetime.now(UTC)
    max_age = max(float(OPTION_PUSH_STALE_SECONDS) * 2.0, 300.0)
    with _option_push_lock:
        monotonic_now = time.monotonic()
        if (
            len(_option_push_cache) <= OPTION_PUSH_MAX_CACHE_SYMBOLS
            and monotonic_now - _option_push_last_prune_monotonic < 15.0
        ):
            return
        _option_push_last_prune_monotonic = monotonic_now
        stale: list[str] = []
        for symbol, item in _option_push_cache.items():
            received = _parse_datetime((item or {}).get("received_at"))
            if received is None or (current - received.astimezone(UTC)).total_seconds() > max_age:
                stale.append(symbol)
        for symbol in stale:
            _option_push_cache.pop(symbol, None)
        if len(_option_push_cache) > OPTION_PUSH_MAX_CACHE_SYMBOLS:
            ranked = sorted(
                _option_push_cache.items(),
                key=lambda pair: str((pair[1] or {}).get("received_at") or ""),
                reverse=True,
            )
            _option_push_cache.clear()
            _option_push_cache.update(ranked[:OPTION_PUSH_MAX_CACHE_SYMBOLS])


def _request_has_read_token(authorization: str | None, api_key: str | None) -> bool:
    if not READ_TOKEN:
        return False
    bearer = str(authorization or "").strip()
    if bearer.lower().startswith("bearer "):
        bearer = bearer[7:].strip()
    return any(
        hmac.compare_digest(candidate, READ_TOKEN)
        for candidate in (bearer, str(api_key or "").strip())
        if candidate
    )


def _longbridge_credential_status() -> dict[str, Any]:
    app_key = str(os.getenv("LONGPORT_APP_KEY") or os.getenv("LONGBRIDGE_APP_KEY") or "").strip()
    app_secret = str(os.getenv("LONGPORT_APP_SECRET") or os.getenv("LONGBRIDGE_APP_SECRET") or "").strip()
    access_token = str(os.getenv("LONGPORT_ACCESS_TOKEN") or os.getenv("LONGBRIDGE_ACCESS_TOKEN") or "").strip()
    result: dict[str, Any] = {
        "configured": bool(app_key and app_secret and access_token),
        "access_token_expiry": None,
        "access_token_expired": None,
        "expiry_available": False,
        "expiry_note": "access_token_not_jwt_or_exp_claim_missing",
    }
    parts = access_token.split(".")
    if len(parts) < 2:
        return result
    try:
        payload = parts[1]
        decoded = json.loads(base64.urlsafe_b64decode(f"{payload}{'=' * (-len(payload) % 4)}").decode("utf-8"))
        exp = int(decoded.get("exp"))
        expiry = datetime.fromtimestamp(exp, UTC)
    except Exception:
        return result
    result.update(
        {
            "access_token_expiry": expiry.isoformat(),
            "access_token_expired": expiry <= datetime.now(UTC),
            "expiry_available": True,
            "expiry_note": "jwt_exp",
        }
    )
    return result


@app.middleware("http")
async def require_read_token(request: Request, call_next):
    if not READ_TOKEN:
        return JSONResponse(status_code=503, content={"detail": "collector_read_token_not_configured"})
    if not _request_has_read_token(request.headers.get("authorization"), request.headers.get("x-api-key")):
        return JSONResponse(status_code=401, content={"detail": "collector_read_token_required"})
    return await call_next(request)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean_symbol(symbol: str | None) -> str:
    raw = str(symbol or DEFAULT_SYMBOL).strip().upper()
    if not raw:
        raise HTTPException(status_code=400, detail="symbol_required")
    if "." not in raw:
        raw = f"{raw}.US"
    return raw


def _period(kline: str):
    from longbridge.openapi import Period

    raw = str(kline or DEFAULT_KLINE).strip().lower()
    mapping = {
        "1m": Period.Min_1,
        "min_1": Period.Min_1,
        "5m": Period.Min_5,
        "min_5": Period.Min_5,
        "15m": Period.Min_15,
        "min_15": Period.Min_15,
        "30m": Period.Min_30,
        "min_30": Period.Min_30,
        "60m": Period.Min_60,
        "1h": Period.Min_60,
        "day": Period.Day,
        "1d": Period.Day,
    }
    return mapping.get(raw, Period.Min_1)


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except Exception:
        return 0.0


def _safe_int(value: Any) -> int:
    try:
        return int(float(value))
    except Exception:
        return 0


def _obj_value(obj: Any, *names: str) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj.get(name)
        if hasattr(obj, name):
            return getattr(obj, name)
    return None


def _quote_timestamp(obj: Any) -> str | None:
    for name in ("timestamp", "trade_timestamp", "updated_at", "time"):
        raw = _obj_value(obj, name)
        if raw is None or raw == "":
            continue
        if hasattr(raw, "isoformat"):
            try:
                return raw.isoformat()
            except Exception:
                continue
        text = str(raw).strip()
        if text:
            return text
    return None


def _parse_hhmm(value: str, fallback: str) -> tuple[int, int]:
    raw = str(value or fallback).strip()
    try:
        hh, mm = raw.split(":", 1)
        h = max(0, min(23, int(hh)))
        m = max(0, min(59, int(mm)))
        return h, m
    except Exception:
        return _parse_hhmm(fallback, "09:30") if value != fallback else (9, 30)


def _within_option_collect_window(now_et: datetime | None = None) -> bool:
    now = now_et or datetime.now(ET)
    start_h, start_m = _parse_hhmm(OPTION_COLLECT_START_HHMM_ET, "09:25")
    end_h, end_m = _parse_hhmm(OPTION_COLLECT_END_HHMM_ET, "16:05")
    cur = now.hour * 60 + now.minute
    start = start_h * 60 + start_m
    end = end_h * 60 + end_m
    return start <= cur <= end


def _system_uptime_seconds() -> int | None:
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            return int(float((f.read().strip().split() or ["0"])[0]))
    except Exception:
        return None


def _memory_status() -> dict[str, Any]:
    info: dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                key, _, rest = line.partition(":")
                value = rest.strip().split(" ", 1)[0]
                try:
                    info[key] = int(value) * 1024
                except Exception:
                    continue
    except Exception:
        return {}

    total = info.get("MemTotal")
    available = info.get("MemAvailable")
    used = (total - available) if total is not None and available is not None else None
    percent = round((used / total * 100), 1) if total and used is not None else None
    return {
        "total_bytes": total,
        "available_bytes": available,
        "used_bytes": used,
        "used_percent": percent,
    }


def _load_average() -> list[float] | None:
    try:
        return [round(float(x), 2) for x in os.getloadavg()]
    except Exception:
        return None


def _bar_to_item(candle: Any) -> dict[str, Any]:
    ts = _obj_value(candle, "timestamp", "time", "date")
    if hasattr(ts, "isoformat"):
        date_text = ts.isoformat()
    else:
        date_text = str(ts or "")
    return {
        "date": date_text,
        "open": _safe_float(_obj_value(candle, "open")),
        "high": _safe_float(_obj_value(candle, "high")),
        "low": _safe_float(_obj_value(candle, "low")),
        "close": _safe_float(_obj_value(candle, "close")),
        "volume": _safe_float(_obj_value(candle, "volume")),
    }


def _item_sort_key(item: dict[str, Any]) -> str:
    return str(item.get("date") or "")


def _dedupe_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_ts: dict[str, dict[str, Any]] = {}
    fallback: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ts = str(item.get("date") or "").strip()
        if ts:
            by_ts[ts] = item
        else:
            fallback.append(item)
    return sorted(by_ts.values(), key=_item_sort_key) + fallback


def _history_chunk_days(kline: str) -> int:
    if HISTORY_CHUNK_DAYS > 0:
        return HISTORY_CHUNK_DAYS
    raw = str(kline or DEFAULT_KLINE).strip().lower()
    if raw in {"1m", "min_1"}:
        return 1
    if raw in {"5m", "min_5"}:
        return 5
    if raw in {"15m", "min_15", "30m", "min_30"}:
        return 15
    if raw in {"60m", "1h", "min_60"}:
        return 30
    return 3650


def _history_refresh_seconds(days: int, kline: str) -> int:
    raw = str(kline or DEFAULT_KLINE).strip().lower()
    if raw in {"1m", "min_1"} and int(days) >= 30:
        return LONG_HISTORY_REFRESH_SECONDS
    return HISTORY_REFRESH_SECONDS


def _iter_date_chunks(start_date: date, end_date: date, chunk_days: int) -> list[tuple[date, date]]:
    chunk_days = max(1, int(chunk_days))
    out: list[tuple[date, date]] = []
    cur = start_date
    while cur <= end_date:
        chunk_end = min(end_date, cur + timedelta(days=chunk_days - 1))
        out.append((cur, chunk_end))
        cur = chunk_end + timedelta(days=1)
    return out


def _quote_to_payload(symbol: str, quote: Any, *, now_et: datetime | None = None) -> dict[str, Any]:
    prev = _safe_float(_obj_value(quote, "prev_close_price", "prev_close"))
    regular_last = _safe_float(_obj_value(quote, "last_done", "last", "price"))
    candidates: dict[str, Any] = {
        "pre_market": _obj_value(quote, "pre_market_quote"),
        "regular": quote,
        "post_market": _obj_value(quote, "post_market_quote"),
        "overnight": _obj_value(quote, "overnight_quote"),
    }
    effective_now_et = now_et or datetime.now(UTC).astimezone(ET)
    t = effective_now_et.timetz().replace(tzinfo=None)
    if effective_now_et.weekday() >= 5:
        # Extended-session fields can retain Friday values while the US market is closed.
        order = ("regular",)
    elif datetime.strptime("04:00", "%H:%M").time() <= t < datetime.strptime("09:30", "%H:%M").time():
        order = ("pre_market", "regular", "overnight", "post_market")
    elif datetime.strptime("09:30", "%H:%M").time() <= t < datetime.strptime("16:00", "%H:%M").time():
        order = ("regular", "pre_market", "post_market", "overnight")
    elif datetime.strptime("16:00", "%H:%M").time() <= t < datetime.strptime("20:00", "%H:%M").time():
        order = ("post_market", "regular", "overnight", "pre_market")
    else:
        order = ("overnight", "post_market", "regular", "pre_market")
    last = 0.0
    price_type = "regular"
    selected_obj: Any = quote
    for key in order:
        obj = candidates.get(key)
        val = _safe_float(_obj_value(obj, "last_done", "last", "price"))
        if val > 0:
            last = val
            price_type = key
            selected_obj = obj
            break
    if last <= 0:
        last = regular_last
        price_type = "regular"
    return {
        "symbol": symbol,
        "available": last > 0,
        "last": last,
        "change_pct": round(((last - prev) / prev * 100), 2) if prev else 0.0,
        "price_type": price_type,
        "prev_close": prev,
        "source": "qqq_cloud_collector",
        "quote_timestamp": _quote_timestamp(selected_obj),
        "updated_at": _quote_timestamp(selected_obj) or _now_iso(),
        "polled_at": _now_iso(),
    }


def _cache_symbol(symbol: str) -> str:
    return symbol.replace(".", "_").replace("-", "_").upper()


def _kline_cache_path(symbol: str, kline: str, days: int) -> Path:
    return DATA_DIR / "klines" / f"{_cache_symbol(symbol)}__{str(kline).lower()}__d{int(days)}.json"


def _option_quote_path(underlying: str, expiry: date | str) -> Path:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    return DATA_DIR / "option_quotes" / f"{expiry_text}__{_cache_symbol(underlying)}__0dte_quotes.jsonl"


def _option_kline_path(underlying: str, expiry: date | str) -> Path:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    return DATA_DIR / "option_klines" / f"{expiry_text}__{_cache_symbol(underlying)}__0dte__1m.json"


def _option_symbols_path(underlying: str, expiry: date | str) -> Path:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    return DATA_DIR / "option_symbols" / f"{expiry_text}__{_cache_symbol(underlying)}__0dte.json"


def _option_pool_path(underlying: str, expiry: date | str) -> Path:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    return DATA_DIR / "option_pools" / f"{expiry_text}__{_cache_symbol(underlying)}__0dte_pool.json"


def _option_quality_path(underlying: str, expiry: date | str) -> Path:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    return DATA_DIR / "option_quality" / f"{expiry_text}__{_cache_symbol(underlying)}__0dte_quality.json"


def _expiry_text(expiry: str | None = None) -> str:
    raw = str(expiry or "").strip()
    if not raw:
        return datetime.now(ET).date().isoformat()
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_expiry_date")


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with _file_write_lock:
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
            tmp.replace(path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=ET)
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=ET)
    except Exception:
        return None


def _minute_et(value: Any) -> datetime | None:
    parsed = _parse_datetime(value)
    return parsed.astimezone(ET).replace(second=0, microsecond=0) if parsed else None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _option_quote_to_item(q: Any) -> dict[str, Any]:
    symbol = str(_obj_value(q, "symbol") or "").strip()
    ts = _obj_value(q, "timestamp", "time")
    timestamp = ts.isoformat() if hasattr(ts, "isoformat") else str(ts or "")
    bid = _safe_float(_obj_value(q, "bid_price", "bid", "bid_px"))
    ask = _safe_float(_obj_value(q, "ask_price", "ask", "ask_px"))
    last = _safe_float(_obj_value(q, "last_done", "last", "price"))
    mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 and ask >= bid else 0.0
    mark = mid or last
    return {
        "symbol": symbol,
        "timestamp": timestamp,
        "last_done": last,
        "bid": bid,
        "ask": ask,
        "mid": round(mid, 6) if mid else 0.0,
        "mark": round(mark, 6) if mark else 0.0,
        "prev_close": _safe_float(_obj_value(q, "prev_close_price", "prev_close")),
        "open": _safe_float(_obj_value(q, "open")),
        "high": _safe_float(_obj_value(q, "high")),
        "low": _safe_float(_obj_value(q, "low")),
        "volume": _safe_float(_obj_value(q, "volume")),
        "turnover": _safe_float(_obj_value(q, "turnover")),
        "open_interest": _safe_float(_obj_value(q, "open_interest")),
        "strike_price": _safe_float(_obj_value(q, "strike_price", "strike")),
        "direction": str(_obj_value(q, "direction") or ""),
        "expiry_date": str(_obj_value(q, "expiry_date") or ""),
        "implied_volatility": _safe_float(_obj_value(q, "implied_volatility", "iv")),
        "delta": _safe_float(_obj_value(q, "delta")),
        "gamma": _safe_float(_obj_value(q, "gamma")),
        "theta": _safe_float(_obj_value(q, "theta")),
        "vega": _safe_float(_obj_value(q, "vega")),
    }


def _select_0dte_option_symbols(ctx: Any, underlying: str, spot: float) -> tuple[date | None, list[str], list[dict[str, Any]]]:
    expiries = list(ctx.option_chain_expiry_date_list(underlying) or [])
    today_et = datetime.now(ET).date()
    expiry = next((x for x in expiries if x == today_et), None)
    if expiry is None:
        return None, [], []
    rows = list(ctx.option_chain_info_by_date(underlying, expiry) or [])
    selected_rows: list[dict[str, Any]] = []
    selected_symbols: list[str] = []
    for row in sorted(rows, key=lambda x: abs(_safe_float(_obj_value(x, "price", "strike_price")) - spot)):
        strike = _safe_float(_obj_value(row, "price", "strike_price"))
        call_symbol = str(_obj_value(row, "call_symbol") or "").strip()
        put_symbol = str(_obj_value(row, "put_symbol") or "").strip()
        if call_symbol:
            selected_symbols.append(call_symbol)
        if put_symbol:
            selected_symbols.append(put_symbol)
        selected_rows.append(
            {
                "strike": strike,
                "call_symbol": call_symbol,
                "put_symbol": put_symbol,
                "distance": abs(strike - spot) if strike > 0 and spot > 0 else None,
            }
        )
        if len(selected_rows) >= OPTION_STRIKE_WINDOW:
            break
    return expiry, selected_symbols, selected_rows


def _update_option_pool(
    *,
    underlying: str,
    expiry: date | str,
    selected_rows: list[dict[str, Any]],
    now_et: datetime | None = None,
) -> dict[str, Any]:
    """Persist today's contracts so a moving spot price never drops earlier legs."""
    at = (now_et or datetime.now(ET)).astimezone(ET)
    path = _option_pool_path(underlying, expiry)
    with _option_pool_lock:
        saved = _read_json(path) or {}
        entries = saved.get("entries") if isinstance(saved.get("entries"), dict) else {}
        candidates: list[tuple[str, float, str, str]] = []
        for row in selected_rows:
            strike = _safe_float(row.get("strike"))
            for right, key in (("call", "call_symbol"), ("put", "put_symbol")):
                option_symbol = str(row.get(key) or "").strip().upper()
                if option_symbol:
                    candidates.append((option_symbol, strike, right, "near_spot"))
        candidates.extend((symbol, 0.0, "", "pinned") for symbol in OPTION_POOL_PIN_SYMBOLS)
        added: list[str] = []
        for option_symbol, strike, right, source in candidates:
            if option_symbol in entries:
                entries[option_symbol]["last_seen_at"] = at.isoformat()
                continue
            if len(entries) >= OPTION_POOL_MAX_SYMBOLS and source != "pinned":
                continue
            entries[option_symbol] = {
                "symbol": option_symbol,
                "strike": strike or None,
                "right": right or None,
                "source": source,
                "pinned": source == "pinned",
                "added_at": at.isoformat(),
                "last_seen_at": at.isoformat(),
            }
            added.append(option_symbol)
        pool_symbols = list(entries.keys())
        payload = {
            "meta": {
                "underlying": underlying,
                "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry),
                "max_symbols": OPTION_POOL_MAX_SYMBOLS,
                "saved_at": _now_iso(),
                "collector": APP_NAME,
            },
            "entries": entries,
            "symbols": pool_symbols,
            "selected_rows": selected_rows,
        }
        _write_json_atomic(path, payload)
    return {"path": str(path), "symbols": pool_symbols, "entries": entries, "added": added}


def _load_option_pool(underlying: str, expiry: date | str) -> dict[str, Any]:
    payload = _read_json(_option_pool_path(underlying, expiry)) or {}
    entries = payload.get("entries") if isinstance(payload.get("entries"), dict) else {}
    symbols = [str(symbol).upper() for symbol in payload.get("symbols") or entries.keys() if str(symbol).strip()]
    return {"payload": payload, "entries": entries, "symbols": symbols}


def _batched(items: list[str], size: int) -> list[list[str]]:
    size = max(1, int(size))
    return [items[i : i + size] for i in range(0, len(items), size)]


def _merge_option_1m_bars(
    *,
    underlying: str,
    expiry: date | str,
    snapshot_at_et: str,
    quote_items: list[dict[str, Any]],
) -> dict[str, Any]:
    path = _option_kline_path(underlying, expiry)
    data = _read_json(path) or {}
    symbols_map = data.get("symbols") if isinstance(data.get("symbols"), dict) else {}
    latest_quotes = data.get("latest_quotes") if isinstance(data.get("latest_quotes"), dict) else {}
    try:
        at_dt = datetime.fromisoformat(snapshot_at_et)
    except Exception:
        at_dt = datetime.now(ET)
    minute = at_dt.replace(second=0, microsecond=0).isoformat()
    updated_symbols: list[str] = []

    for item in quote_items:
        sym = str(item.get("symbol") or "").strip()
        mark = _safe_float(item.get("mark"))
        if not sym or mark <= 0:
            continue
        bid = _safe_float(item.get("bid"))
        ask = _safe_float(item.get("ask"))
        mid = _safe_float(item.get("mid"))
        last = _safe_float(item.get("last_done"))
        source = str(item.get("source") or "option_quote_poll")
        cum_volume = _safe_float(item.get("volume"))
        prev_cum = _option_last_volume.get(sym)
        volume_delta = 0.0
        if prev_cum is not None and cum_volume >= prev_cum:
            volume_delta = max(0.0, cum_volume - prev_cum)
        if cum_volume > 0:
            _option_last_volume[sym] = cum_volume

        rows = list(symbols_map.get(sym) or [])
        if rows and str(rows[-1].get("date") or "") == minute:
            bar = dict(rows[-1])
            bar["high"] = max(_safe_float(bar.get("high")), mark)
            bar["low"] = min(_safe_float(bar.get("low")) or mark, mark)
            bar["close"] = mark
            bar["volume"] = _safe_float(bar.get("volume")) + volume_delta
            bar["cum_volume"] = cum_volume
            bar["bid_close"] = bid
            bar["ask_close"] = ask
            bar["mid_close"] = mid
            bar["last_close"] = last
            bar["source"] = source
            bar["received_at"] = str(item.get("received_at") or snapshot_at_et)
            bar["quote_count"] = _safe_int(bar.get("quote_count")) + 1
            rows[-1] = bar
        else:
            rows.append(
                {
                    "date": minute,
                    "open": mark,
                    "high": mark,
                    "low": mark,
                    "close": mark,
                    "volume": volume_delta,
                    "cum_volume": cum_volume,
                    "bid_close": bid,
                    "ask_close": ask,
                    "mid_close": mid,
                    "last_close": last,
                    "source": source,
                    "received_at": str(item.get("received_at") or snapshot_at_et),
                    "quote_count": 1,
                }
            )
        symbols_map[sym] = rows[-1500:]
        latest_quotes[sym] = item
        updated_symbols.append(sym)

    payload = {
        "meta": {
            "underlying": underlying,
            "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry),
            "kline": "1m",
            "saved_at": _now_iso(),
            "collector": APP_NAME,
            "symbol_count": len(symbols_map),
        },
        "symbols": symbols_map,
        "latest_quotes": latest_quotes,
    }
    _write_json_atomic(path, payload)
    return {
        "path": str(path),
        "updated_symbols": updated_symbols,
        "symbol_count": len(symbols_map),
        "minute": minute,
    }


def _push_quote_callback(*args: Any) -> None:
    event = args[-1] if args else None
    symbol = str(_obj_value(event, "symbol") or (args[0] if len(args) > 1 else "")).strip().upper()
    item = _option_quote_to_item(event)
    item["symbol"] = symbol or str(item.get("symbol") or "").strip().upper()
    if not item.get("symbol") or _safe_float(item.get("mark")) <= 0:
        return
    item["source"] = "longbridge_push_quote"
    item["received_at"] = _now_iso()
    with _option_push_lock:
        _option_push_cache[str(item["symbol"])] = item
    _prune_option_push_cache()
    with _runtime_lock:
        _runtime["option_push_last_at"] = item["received_at"]


def _push_candle_callback(*args: Any) -> None:
    event = args[-1] if args else None
    symbol = str(_obj_value(event, "symbol") or (args[0] if len(args) > 1 else "")).strip().upper()
    close = _safe_float(_obj_value(event, "close"))
    if not symbol or close <= 0:
        return
    item = {
        "symbol": symbol,
        "mark": close,
        "last_done": close,
        "bid": 0.0,
        "ask": 0.0,
        "mid": 0.0,
        "volume": _safe_float(_obj_value(event, "volume")),
        "source": "longbridge_push_candlestick",
        "received_at": _now_iso(),
    }
    with _option_push_lock:
        _option_push_cache.setdefault(symbol, item).update(item)
    _prune_option_push_cache()


def _ensure_option_push_subscriptions(ctx: Any, symbols: list[str]) -> dict[str, Any]:
    global _option_push_callbacks_bound, _option_push_subscribed
    if not OPTION_PUSH_ENABLED or not symbols:
        return {"enabled": OPTION_PUSH_ENABLED, "subscribed": 0, "error": None}
    try:
        from longbridge.openapi import SubType, TradeSessions

        with _option_push_lock:
            if not _option_push_callbacks_bound:
                ctx.set_on_quote(_push_quote_callback)
                try:
                    ctx.set_on_candlestick(_push_candle_callback)
                except Exception:
                    pass
                _option_push_callbacks_bound = True
            pending = [symbol for symbol in symbols if symbol not in _option_push_subscribed]
        if pending:
            for batch in _batched(pending, 80):
                # The Python SDK 4.x subscribe signature has no is_first_push
                # argument. The quote callback receives subsequent live events
                # while the polling fallback supplies the initial snapshot.
                ctx.subscribe(batch, [SubType.Quote])
            if OPTION_PUSH_CANDLESTICK_ENABLED:
                for option_symbol in pending:
                    try:
                        ctx.subscribe_candlesticks(option_symbol, _period("1m"), TradeSessions.Intraday)
                    except Exception:
                        # Quote push remains sufficient for minute aggregation; keep a single
                        # unsupported contract from breaking the pool subscription.
                        continue
            with _option_push_lock:
                _option_push_subscribed.update(pending)
                if len(_option_push_subscribed) > OPTION_PUSH_MAX_CACHE_SYMBOLS * 2:
                    _option_push_subscribed = set(symbols)
        with _runtime_lock:
            _runtime["option_push_enabled"] = True
            _runtime["option_push_subscribed_count"] = len(_option_push_subscribed)
            _runtime["option_push_last_error"] = None
        return {"enabled": True, "subscribed": len(_option_push_subscribed), "error": None}
    except Exception as exc:
        with _runtime_lock:
            _runtime["option_push_enabled"] = True
            _runtime["option_push_last_error"] = str(exc)
        return {"enabled": True, "subscribed": len(_option_push_subscribed), "error": str(exc)}


def _fresh_push_items(symbols: list[str], now: datetime | None = None) -> list[dict[str, Any]]:
    current = now or datetime.now(UTC)
    _prune_option_push_cache(current)
    items: list[dict[str, Any]] = []
    with _option_push_lock:
        for symbol in symbols:
            item = _option_push_cache.get(symbol)
            received = _parse_datetime((item or {}).get("received_at"))
            if item and received and (current - received.astimezone(UTC)).total_seconds() <= OPTION_PUSH_STALE_SECONDS:
                items.append(dict(item))
    return items


def _ctx():
    global _quote_ctx, _quote_ctx_error
    with _quote_ctx_lock:
        if _quote_ctx is not None:
            return _quote_ctx
        app_key = os.getenv("LONGPORT_APP_KEY") or os.getenv("LONGBRIDGE_APP_KEY")
        app_secret = os.getenv("LONGPORT_APP_SECRET") or os.getenv("LONGBRIDGE_APP_SECRET")
        access_token = os.getenv("LONGPORT_ACCESS_TOKEN") or os.getenv("LONGBRIDGE_ACCESS_TOKEN")
        if not app_key or not app_secret or not access_token:
            _quote_ctx_error = "longbridge_credentials_missing"
            raise RuntimeError(_quote_ctx_error)
        try:
            from longbridge.openapi import Config, QuoteContext

            cfg = Config.from_apikey(
                str(app_key).strip(),
                str(app_secret).strip(),
                str(access_token).strip(),
                enable_overnight=True,
                enable_print_quote_packages=False,
            )
            _quote_ctx = QuoteContext(cfg)
            _quote_ctx_error = ""
            return _quote_ctx
        except Exception as exc:
            _quote_ctx_error = str(exc)
            raise


def fetch_quote(symbol: str) -> dict[str, Any]:
    ctx = _ctx()
    quotes = ctx.quote([symbol])
    if not quotes:
        return {"symbol": symbol, "available": False, "reason": "quote_empty", "source": "qqq_cloud_collector"}
    out = _quote_to_payload(symbol, quotes[0])
    with _runtime_lock:
        _runtime["last_quote"] = out
    return out


def fetch_history(symbol: str, days: int, kline: str, *, force: bool = False) -> dict[str, Any]:
    symbol = _clean_symbol(symbol)
    days = max(1, min(3650, int(days)))
    kline = str(kline or DEFAULT_KLINE).strip().lower()
    path = _kline_cache_path(symbol, kline, days)
    cached = _read_json(path)
    if not force and cached and isinstance(cached.get("items"), list):
        saved_at = str((cached.get("meta") or {}).get("saved_at") or "")
        try:
            saved_dt = datetime.fromisoformat(saved_at.replace("Z", "+00:00"))
        except Exception:
            saved_dt = None
        if saved_dt and (datetime.now(UTC) - saved_dt).total_seconds() < _history_refresh_seconds(days, kline):
            out = dict(cached)
            out["available"] = bool(out.get("items"))
            out["count"] = len(out.get("items") or [])
            out["source"] = "qqq_cloud_collector_cache"
            return out

    from longbridge.openapi import AdjustType, TradeSessions

    end_date = date.today()
    start_date = end_date - timedelta(days=days)
    chunk_days = _history_chunk_days(kline)
    chunks = _iter_date_chunks(start_date, end_date, chunk_days)
    period = _period(kline)
    all_items: list[dict[str, Any]] = []
    chunk_stats: list[dict[str, Any]] = []
    ctx = _ctx()
    for chunk_start, chunk_end in chunks:
        candles = ctx.history_candlesticks_by_date(
            symbol,
            period,
            AdjustType.ForwardAdjust,
            start=chunk_start,
            end=chunk_end,
            trade_sessions=TradeSessions.All,
        )
        chunk_items = [_bar_to_item(c) for c in candles]
        all_items.extend(chunk_items)
        chunk_stats.append(
            {
                "start": chunk_start.isoformat(),
                "end": chunk_end.isoformat(),
                "count": len(chunk_items),
            }
        )
        # Keep long windows gentle on the API while still filling cache quickly enough.
        if len(chunks) > 20:
            time.sleep(0.03)
    items = _dedupe_items(all_items)
    payload = {
        "meta": {
            "symbol": symbol,
            "kline": kline,
            "periods": 0,
            "days": days,
            "bar_count": len(items),
            "saved_at": _now_iso(),
            "item_date_timezone": "Longbridge SDK",
            "collector": APP_NAME,
            "chunk_days": chunk_days,
            "chunk_count": len(chunks),
            "chunk_stats": chunk_stats[-20:],
        },
        "symbol": symbol,
        "kline": kline,
        "days": days,
        "available": bool(items),
        "count": len(items),
        "source": "qqq_cloud_collector_sdk",
        "items": items,
    }
    _write_json_atomic(path, payload)
    with _runtime_lock:
        _runtime["last_history_fetch"] = {
            "symbol": symbol,
            "kline": kline,
            "days": days,
            "count": len(items),
            "at": _now_iso(),
        }
    return payload


def append_option_snapshot(symbol: str) -> dict[str, Any]:
    global _option_last_fallback_poll_at
    ctx = _ctx()
    quote = fetch_quote(symbol)
    spot = _safe_float(quote.get("last"))
    if spot <= 0:
        out = {"available": False, "reason": "spot_unavailable", "symbol": symbol}
        with _runtime_lock:
            _runtime["last_option_error"] = out["reason"]
        return out

    expiry, selected_symbols, selected_rows = _select_0dte_option_symbols(ctx, symbol, spot)
    if expiry is None:
        today_et = datetime.now(ET).date()
        out = {"available": False, "reason": "today_expiry_not_found", "symbol": symbol, "today_et": today_et.isoformat()}
        with _runtime_lock:
            _runtime["last_option_error"] = out["reason"]
        return out
    if not selected_symbols:
        out = {"available": False, "reason": "option_chain_empty", "symbol": symbol, "expiry": expiry.isoformat()}
        with _runtime_lock:
            _runtime["last_option_error"] = out["reason"]
        return out

    pool = _update_option_pool(
        underlying=symbol,
        expiry=expiry,
        selected_rows=selected_rows,
    )
    pool_symbols = list(pool["symbols"])
    symbol_meta_path = _option_symbols_path(symbol, expiry)
    _write_json_atomic(
        symbol_meta_path,
        {
            "meta": {
                "underlying": symbol,
                "expiry": expiry.isoformat(),
                "spot": spot,
                "strike_window": OPTION_STRIKE_WINDOW,
                "pool_max_symbols": OPTION_POOL_MAX_SYMBOLS,
                "saved_at": _now_iso(),
                "collector": APP_NAME,
            },
            "selected_symbols": selected_symbols,
            "selected_rows": selected_rows,
            "pool_symbols": pool_symbols,
            "pool_path": pool["path"],
        },
    )

    push_status = _ensure_option_push_subscriptions(ctx, pool_symbols)
    items_by_symbol = {str(item.get("symbol")): item for item in _fresh_push_items(pool_symbols)}
    now_utc = datetime.now(UTC)
    should_poll = (
        len(items_by_symbol) < len(pool_symbols)
        or _option_last_fallback_poll_at is None
        or (now_utc - _option_last_fallback_poll_at).total_seconds() >= OPTION_FALLBACK_POLL_SECONDS
    )
    polled_count = 0
    if should_poll:
        quotes: list[Any] = []
        for batch in _batched(pool_symbols, 80):
            quotes.extend(list(ctx.option_quote(batch) or []))
        _option_last_fallback_poll_at = now_utc
        for q in quotes:
            item = _option_quote_to_item(q)
            item["source"] = "longbridge_option_quote_poll"
            item["received_at"] = _now_iso()
            if item.get("symbol"):
                items_by_symbol[str(item["symbol"])] = item
                polled_count += 1
    items = list(items_by_symbol.values())

    at_utc = _now_iso()
    at_et = datetime.now(ET).isoformat()
    quote_path = _option_quote_path(symbol, expiry)
    quote_path.parent.mkdir(parents=True, exist_ok=True)
    kline_result = _merge_option_1m_bars(
        underlying=symbol,
        expiry=expiry,
        snapshot_at_et=at_et,
        quote_items=items,
    )
    payload = {
        "at": at_utc,
        "at_et": at_et,
        "underlying": symbol,
        "spot": spot,
        "expiry": expiry.isoformat(),
        "symbol_count": len(pool_symbols),
        "selected_count": len(selected_symbols),
        "pool_count": len(pool_symbols),
        "push_count": len(_fresh_push_items(pool_symbols)),
        "polled_count": polled_count,
        "selected_rows": selected_rows,
        "items": items,
    }
    with quote_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")

    result = {
        "available": bool(items),
        "count": len(items),
        "expiry": expiry.isoformat(),
        "selected_count": len(selected_symbols),
        "pool_count": len(pool_symbols),
        "pool_added": pool["added"],
        "push": push_status,
        "polled_count": polled_count,
        "underlying": symbol,
        "spot": spot,
        "quote_path": str(quote_path),
        "symbol_meta_path": str(symbol_meta_path),
        "kline": kline_result,
        "source": "qqq_cloud_collector_sdk",
    }
    with _runtime_lock:
        _runtime["last_option_poll"] = {
            "at": at_utc,
            "at_et": at_et,
            "count": len(items),
            "expiry": expiry.isoformat(),
            "selected_count": len(selected_symbols),
            "pool_count": len(pool_symbols),
            "push_count": payload["push_count"],
            "polled_count": polled_count,
            "kline_path": kline_result.get("path"),
            "minute": kline_result.get("minute"),
        }
        _runtime["last_option_error"] = None
    return result


def _rth_bounds(expiry: date | str, now_et: datetime | None = None) -> tuple[datetime, datetime]:
    expiry_date = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry)[:10])
    start = datetime.combine(expiry_date, datetime.strptime("09:30", "%H:%M").time(), tzinfo=ET)
    close = datetime.combine(expiry_date, datetime.strptime("16:00", "%H:%M").time(), tzinfo=ET)
    now = (now_et or datetime.now(ET)).astimezone(ET).replace(second=0, microsecond=0)
    return start, min(close, now)


def _option_quality_report(
    *,
    underlying: str,
    expiry: date | str,
    now_et: datetime | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    pool = _load_option_pool(underlying, expiry_text)
    data = _read_json(_option_kline_path(underlying, expiry_text)) or {}
    symbols_map = data.get("symbols") if isinstance(data.get("symbols"), dict) else {}
    start, end = _rth_bounds(expiry_text, now_et)
    expected_minutes = max(0, int((end - start).total_seconds() // 60))
    total_expected = total_observed = total_bid_ask = 0
    streams: list[dict[str, Any]] = []
    for symbol in pool["symbols"]:
        entry = pool["entries"].get(symbol) if isinstance(pool["entries"].get(symbol), dict) else {}
        added_at = _minute_et(entry.get("added_at")) if entry else None
        stream_start = max(start, added_at) if added_at and added_at.date() == start.date() else start
        expected = max(0, int((end - stream_start).total_seconds() // 60))
        minute_rows: dict[datetime, dict[str, Any]] = {}
        for row in symbols_map.get(symbol) or []:
            minute = _minute_et(row.get("date"))
            if minute and stream_start <= minute < end:
                minute_rows[minute] = row
        observed = len(minute_rows)
        bid_ask = sum(1 for row in minute_rows.values() if _safe_float(row.get("bid_close")) > 0 and _safe_float(row.get("ask_close")) > 0)
        ordered = sorted(minute_rows)
        max_gap = 0
        previous = stream_start - timedelta(minutes=1)
        for minute in ordered + [end]:
            max_gap = max(max_gap, max(0, int((minute - previous).total_seconds() // 60) - 1))
            previous = minute
        total_expected += expected
        total_observed += observed
        total_bid_ask += bid_ask
        streams.append(
            {
                "symbol": symbol,
                "expected_minutes": expected,
                "observed_minutes": observed,
                "coverage_pct": round(observed / expected * 100, 2) if expected else None,
                "bid_ask_minutes": bid_ask,
                "bid_ask_coverage_pct": round(bid_ask / observed * 100, 2) if observed else 0.0,
                "max_gap_minutes": max_gap,
                "needs_backfill": expected > 0 and max_gap > OPTION_GAP_MAX_MINUTES,
            }
        )
    coverage = round(total_observed / total_expected * 100, 2) if total_expected else 0.0
    report = {
        "ok": True,
        "underlying": underlying,
        "expiry": expiry_text,
        "generated_at": _now_iso(),
        "rth_start_et": start.isoformat(),
        "rth_end_et": end.isoformat(),
        "pool_symbol_count": len(pool["symbols"]),
        "expected_minutes": total_expected,
        "observed_minutes": total_observed,
        "coverage_pct": coverage,
        "bid_ask_coverage_pct": round(total_bid_ask / total_observed * 100, 2) if total_observed else 0.0,
        "incomplete_stream_count": sum(1 for stream in streams if stream["needs_backfill"]),
        "max_gap_minutes": max((stream["max_gap_minutes"] for stream in streams), default=0),
        "streams": streams,
        "complete": bool(pool["symbols"]) and coverage >= 99.0 and not any(stream["needs_backfill"] for stream in streams),
    }
    if persist:
        _write_json_atomic(_option_quality_path(underlying, expiry_text), report)
    return report


def _merge_option_history_bars(
    *, underlying: str, expiry: date | str, option_symbol: str, candles: list[Any]
) -> int:
    path = _option_kline_path(underlying, expiry)
    data = _read_json(path) or {}
    symbols_map = data.get("symbols") if isinstance(data.get("symbols"), dict) else {}
    rows = list(symbols_map.get(option_symbol) or [])
    existing = {str(row.get("date") or "") for row in rows}
    added = 0
    for candle in candles:
        item = _bar_to_item(candle)
        minute = _minute_et(item.get("date"))
        if not minute:
            continue
        minute_text = minute.isoformat()
        if minute_text in existing:
            continue
        rows.append(
            {
                **item,
                "date": minute_text,
                "bid_close": 0.0,
                "ask_close": 0.0,
                "mid_close": 0.0,
                "last_close": _safe_float(item.get("close")),
                "quote_count": 0,
                "source": "longbridge_history_backfill",
                "received_at": _now_iso(),
            }
        )
        existing.add(minute_text)
        added += 1
    symbols_map[option_symbol] = sorted(rows, key=lambda row: str(row.get("date") or ""))[-1500:]
    data["symbols"] = symbols_map
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    meta.update({"underlying": underlying, "expiry": str(expiry), "kline": "1m", "saved_at": _now_iso(), "symbol_count": len(symbols_map)})
    data["meta"] = meta
    _write_json_atomic(path, data)
    return added


def _backfill_option_symbols(*, underlying: str, expiry: date | str, symbols: list[str], limit: int) -> dict[str, Any]:
    if not symbols:
        return {"requested": 0, "filled_bars": 0, "errors": []}
    try:
        from longbridge.openapi import AdjustType, TradeSessions

        ctx = _ctx()
        filled = 0
        errors: list[dict[str, str]] = []
        for option_symbol in symbols[:limit]:
            try:
                candles = list(ctx.candlesticks(option_symbol, _period("1m"), 120, AdjustType.NoAdjust, TradeSessions.Intraday) or [])
                filled += _merge_option_history_bars(
                    underlying=underlying, expiry=expiry, option_symbol=option_symbol, candles=candles
                )
            except Exception as exc:
                errors.append({"symbol": option_symbol, "error": str(exc)})
        return {"requested": min(len(symbols), limit), "filled_bars": filled, "errors": errors}
    except Exception as exc:
        return {"requested": 0, "filled_bars": 0, "errors": [{"symbol": "*", "error": str(exc)}]}


def _maybe_backfill_and_audit(underlying: str, expiry: date | str) -> None:
    global _option_last_backfill_at
    now = datetime.now(ET)
    report = _option_quality_report(underlying=underlying, expiry=expiry, now_et=now)
    with _runtime_lock:
        _runtime["option_quality"] = {key: report.get(key) for key in ("coverage_pct", "incomplete_stream_count", "max_gap_minutes", "complete")}
    if OPTION_GAP_BACKFILL_ENABLED and (
        _option_last_backfill_at is None
        or (datetime.now(UTC) - _option_last_backfill_at).total_seconds() >= OPTION_GAP_BACKFILL_INTERVAL_SECONDS
    ):
        targets = [stream["symbol"] for stream in report["streams"] if stream["needs_backfill"]]
        if targets:
            outcome = _backfill_option_symbols(
                underlying=underlying, expiry=expiry, symbols=targets, limit=OPTION_GAP_BACKFILL_MAX_SYMBOLS
            )
            _option_last_backfill_at = datetime.now(UTC)
            with _runtime_lock:
                _runtime["last_option_backfill"] = {"at": _now_iso(), **outcome}
    audit_h, audit_m = _parse_hhmm(OPTION_EOD_AUDIT_HHMM_ET, "16:10")
    audit_key = str(expiry)
    if OPTION_EOD_AUDIT_ENABLED and (now.hour, now.minute) >= (audit_h, audit_m) and audit_key not in _option_eod_audited_dates:
        targets = [stream["symbol"] for stream in report["streams"] if stream["needs_backfill"]]
        outcome = _backfill_option_symbols(
            underlying=underlying, expiry=expiry, symbols=targets, limit=OPTION_EOD_BACKFILL_MAX_SYMBOLS
        )
        final_report = _option_quality_report(underlying=underlying, expiry=expiry, now_et=now)
        _option_eod_audited_dates.add(audit_key)
        with _runtime_lock:
            _runtime["last_option_eod_audit"] = {"at": _now_iso(), **outcome, "quality": final_report}


def underlying_loop() -> None:
    while True:
        symbol = _clean_symbol(DEFAULT_SYMBOL)
        poll_at = _now_iso()
        try:
            fetch_quote(symbol)
            with _runtime_lock:
                _runtime["last_poll_at"] = poll_at
                _runtime["last_poll_error"] = None
                _runtime["last_underlying_poll_at"] = _runtime["last_poll_at"]
                _runtime["last_underlying_poll_error"] = None
        except Exception as exc:
            with _runtime_lock:
                _runtime["last_poll_at"] = poll_at
                _runtime["last_poll_error"] = str(exc)
                _runtime["last_underlying_poll_at"] = _runtime["last_poll_at"]
                _runtime["last_underlying_poll_error"] = str(exc)
            time.sleep(POLL_SECONDS)
            continue

        if BACKGROUND_HISTORY_DAYS > 0:
            try:
                background_history = fetch_history(symbol, BACKGROUND_HISTORY_DAYS, BACKGROUND_HISTORY_KLINE)
                with _runtime_lock:
                    _runtime["last_background_history"] = {
                        "symbol": symbol,
                        "kline": BACKGROUND_HISTORY_KLINE,
                        "days": BACKGROUND_HISTORY_DAYS,
                        "count": background_history.get("count"),
                        "source": background_history.get("source"),
                        "at": _now_iso(),
                    }
                    _runtime["last_background_history_error"] = None
            except Exception as exc:
                with _runtime_lock:
                    _runtime["last_background_history_error"] = str(exc)
        time.sleep(POLL_SECONDS)


def option_loop() -> None:
    while True:
        try:
            if ENABLE_OPTIONS and _within_option_collect_window():
                result = append_option_snapshot(_clean_symbol(DEFAULT_SYMBOL))
                if result.get("expiry"):
                    _maybe_backfill_and_audit(_clean_symbol(DEFAULT_SYMBOL), str(result["expiry"]))
            elif ENABLE_OPTIONS:
                with _runtime_lock:
                    _runtime["last_option_skip"] = {
                        "at": _now_iso(),
                        "enabled": True,
                        "skipped": True,
                        "reason": "outside_collect_window",
                        "window_et": {
                            "start": OPTION_COLLECT_START_HHMM_ET,
                            "end": OPTION_COLLECT_END_HHMM_ET,
                        },
                    }
                    _runtime["last_option_error"] = None
                now = datetime.now(ET)
                audit_h, audit_m = _parse_hhmm(OPTION_EOD_AUDIT_HHMM_ET, "16:10")
                if OPTION_EOD_AUDIT_ENABLED and (now.hour, now.minute) >= (audit_h, audit_m):
                    _maybe_backfill_and_audit(_clean_symbol(DEFAULT_SYMBOL), now.date().isoformat())
        except Exception as exc:
            with _runtime_lock:
                _runtime["last_option_error"] = str(exc)
        time.sleep(OPTION_POLL_SECONDS)


@app.on_event("startup")
def _startup() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=underlying_loop, name="qqq-underlying-loop", daemon=True).start()
    threading.Thread(target=option_loop, name="qqq-option-loop", daemon=True).start()


@app.get("/health")
def health() -> dict[str, Any]:
    with _runtime_lock:
        runtime = dict(_runtime)
    return {
        "ok": True,
        "app": APP_NAME,
        "time": _now_iso(),
        "symbol": DEFAULT_SYMBOL,
        "kline": DEFAULT_KLINE,
        "days": DEFAULT_DAYS,
        "background_history": {
            "enabled": BACKGROUND_HISTORY_DAYS > 0,
            "days": BACKGROUND_HISTORY_DAYS,
            "kline": BACKGROUND_HISTORY_KLINE,
            "poll_seconds": POLL_SECONDS,
        },
        "quote_context_ready": _quote_ctx is not None,
        "quote_context_error": _quote_ctx_error,
        "credentials": {"longbridge": _longbridge_credential_status()},
        "options": {
            "enabled": ENABLE_OPTIONS,
            "poll_seconds": OPTION_POLL_SECONDS,
            "strike_window": OPTION_STRIKE_WINDOW,
            "pool_max_symbols": OPTION_POOL_MAX_SYMBOLS,
            "push_enabled": OPTION_PUSH_ENABLED,
            "push_candlestick_enabled": OPTION_PUSH_CANDLESTICK_ENABLED,
            "push_stale_seconds": OPTION_PUSH_STALE_SECONDS,
            "fallback_poll_seconds": OPTION_FALLBACK_POLL_SECONDS,
            "gap_max_minutes": OPTION_GAP_MAX_MINUTES,
            "gap_backfill_enabled": OPTION_GAP_BACKFILL_ENABLED,
            "eod_audit_enabled": OPTION_EOD_AUDIT_ENABLED,
            "eod_audit_hhmm_et": OPTION_EOD_AUDIT_HHMM_ET,
            "collect_window_et": {
                "start": OPTION_COLLECT_START_HHMM_ET,
                "end": OPTION_COLLECT_END_HHMM_ET,
                "inside_now": _within_option_collect_window(),
            },
        },
        "runtime": runtime,
    }


@app.get("/system/status")
def system_status() -> dict[str, Any]:
    disk = shutil.disk_usage(DATA_DIR)
    return {
        "ok": True,
        "app": APP_NAME,
        "time": _now_iso(),
        "uptime_seconds": _system_uptime_seconds(),
        "load_average": _load_average(),
        "cpu_count": os.cpu_count(),
        "memory": _memory_status(),
        "disk": {
            "path": str(DATA_DIR),
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
            "used_percent": round((disk.used / disk.total * 100), 1) if disk.total else None,
        },
    }


@app.get("/internal/longport/quote")
def internal_longport_quote(symbol: str = Query(default=DEFAULT_SYMBOL)) -> dict[str, Any]:
    sym = _clean_symbol(symbol)
    try:
        return fetch_quote(sym)
    except Exception as exc:
        return {"symbol": sym, "available": False, "reason": "collector_quote_error", "detail": str(exc), "source": "qqq_cloud_collector"}


@app.get("/internal/longport/history-bars")
def internal_longport_history_bars(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    days: int = Query(default=DEFAULT_DAYS, ge=1, le=3650),
    kline: str = Query(default=DEFAULT_KLINE),
    fresh: bool = Query(default=False),
    priority: str | None = Query(default=None),
) -> dict[str, Any]:
    del priority
    try:
        return fetch_history(_clean_symbol(symbol), days, kline, force=fresh)
    except Exception as exc:
        path = _kline_cache_path(_clean_symbol(symbol), kline, days)
        cached = _read_json(path)
        if cached and isinstance(cached.get("items"), list):
            out = dict(cached)
            out["available"] = bool(out.get("items"))
            out["count"] = len(out.get("items") or [])
            out["source"] = "qqq_cloud_collector_stale_cache"
            out["warning"] = str(exc)
            return out
        return {
            "symbol": _clean_symbol(symbol),
            "kline": kline,
            "days": days,
            "available": False,
            "count": 0,
            "source": "qqq_cloud_collector",
            "error": str(exc),
            "items": [],
        }


@app.post("/collector/fetch")
def collector_fetch(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    days: int = Query(default=DEFAULT_DAYS, ge=1, le=3650),
    kline: str = Query(default=DEFAULT_KLINE),
) -> dict[str, Any]:
    return fetch_history(_clean_symbol(symbol), days, kline, force=True)


@app.post("/collector/options/snapshot")
def collector_options_snapshot(symbol: str = Query(default=DEFAULT_SYMBOL)) -> dict[str, Any]:
    if not ENABLE_OPTIONS:
        raise HTTPException(status_code=400, detail="options_collection_disabled")
    return append_option_snapshot(_clean_symbol(symbol))


@app.get("/collector/options/latest")
def collector_options_latest(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    expiry: str | None = Query(default=None),
    limit: int = Query(default=80, ge=0, le=500),
) -> dict[str, Any]:
    sym = _clean_symbol(symbol)
    expiry_key = _expiry_text(expiry)
    kline_path = _option_kline_path(sym, expiry_key)
    symbols_path = _option_symbols_path(sym, expiry_key)
    quote_path = _option_quote_path(sym, expiry_key)
    data = _read_json(kline_path) or {}
    symbol_data = _read_json(symbols_path) or {}
    pool = _load_option_pool(sym, expiry_key)
    latest_quotes = data.get("latest_quotes") if isinstance(data.get("latest_quotes"), dict) else {}
    selected_symbols = symbol_data.get("selected_symbols") if isinstance(symbol_data.get("selected_symbols"), list) else []
    ordered_symbols = [str(x) for x in selected_symbols if str(x) in latest_quotes]
    ordered_symbols.extend(sorted(str(x) for x in latest_quotes.keys() if str(x) not in set(ordered_symbols)))
    if limit:
        ordered_symbols = ordered_symbols[:limit]
    latest_out = {sym_key: latest_quotes.get(sym_key) for sym_key in ordered_symbols}
    return {
        "ok": True,
        "available": bool(data),
        "underlying": sym,
        "expiry": expiry_key,
        "kline_path": str(kline_path),
        "quote_path": str(quote_path),
        "symbol_meta_path": str(symbols_path),
        "kline_meta": data.get("meta") if isinstance(data.get("meta"), dict) else {},
        "selected_rows": symbol_data.get("selected_rows") if isinstance(symbol_data.get("selected_rows"), list) else [],
        "pool_count": len(pool["symbols"]),
        "pool_symbols": pool["symbols"][:limit] if limit else pool["symbols"],
        "pool_path": str(_option_pool_path(sym, expiry_key)),
        "latest_count": len(latest_quotes),
        "latest_quotes": latest_out,
    }


@app.get("/collector/options/quality")
def collector_options_quality(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    expiry: str | None = Query(default=None),
) -> dict[str, Any]:
    sym = _clean_symbol(symbol)
    expiry_key = _expiry_text(expiry)
    return _option_quality_report(underlying=sym, expiry=expiry_key)


@app.post("/collector/options/backfill")
def collector_options_backfill(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    expiry: str | None = Query(default=None),
    limit: int = Query(default=OPTION_GAP_BACKFILL_MAX_SYMBOLS, ge=1, le=500),
) -> dict[str, Any]:
    sym = _clean_symbol(symbol)
    expiry_key = _expiry_text(expiry)
    report = _option_quality_report(underlying=sym, expiry=expiry_key, persist=False)
    targets = [stream["symbol"] for stream in report["streams"] if stream["needs_backfill"]]
    outcome = _backfill_option_symbols(underlying=sym, expiry=expiry_key, symbols=targets, limit=limit)
    return {"ok": True, **outcome, "quality": _option_quality_report(underlying=sym, expiry=expiry_key)}


@app.get("/collector/options/klines")
def collector_options_klines(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    expiry: str | None = Query(default=None),
    option_symbol: str | None = Query(default=None),
    limit: int = Query(default=600, ge=1, le=2000),
) -> dict[str, Any]:
    sym = _clean_symbol(symbol)
    expiry_key = _expiry_text(expiry)
    kline_path = _option_kline_path(sym, expiry_key)
    data = _read_json(kline_path) or {}
    symbols_map = data.get("symbols") if isinstance(data.get("symbols"), dict) else {}
    if not data:
        return {
            "ok": True,
            "available": False,
            "underlying": sym,
            "expiry": expiry_key,
            "kline_path": str(kline_path),
            "reason": "option_kline_cache_missing",
            "items": [],
        }
    if not option_symbol:
        summaries = []
        for key in sorted(str(x) for x in symbols_map.keys()):
            rows = symbols_map.get(key) or []
            summaries.append(
                {
                    "option_symbol": key,
                    "count": len(rows),
                    "latest": rows[-1] if rows else None,
                }
            )
        return {
            "ok": True,
            "available": bool(summaries),
            "underlying": sym,
            "expiry": expiry_key,
            "kline_path": str(kline_path),
            "meta": data.get("meta") if isinstance(data.get("meta"), dict) else {},
            "symbols": summaries,
        }

    opt = str(option_symbol).strip().upper()
    rows = list(symbols_map.get(opt) or [])
    return {
        "ok": True,
        "available": bool(rows),
        "underlying": sym,
        "expiry": expiry_key,
        "option_symbol": opt,
        "kline_path": str(kline_path),
        "count": len(rows),
        "items": rows[-limit:],
    }


@app.get("/collector/options/history-file")
def collector_options_history_file(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    expiry: str | None = Query(default=None),
) -> dict[str, Any]:
    sym = _clean_symbol(symbol)
    expiry_key = _expiry_text(expiry)
    data = _read_json(_option_kline_path(sym, expiry_key)) or {}
    if not data:
        raise HTTPException(status_code=404, detail="option_kline_cache_missing")
    return {"ok": True, "underlying": sym, "expiry": expiry_key, "data": data}


@app.get("/cache/status")
def cache_status() -> dict[str, Any]:
    def saved_at(path: Path) -> str | None:
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        except Exception:
            return None

    files = []
    for path in sorted((DATA_DIR / "klines").glob("*.json")) if (DATA_DIR / "klines").exists() else []:
        parts = path.stem.split("__")
        files.append(
            {
                "file": str(path),
                "symbol": parts[0].replace("_", ".") if parts else None,
                "kline": parts[1] if len(parts) > 1 else None,
                "days": int(parts[2][1:]) if len(parts) > 2 and parts[2].startswith("d") and parts[2][1:].isdigit() else None,
                "count": None,
                "saved_at": saved_at(path),
            }
        )
    option_files = []
    for path in sorted((DATA_DIR / "option_klines").glob("*.json")) if (DATA_DIR / "option_klines").exists() else []:
        parts = path.stem.split("__")
        option_files.append(
            {
                "file": str(path),
                "underlying": parts[1].replace("_", ".") if len(parts) > 1 else None,
                "expiry": parts[0] if parts else None,
                "kline": parts[3] if len(parts) > 3 else None,
                "symbol_count": None,
                "saved_at": saved_at(path),
            }
        )
    return {"ok": True, "data_dir": str(DATA_DIR), "files": files, "option_files": option_files}
