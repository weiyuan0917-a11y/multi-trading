from __future__ import annotations

import asyncio
import json
import os
import inspect
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp_server.backtest_engine import Bar, coerce_bar_datetime


ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
FOSUN_PUSH_CACHE_DIR = os.path.join(ROOT, "data", "fosun_push_minute_cache")
FOSUN_PUSH_WS_URL = os.getenv(
    "FOSUN_PUSH_WS_URL",
    "wss://openapi-push.fosunxcz.com/msg/v1/push",
).strip()
FOSUN_PUSH_TOPICS = tuple(
    x.strip()
    for x in os.getenv("FOSUN_PUSH_MINUTE_TOPICS", "pmin,min,min_nt").split(",")
    if x.strip()
)
FOSUN_PUSH_HEARTBEAT_SECONDS = max(5.0, float(os.getenv("FOSUN_PUSH_HEARTBEAT_SECONDS", "15") or 15))
FOSUN_PUSH_RECONNECT_MAX_SECONDS = max(5.0, float(os.getenv("FOSUN_PUSH_RECONNECT_MAX_SECONDS", "60") or 60))

_US_EASTERN = ZoneInfo("America/New_York")
_MINUTE_TOPICS = {"min", "pmin", "min_nt", "min_op"}


def _normalize_symbol(symbol: Any) -> str:
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    if raw.startswith("US") and "." not in raw:
        return f"{raw[2:]}.US"
    return raw


def _safe_symbol_stem(symbol: str) -> str:
    stem = _normalize_symbol(symbol).replace(".", "_")
    out = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in stem)
    return out or "SYMBOL"


def _get_any(row: Any, *names: str, default: Any = None) -> Any:
    if row is None:
        return default
    for name in names:
        if isinstance(row, dict):
            if name in row:
                return row.get(name)
            lower = name.lower()
            for key, value in row.items():
                if str(key).lower() == lower:
                    return value
        if hasattr(row, name):
            return getattr(row, name)
    return default


def _decode_json_maybe(value: Any) -> Any:
    current = value
    for _ in range(3):
        if isinstance(current, (bytes, bytearray)):
            try:
                current = current.decode("utf-8", errors="ignore")
            except Exception:
                return current
        if isinstance(current, str):
            text = current.strip()
            if not text:
                return {}
            if not (text.startswith("{") or text.startswith("[")):
                return current
            try:
                current = json.loads(text)
                continue
            except Exception:
                return current
        return current
    return current


def _scaled_price(value: Any, power: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        raw = float(value)
        p = int(power or 0)
        if p > 0 and abs(raw) >= float(10**p):
            return raw / float(10**p)
        return raw
    except Exception:
        return default


def _extract_minute_basic(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        for key in ("basic", "base", "minuteBasic", "minBasic", "MinuteBasic"):
            value = payload.get(key)
            if isinstance(value, dict):
                return value
        for key in ("data", "result", "min"):
            value = payload.get(key)
            if not isinstance(value, dict):
                continue
            nested = _extract_minute_basic(value)
            if any(_get_any(nested, name) is not None for name in ("date", "qtDate", "pClose", "prevClose", "power")):
                return nested
        return payload
    return {}


def _extract_minute_rows(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    if _get_any(payload, "time", "price") is not None and _get_any(payload, "price", "close") is not None:
        return [payload]
    for key in (
        "min",
        "mins",
        "minute",
        "minutes",
        "minuteQuote",
        "minuteQuotes",
        "quote",
        "quotes",
        "data",
        "items",
        "list",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = _extract_minute_rows(value)
            if nested:
                return nested
    return []


def _date_from_yyyymmdd(value: Any) -> date:
    raw = str(value or "").strip()
    if not raw:
        return datetime.now(_US_EASTERN).date()
    raw = raw.split(".")[0]
    if "-" in raw:
        return date.fromisoformat(raw[:10])
    raw = raw.zfill(8)
    return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))


def _minute_time_parts(value: Any) -> tuple[int, int] | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if ":" in raw:
        parts = raw.split(":")
        try:
            return int(parts[0]), int(parts[1])
        except Exception:
            return None
    raw = raw.split(".")[0]
    if not raw.isdigit():
        return None
    if len(raw) > 4:
        raw = raw[:4]
    raw = raw.zfill(4)
    try:
        return int(raw[:2]), int(raw[2:4])
    except Exception:
        return None


def _et_minute_to_utc_naive(day: date, hhmm: Any) -> datetime | None:
    parts = _minute_time_parts(hhmm)
    if parts is None:
        return None
    hour, minute = parts
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    aware = datetime(day.year, day.month, day.day, hour, minute, tzinfo=_US_EASTERN)
    return aware.astimezone(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)


def _bar_minute_key(bar: Bar) -> datetime:
    dt = coerce_bar_datetime(bar.date)
    return dt.replace(second=0, microsecond=0)


def _bar_et_date(bar: Bar) -> date:
    dt = coerce_bar_datetime(bar.date).replace(tzinfo=timezone.utc)
    return dt.astimezone(_US_EASTERN).date()


def _bar_to_item(bar: Bar) -> dict[str, Any]:
    return {
        "date": coerce_bar_datetime(bar.date).replace(second=0, microsecond=0).isoformat(),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
    }


def _item_to_bar(item: Any) -> Bar | None:
    if not isinstance(item, dict):
        return None
    try:
        close = float(item.get("close", 0.0) or 0.0)
        if close <= 0:
            return None
        return Bar(
            date=coerce_bar_datetime(item.get("date")),
            open=float(item.get("open", close) or close),
            high=float(item.get("high", close) or close),
            low=float(item.get("low", close) or close),
            close=close,
            volume=float(item.get("volume", 0.0) or 0.0),
        )
    except Exception:
        return None


def fosun_code_to_symbol(code: Any) -> str:
    raw = str(code or "").strip()
    if not raw:
        return ""
    try:
        from api.brokers.fosun_adapter import FosunAdapter

        return FosunAdapter._from_fosun_code(raw)
    except Exception:
        return _normalize_symbol(raw)


def symbol_to_fosun_code(symbol: Any) -> str:
    try:
        from api.brokers.fosun_adapter import FosunAdapter

        return FosunAdapter._to_fosun_code(symbol)
    except Exception:
        sym = _normalize_symbol(symbol)
        return f"us{sym[:-3]}" if sym.endswith(".US") else sym


def _subscription_denied_codes(sub_rep: Any) -> list[str]:
    denied: list[str] = []
    if not isinstance(sub_rep, list):
        return denied
    for row in sub_rep:
        if not isinstance(row, dict):
            continue
        values = row.get("denied")
        if not isinstance(values, list):
            continue
        for value in values:
            text = str(value or "").strip()
            if text and text not in denied:
                denied.append(text)
    return denied


def _subscription_accepted_codes(sub_rep: Any) -> list[str]:
    accepted: list[str] = []
    if not isinstance(sub_rep, list):
        return accepted
    for row in sub_rep:
        if not isinstance(row, dict):
            continue
        for key in ("success", "succeed", "accepted", "ok", "subscribed"):
            values = row.get(key)
            if not isinstance(values, list):
                continue
            for value in values:
                text = str(value or "").strip()
                if text and text not in accepted:
                    accepted.append(text)
    return accepted


def parse_fosun_minute_payload(symbol: str, topic: str, payload: Any) -> list[Bar]:
    data = _decode_json_maybe(payload)
    basic = _extract_minute_basic(data)
    rows = _extract_minute_rows(data)
    if not rows:
        return []

    try:
        day = _date_from_yyyymmdd(_get_any(basic, "date", "qtDate", "tradeDate"))
    except Exception:
        day = datetime.now(_US_EASTERN).date()
    power = _get_any(basic, "power", default=4)
    prev_close = _scaled_price(_get_any(basic, "pClose", "prevClose", "previousClose"), power)
    previous_close = prev_close if prev_close > 0 else 0.0
    out: list[Bar] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_power = _get_any(row, "power", default=power)
        bar_dt = _et_minute_to_utc_naive(day, _get_any(row, "time", "qtTime"))
        if bar_dt is None:
            continue
        close = _scaled_price(_get_any(row, "price", "close", "last", "lastDone"), row_power)
        if close <= 0:
            continue
        raw_open = _get_any(row, "open", default=None)
        raw_high = _get_any(row, "high", default=None)
        raw_low = _get_any(row, "low", default=None)
        open_price = _scaled_price(raw_open, row_power) if raw_open is not None else (previous_close or close)
        high = _scaled_price(raw_high, row_power) if raw_high is not None else max(open_price, close)
        low = _scaled_price(raw_low, row_power) if raw_low is not None else min(open_price, close)
        volume = float(_get_any(row, "vol", "volume", "qty", default=0.0) or 0.0)
        out.append(
            Bar(
                date=bar_dt,
                open=float(open_price),
                high=float(max(high, open_price, close)),
                low=float(min(low, open_price, close)),
                close=float(close),
                volume=volume,
            )
        )
        previous_close = close
    out.sort(key=lambda b: b.date)
    return out


@dataclass
class _ConnectionState:
    account_key: str
    symbol: str
    code: str
    client: Any
    topics: tuple[str, ...]
    client_identity: int
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    running: bool = False
    connected: bool = False
    subscribed: bool = False
    last_error: str = ""
    last_message_at: float = 0.0
    last_connect_at: float = 0.0
    reconnect_count: int = 0
    sub_rep: Any = None


class FosunPushMinuteCache:
    def __init__(self, cache_dir: str | None = None, ws_url: str | None = None) -> None:
        self.cache_dir = cache_dir or FOSUN_PUSH_CACHE_DIR
        self.ws_url = (ws_url or FOSUN_PUSH_WS_URL).strip()
        self._lock = threading.RLock()
        self._updated = threading.Condition(self._lock)
        self._bars_by_symbol_day: dict[tuple[str, str], dict[datetime, Bar]] = {}
        self._loaded_days: set[tuple[str, str]] = set()
        self._connections: dict[tuple[str, str], _ConnectionState] = {}

    def ensure_subscription(
        self,
        *,
        client: Any,
        account_key: str,
        symbol: str,
        topics: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        sym = _normalize_symbol(symbol)
        if not sym:
            return {"enabled": False, "reason": "symbol_required"}
        if str(os.getenv("FOSUN_PUSH_MINUTE_DISABLE", "")).strip().lower() in {"1", "true", "yes", "on"}:
            return {"enabled": False, "reason": "disabled_by_env"}
        code = symbol_to_fosun_code(sym)
        effective_topics = tuple(topics or FOSUN_PUSH_TOPICS or ("pmin", "min", "min_nt"))
        key = (str(account_key or "__default__"), sym)
        with self._lock:
            old = self._connections.get(key)
            if old and old.client_identity != id(client):
                old.stop_event.set()
                old = None
                self._connections.pop(key, None)
            if old and old.thread and old.thread.is_alive():
                return self._status_locked(old)
            state = _ConnectionState(
                account_key=key[0],
                symbol=sym,
                code=code,
                client=client,
                topics=effective_topics,
                client_identity=id(client),
            )
            thread = threading.Thread(
                target=self._thread_main,
                args=(state,),
                name=f"fosun-push-min-{sym.replace('.', '-')}",
                daemon=True,
            )
            state.thread = thread
            self._connections[key] = state
            thread.start()
            return self._status_locked(state)

    def handle_push_frame(self, frame: Any) -> int:
        msg = _decode_json_maybe(frame)
        if not isinstance(msg, dict):
            return 0
        topic = str(msg.get("topic") or "").strip()
        if topic == "hb":
            return 0
        items = msg.get("items")
        if not isinstance(items, list):
            return 0
        updated = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            item_topic = str(item.get("topic") or topic or "").strip()
            if item_topic not in _MINUTE_TOPICS:
                continue
            symbol = fosun_code_to_symbol(item.get("code"))
            payload = _decode_json_maybe(item.get("msg"))
            bars = parse_fosun_minute_payload(symbol, item_topic, payload)
            if not bars:
                continue
            updated += self.update_bars(symbol=symbol, bars=bars, topic=item_topic)
        return updated

    def update_bars(self, *, symbol: str, bars: list[Bar], topic: str = "") -> int:
        sym = _normalize_symbol(symbol)
        if not sym or not bars:
            return 0
        changed_days: set[str] = set()
        updated = 0
        with self._lock:
            for bar in bars:
                try:
                    key_dt = _bar_minute_key(bar)
                    day = _bar_et_date(bar).isoformat()
                except Exception:
                    continue
                cache_key = (sym, day)
                bucket = self._bars_by_symbol_day.setdefault(cache_key, {})
                old = bucket.get(key_dt)
                if old is None:
                    bucket[key_dt] = Bar(
                        date=key_dt,
                        open=float(bar.open),
                        high=float(bar.high),
                        low=float(bar.low),
                        close=float(bar.close),
                        volume=float(bar.volume),
                    )
                    updated += 1
                else:
                    bucket[key_dt] = Bar(
                        date=key_dt,
                        open=float(old.open),
                        high=max(float(old.high), float(bar.high), float(bar.close)),
                        low=min(float(old.low), float(bar.low), float(bar.close)),
                        close=float(bar.close),
                        volume=max(float(old.volume), float(bar.volume)),
                    )
                    updated += 1
                changed_days.add(day)
            for day in changed_days:
                self._persist_day_locked(sym, day, topic=topic)
            if updated:
                self._updated.notify_all()
        return updated

    def seed_minute_payload(self, *, symbol: str, payload: Any, topic: str = "rest_min") -> int:
        bars = parse_fosun_minute_payload(symbol, topic, _decode_json_maybe(payload))
        if not bars:
            data = _decode_json_maybe(payload)
            if isinstance(data, dict) and "data" in data:
                bars = parse_fosun_minute_payload(symbol, topic, data.get("data"))
        return self.update_bars(symbol=symbol, bars=bars, topic=topic)

    def get_bars(self, symbol: str, days: int = 1, wait_seconds: float = 0.0) -> list[Bar]:
        sym = _normalize_symbol(symbol)
        if not sym:
            return []
        deadline = time.time() + max(0.0, float(wait_seconds or 0.0))
        while True:
            out = self._get_bars_now(sym, days)
            if out or time.time() >= deadline:
                return out
            with self._lock:
                self._updated.wait(timeout=min(0.5, max(0.0, deadline - time.time())))

    def status(self, account_key: str | None = None, symbol: str | None = None) -> dict[str, Any]:
        with self._lock:
            if account_key is not None and symbol is not None:
                state = self._connections.get((str(account_key), _normalize_symbol(symbol)))
                return self._status_locked(state) if state else {"enabled": True, "running": False}
            return {
                "enabled": True,
                "connection_count": len(self._connections),
                "connections": [self._status_locked(state) for state in self._connections.values()],
            }

    def stop_all(self) -> None:
        with self._lock:
            states = list(self._connections.values())
            for state in states:
                state.stop_event.set()

    def _get_bars_now(self, sym: str, days: int) -> list[Bar]:
        end_day = datetime.now(_US_EASTERN).date()
        start_day = end_day - timedelta(days=max(1, int(days or 1)) - 1)
        out: list[Bar] = []
        with self._lock:
            day = start_day
            while day <= end_day:
                iso = day.isoformat()
                self._load_day_locked(sym, iso)
                bucket = self._bars_by_symbol_day.get((sym, iso)) or {}
                out.extend(bucket.values())
                day += timedelta(days=1)
        out.sort(key=lambda b: b.date)
        return out

    def _cache_path(self, symbol: str, day_iso: str) -> str:
        return os.path.join(self.cache_dir, f"{_safe_symbol_stem(symbol)}__1m__{day_iso.replace('-', '')}.json")

    def _load_day_locked(self, symbol: str, day_iso: str) -> None:
        key = (symbol, day_iso)
        if key in self._loaded_days:
            return
        self._loaded_days.add(key)
        path = self._cache_path(symbol, day_iso)
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception:
            return
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return
        bucket = self._bars_by_symbol_day.setdefault(key, {})
        for item in items:
            bar = _item_to_bar(item)
            if bar is None:
                continue
            bucket[_bar_minute_key(bar)] = bar

    def _persist_day_locked(self, symbol: str, day_iso: str, topic: str = "") -> None:
        bucket = self._bars_by_symbol_day.get((symbol, day_iso)) or {}
        if not bucket:
            return
        path = self._cache_path(symbol, day_iso)
        Path(os.path.dirname(path)).mkdir(parents=True, exist_ok=True)
        items = [_bar_to_item(bar) for bar in sorted(bucket.values(), key=lambda b: b.date)]
        payload = {
            "meta": {
                "symbol": symbol,
                "kline": "1m",
                "date": day_iso,
                "source": "fosun_push_minute_cache",
                "topic": topic,
                "bar_count": len(items),
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "item_date_timezone": "UTC",
            },
            "items": items,
        }
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=0)
            f.write("\n")
        os.replace(tmp, path)

    def _status_locked(self, state: _ConnectionState | None) -> dict[str, Any]:
        if state is None:
            return {"enabled": True, "running": False}
        bucket_count = 0
        today = datetime.now(_US_EASTERN).date().isoformat()
        bucket = self._bars_by_symbol_day.get((state.symbol, today))
        if bucket:
            bucket_count = len(bucket)
        denied_codes = _subscription_denied_codes(state.sub_rep)
        accepted_codes = _subscription_accepted_codes(state.sub_rep)
        all_topics_denied = bool(state.sub_rep) and bool(denied_codes) and state.code in denied_codes and not accepted_codes
        subscribed = bool(state.subscribed) and not all_topics_denied
        return {
            "enabled": True,
            "account_key": state.account_key,
            "symbol": state.symbol,
            "code": state.code,
            "topics": list(state.topics),
            "running": bool(state.thread and state.thread.is_alive()),
            "connected": bool(state.connected),
            "subscribed": subscribed,
            "subscription_denied": all_topics_denied,
            "subscription_denied_codes": denied_codes,
            "subscription_accepted_codes": accepted_codes,
            "last_error": state.last_error,
            "last_message_at": state.last_message_at,
            "last_connect_at": state.last_connect_at,
            "reconnect_count": state.reconnect_count,
            "today_bar_count": bucket_count,
            "sub_rep": state.sub_rep,
        }

    def _thread_main(self, state: _ConnectionState) -> None:
        try:
            asyncio.run(self._run_connection(state))
        except Exception as exc:
            with self._lock:
                state.last_error = f"{type(exc).__name__}: {exc}"
                state.running = False
                state.connected = False

    async def _run_connection(self, state: _ConnectionState) -> None:
        try:
            import websockets
        except Exception as exc:
            with self._lock:
                state.last_error = f"websockets_not_installed: {exc}"
                state.running = False
            return

        backoff = 1.0
        while not state.stop_event.is_set():
            with self._lock:
                state.running = True
                state.connected = False
                state.subscribed = False
            try:
                session_id, _signing_key, _encryption_key = state.client.auth_manager.get_valid_session()
                api_key = state.client.auth_manager.api_key
                headers = {"X-Api-Key": api_key, "X-Session": session_id}
                async with self._connect_ws(websockets, self.ws_url, headers) as ws:
                    with self._lock:
                        state.connected = True
                        state.last_connect_at = time.time()
                        state.last_error = ""
                    await self._send_subscribe(ws, state)
                    backoff = 1.0
                    while not state.stop_event.is_set():
                        try:
                            frame = await asyncio.wait_for(ws.recv(), timeout=FOSUN_PUSH_HEARTBEAT_SECONDS)
                        except asyncio.TimeoutError:
                            await self._send_heartbeat(ws)
                            continue
                        await self._handle_ws_frame(ws, state, frame)
            except Exception as exc:
                with self._lock:
                    state.connected = False
                    state.subscribed = False
                    state.reconnect_count += 1
                    state.last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(min(backoff, FOSUN_PUSH_RECONNECT_MAX_SECONDS))
                backoff = min(backoff * 2.0, FOSUN_PUSH_RECONNECT_MAX_SECONDS)
        with self._lock:
            state.running = False
            state.connected = False
            state.subscribed = False

    def _connect_ws(self, websockets: Any, url: str, headers: dict[str, str]) -> Any:
        try:
            params = inspect.signature(websockets.connect).parameters
            if "additional_headers" in params:
                return websockets.connect(url, additional_headers=headers)
        except Exception:
            pass
        return websockets.connect(url, extra_headers=headers)

    async def _send_subscribe(self, ws: Any, state: _ConnectionState) -> None:
        msg = {
            "act": "sub",
            "items": [{"topic": topic, "code": [state.code]} for topic in state.topics],
            "requestid": f"mt_fosun_min_{uuid.uuid4().hex[:8]}",
        }
        await ws.send(json.dumps(msg, separators=(",", ":")))

    async def _send_heartbeat(self, ws: Any, hb_value: Any | None = None) -> None:
        if hb_value is None:
            hb_value = int(time.time() * 1000)
        await ws.send(json.dumps({"act": "hb", "hbValue": hb_value}, separators=(",", ":")))

    async def _handle_ws_frame(self, ws: Any, state: _ConnectionState, frame: Any) -> None:
        msg = _decode_json_maybe(frame)
        if not isinstance(msg, dict):
            return
        topic = str(msg.get("topic") or "").strip()
        if topic == "hb":
            await self._send_heartbeat(ws, msg.get("hbValue"))
            return
        with self._lock:
            state.last_message_at = time.time()
            if isinstance(msg.get("subRep"), list):
                state.sub_rep = msg.get("subRep")
                denied_codes = _subscription_denied_codes(state.sub_rep)
                accepted_codes = _subscription_accepted_codes(state.sub_rep)
                state.subscribed = not (denied_codes and state.code in denied_codes and not accepted_codes)
            err = msg.get("errMsg")
            if err:
                state.last_error = json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err)
        self.handle_push_frame(msg)


_FOSUN_PUSH_MINUTE_CACHE = FosunPushMinuteCache()


def get_fosun_push_minute_cache() -> FosunPushMinuteCache:
    return _FOSUN_PUSH_MINUTE_CACHE


def shutdown_fosun_push_minute_cache() -> None:
    _FOSUN_PUSH_MINUTE_CACHE.stop_all()
