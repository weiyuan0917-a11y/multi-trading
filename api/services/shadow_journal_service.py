from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_CSV_CHARS = 5_000_000
OPTION_SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9.]*\d{6}[CP]\d+(?:\.US)?$")
OPTION_UNDERLYING_RE = re.compile(r"^([A-Z][A-Z0-9.]*)\d{6}[CP]\d+(?:\.US)?$")
MAX_SIGNAL_RECORDS = 4000
MANUAL_STRATEGY_LABEL = "手动交易 / 未匹配"
ROOT = Path(__file__).resolve().parents[2]

ALIASES: dict[str, tuple[str, ...]] = {
    "symbol": ("symbol", "ticker", "code", "证券代码", "股票代码", "合约代码", "标的", "代码", "证券名称"),
    "side": ("side", "action", "direction", "买卖", "买卖方向", "交易方向", "操作", "业务名称"),
    "quantity": ("quantity", "qty", "shares", "contracts", "成交数量", "数量", "股数", "成交股数", "手数"),
    "price": ("price", "成交价格", "成交价", "均价", "价格"),
    "amount": ("amount", "value", "成交金额", "发生金额", "金额", "交易金额", "成交额"),
    "fee": ("fee", "fees", "commission", "手续费", "佣金", "费用", "交易费用", "规费"),
    "pnl": ("pnl", "profit", "realized_pnl", "realized profit", "已实现盈亏", "实现盈亏", "盈亏", "净盈亏", "收益"),
    "datetime": ("datetime", "time", "date", "成交时间", "交易时间", "委托时间", "成交日期", "交易日期", "日期"),
    "order_id": ("order_id", "order id", "orderid", "订单号", "委托编号", "成交编号", "合同编号"),
}


def _key(s: str) -> str:
    return re.sub(r"[\s_\-:/\\（）()]+", "", str(s or "").lower())


def _pick(row: dict[str, Any], field: str) -> tuple[Any, str]:
    wanted = {_key(x) for x in ALIASES[field]}
    for k, v in row.items():
        if _key(k) in wanted and str(v or "").strip():
            return v, k
    return None, ""


def _num(value: Any) -> float | None:
    s = str(value or "").strip()
    if not s or s.lower() in {"nan", "none", "null", "-", "--"}:
        return None
    negative = s.startswith("(") and s.endswith(")")
    s = s.replace(",", "").replace("，", "").replace("￥", "").replace("$", "")
    s = re.sub(r"\b(usd|hkd|cny|rmb|港币|美元|人民币|元|股|张)\b", "", s, flags=re.I)
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    n = float(m.group(0))
    return -abs(n) if negative else n


def _dt(value: Any) -> datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    s = s.replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s[: len(fmt)], fmt)
        except Exception:
            pass
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _side(value: Any) -> str:
    s = str(value or "").strip().lower()
    if any(x in s for x in ("buy", "买入", "买进", "买")):
        return "buy"
    if any(x in s for x in ("sell", "卖出", "卖")):
        return "sell"
    return "unknown"


def _asset_class(row: dict[str, Any], symbol: str) -> str:
    raw = " ".join(
        str(row.get(k) or "")
        for k in ("asset_class", "security_type", "instrument_type", "product_type", "source")
    ).lower()
    if any(x in raw for x in ("option", "options", "期权", "option_orders")):
        return "options"
    if any(x in raw for x in ("stock", "equity", "股票", "stock_orders")):
        return "stock"
    return "options" if OPTION_SYMBOL_RE.match(str(symbol or "").upper()) else "stock"


def _asset_filter(value: str | None) -> str:
    text = str(value or "all").strip().lower()
    if text in {"option", "options", "期权"}:
        return "options"
    if text in {"stock", "stocks", "equity", "equities", "股票"}:
        return "stock"
    return "all"


def _date_param(value: Any) -> str:
    s = str(value or "").strip()[:10]
    if not s:
        return ""
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except Exception:
        return ""


def _trade_key(t: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(t.get("order_id") or "").strip(),
        str(t.get("symbol") or "").strip().upper(),
        str(t.get("side") or "").strip().lower(),
        str(t.get("date") or "").strip(),
        round(float(t.get("quantity") or 0), 6),
        round(float(t.get("price") or 0), 6),
        round(float(t.get("turnover") or 0), 2),
    )


def _dedupe_trades(trades: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    duplicates = 0
    for t in trades:
        key = _trade_key(t)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        out.append(t)
    return out, duplicates


def _dt_seconds(dt: datetime | None) -> float | None:
    if not dt:
        return None
    if dt.tzinfo:
        return dt.timestamp()
    return dt.replace(tzinfo=timezone.utc).timestamp()


def _underlying_symbol(symbol: Any) -> str:
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    m = OPTION_UNDERLYING_RE.match(raw)
    if m:
        base = m.group(1).rstrip(".")
        return f"{base}.US" if "." not in base else base
    return raw


def _read_json_signal_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    rows = data.get("signals") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    return [dict(x) for x in rows[-MAX_SIGNAL_RECORDS:] if isinstance(x, dict)]


def _read_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: deque[dict[str, Any]] = deque(maxlen=MAX_SIGNAL_RECORDS)
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if isinstance(item, dict):
                    rows.append(dict(item))
    except Exception:
        return []
    return list(rows)


def _strategy_label(row: dict[str, Any]) -> str:
    for key in ("strategy_label", "strategy_name", "strategy", "combo_mode", "source", "reason"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    action = row.get("action")
    if isinstance(action, dict):
        for key in ("strategy_label", "strategy", "combo_mode", "action"):
            value = str(action.get(key) or "").strip()
            if value:
                return value
    return "未知策略"


def _normal_signal(row: dict[str, Any], source: str, asset_class: str, owner_id: str | None) -> dict[str, Any] | None:
    if owner_id and row.get("owner_id") and _owner_key(str(row.get("owner_id"))) != _owner_key(owner_id):
        return None
    action = row.get("action")
    action_row = action if isinstance(action, dict) else {}
    raw_action = str((action_row.get("action") if action_row else action) or row.get("side") or "").strip().lower()
    if source.endswith("decision_tail") and (
        not raw_action
        or raw_action in {"no_trade", "noop_no_new_bars"}
        or raw_action.startswith("skip")
    ):
        return None
    symbol = str(
        row.get("symbol")
        or row.get("contract_symbol")
        or action_row.get("symbol")
        or action_row.get("contract_symbol")
        or ""
    ).strip().upper()
    dt = _dt(row.get("executed_at") or row.get("created_at") or row.get("at") or row.get("time") or row.get("bar_utc"))
    side = _side(row.get("side") or raw_action)
    return {
        "source": source,
        "asset_class": asset_class,
        "symbol": symbol,
        "underlying": _underlying_symbol(symbol),
        "side": side,
        "strategy": _strategy_label(row),
        "order_id": str(row.get("order_id") or action_row.get("order_id") or "").strip(),
        "time": dt.isoformat() if dt else "",
        "ts": _dt_seconds(dt),
    }


def _load_strategy_signals(asset_class: str, owner_id: str | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if asset_class in {"stock", "all"}:
        for name in (".auto_trader_signals.json", ".auto_trader_signals.archive.json"):
            rows.extend(
                s for r in _read_json_signal_rows(ROOT / name)
                if (s := _normal_signal(r, name, "stock", owner_id))
            )
    if asset_class in {"options", "all"}:
        for folder in ("qqq_0dte", "qqq_1dte", "stock_options_swing"):
            base = ROOT / "data" / folder
            for name in ("live_worker_execution_ledger.jsonl", "live_worker_decision_tail.jsonl"):
                source = f"{folder}/{name.replace('.jsonl', '')}"
                rows.extend(
                    s for r in _read_jsonl_rows(base / name)
                    if (s := _normal_signal(r, source, "options", owner_id))
                )
    rows.sort(key=lambda x: float(x.get("ts") or 0), reverse=True)
    return rows[:MAX_SIGNAL_RECORDS]


def _match_signal(trade: dict[str, Any], signals: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str, float | None]:
    order_id = str(trade.get("order_id") or "").strip()
    symbol = str(trade.get("symbol") or "").strip().upper()
    underlying = _underlying_symbol(symbol)
    side = str(trade.get("side") or "").strip().lower()
    trade_ts = _dt_seconds(trade.get("datetime"))
    for sig in signals:
        if order_id and order_id == str(sig.get("order_id") or "").strip():
            return sig, "order_id", 0.0
    if trade_ts is None:
        return None, "", None
    window = 6 * 3600 if trade.get("asset_class") == "options" else 36 * 3600
    best: tuple[float, dict[str, Any], str, float] | None = None
    for sig in signals:
        sig_ts = sig.get("ts")
        if sig_ts is None:
            continue
        delta = abs(float(sig_ts) - trade_ts)
        if delta > window:
            continue
        sig_symbol = str(sig.get("symbol") or "").strip().upper()
        sig_underlying = str(sig.get("underlying") or "").strip().upper()
        symbol_match = sig_symbol == symbol
        underlying_match = bool(underlying and underlying == sig_underlying)
        if not symbol_match and not underlying_match:
            continue
        sig_side = str(sig.get("side") or "").strip().lower()
        side_penalty = 0 if sig_side == side else 1800 if sig_side == "unknown" or side == "unknown" else 7200
        if side_penalty >= 7200:
            continue
        kind = "symbol_time" if symbol_match else "underlying_time"
        score = delta + side_penalty + (0 if symbol_match else 900)
        if best is None or score < best[0]:
            best = (score, sig, kind, delta)
    return (best[1], best[2], best[3]) if best else (None, "", None)


def _strategy_attribution(trades: list[dict[str, Any]], asset_class: str, owner_id: str | None = None) -> dict[str, Any]:
    signals = _load_strategy_signals(asset_class, owner_id=owner_id)
    stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"trades": 0, "matched_trades": 0, "turnover": 0.0, "fee": 0.0, "pnl": 0.0, "pnl_count": 0, "wins": 0}
    )
    samples: list[dict[str, Any]] = []
    matched = exact = 0
    for t in trades:
        sig, kind, delta = _match_signal(t, signals)
        strategy = str(sig.get("strategy") if sig else MANUAL_STRATEGY_LABEL)
        matched_flag = bool(sig)
        if matched_flag:
            matched += 1
        if kind == "order_id":
            exact += 1
        s = stats[strategy]
        s["trades"] += 1
        s["matched_trades"] += 1 if matched_flag else 0
        s["turnover"] += float(t.get("turnover") or 0)
        s["fee"] += float(t.get("fee") or 0)
        pnl = t.get("pnl")
        if pnl is not None:
            s["pnl"] += float(pnl)
            s["pnl_count"] += 1
            s["wins"] += 1 if float(pnl) > 0 else 0
        if len(samples) < 20:
            samples.append({
                "symbol": t.get("symbol"),
                "date": t.get("date"),
                "side": t.get("side"),
                "turnover": t.get("turnover"),
                "pnl": t.get("pnl"),
                "strategy": strategy,
                "matched": matched_flag,
                "match_kind": kind or "unmatched",
                "match_seconds": round(delta, 0) if delta is not None else None,
                "signal_time": sig.get("time") if sig else "",
                "signal_source": sig.get("source") if sig else "",
            })
    stat_rows = []
    for strategy, row in stats.items():
        pnl_count = int(row.pop("pnl_count"))
        wins = int(row.pop("wins"))
        stat_rows.append({
            "strategy": strategy,
            **row,
            "win_rate_pct": (wins / pnl_count * 100.0) if pnl_count else None,
        })
    return {
        "summary": {
            "signals_loaded": len(signals),
            "matched_trades": matched,
            "unmatched_trades": max(0, len(trades) - matched),
            "exact_order_matches": exact,
            "symbol_time_matches": max(0, matched - exact),
        },
        "strategy_stats": sorted(stat_rows, key=lambda x: (x["matched_trades"], x["turnover"]), reverse=True)[:12],
        "attributed_trades": samples,
    }


def _owner_key(owner_id: str | None) -> str:
    owner = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(owner_id or "").strip().lower())
    return owner or "__system__"


def _latest_path(owner_id: str | None, asset_class: str | None) -> Path:
    return ROOT / "data" / "shadow_journal" / _owner_key(owner_id) / f"{_asset_filter(asset_class)}_latest.json"


def save_shadow_journal_latest(result: dict[str, Any], owner_id: str | None, asset_class: str | None) -> dict[str, Any]:
    path = _latest_path(owner_id, asset_class)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**result, "saved_at": datetime.now(timezone.utc).isoformat(), "owner_id": _owner_key(owner_id)}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return payload


def load_shadow_journal_latest(owner_id: str | None, asset_class: str | None) -> dict[str, Any]:
    path = _latest_path(owner_id, asset_class)
    if not path.exists():
        return {"ok": False, "asset_class": _asset_filter(asset_class), "reason": "not_found"}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": False, "asset_class": _asset_filter(asset_class), "reason": "invalid_latest_cache"}


def _parse_rows(content: str) -> tuple[list[dict[str, Any]], list[str]]:
    text = str(content or "").lstrip("\ufeff")
    if len(text) > MAX_CSV_CHARS:
        raise ValueError("csv_too_large")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;，")
    except Exception:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    rows = [dict(r) for r in reader if any(str(v or "").strip() for v in r.values())]
    warnings: list[str] = []
    if not reader.fieldnames:
        warnings.append("没有识别到 CSV 表头。")
    return rows, warnings


def _normalize_trade(row: dict[str, Any], field_hits: dict[str, Counter]) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    for field in ALIASES:
        value, hit = _pick(row, field)
        if hit:
            field_hits[field][hit] += 1
        out[field] = value
    symbol = str(out.get("symbol") or "").strip().upper()
    side = _side(out.get("side"))
    qty = _num(out.get("quantity"))
    price = _num(out.get("price"))
    amount = _num(out.get("amount"))
    fee = abs(_num(out.get("fee")) or 0.0)
    pnl = _num(out.get("pnl"))
    dt = _dt(out.get("datetime"))
    if not symbol and side == "unknown" and qty is None and amount is None:
        return None
    asset_class = _asset_class(row, symbol)
    if qty is not None and price is not None and (amount is None or asset_class == "options"):
        amount = qty * price * (100 if asset_class == "options" else 1)
    return {
        "symbol": symbol or "-",
        "asset_class": asset_class,
        "side": side,
        "quantity": abs(qty or 0.0),
        "price": price,
        "amount": amount,
        "turnover": abs(amount or 0.0),
        "fee": fee,
        "pnl": pnl,
        "datetime": dt,
        "date": dt.date().isoformat() if dt else "",
        "order_id": str(out.get("order_id") or row.get("order_id") or "").strip(),
    }


def analyze_shadow_journal_records(
    records: list[dict[str, Any]],
    filename: str = "broker_api",
    warnings: list[str] | None = None,
    source: str = "broker_api",
    asset_class: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    raw_rows = [dict(row) for row in records if isinstance(row, dict)]
    return _analyze_raw_rows(
        raw_rows,
        filename=filename,
        warnings=warnings or [],
        source=source,
        asset_class=asset_class,
        start_date=start_date,
        end_date=end_date,
        owner_id=owner_id,
    )


def analyze_shadow_journal_csv(
    content: str,
    filename: str = "",
    asset_class: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    raw_rows, warnings = _parse_rows(content)
    return _analyze_raw_rows(
        raw_rows,
        filename=filename,
        warnings=warnings,
        source="csv",
        asset_class=asset_class,
        start_date=start_date,
        end_date=end_date,
        owner_id=owner_id,
    )


def _analyze_raw_rows(
    raw_rows: list[dict[str, Any]],
    filename: str = "",
    warnings: list[str] | None = None,
    source: str = "csv",
    asset_class: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    warnings = list(warnings or [])
    wanted_asset_class = _asset_filter(asset_class)
    start = _date_param(start_date)
    end = _date_param(end_date)
    field_hits: dict[str, Counter] = defaultdict(Counter)
    normalized = [t for row in raw_rows if (t := _normalize_trade(row, field_hits))]
    filtered = [t for t in normalized if wanted_asset_class == "all" or t.get("asset_class") == wanted_asset_class]
    if start or end:
        filtered = [
            t for t in filtered
            if t.get("date") and (not start or str(t.get("date")) >= start) and (not end or str(t.get("date")) <= end)
        ]
    trades, duplicate_count = _dedupe_trades(filtered)
    if not trades:
        return {
            "ok": False,
            "source": source,
            "asset_class": wanted_asset_class,
            "start_date": start,
            "end_date": end,
            "filename": filename,
            "row_count": len(raw_rows),
            "parsed_count": 0,
            "duplicate_count": duplicate_count,
            "warnings": warnings + ["没有识别到有效交易记录。"],
        }

    trades.sort(key=lambda t: (_dt_seconds(t.get("datetime")) is None, _dt_seconds(t.get("datetime")) or 0))
    lots: dict[str, deque] = defaultdict(deque)
    holds: list[float] = []
    approx_roundtrips = 0
    inferred_pnl_count = 0
    for t in trades:
        side = t.get("side")
        qty = float(t.get("quantity") or 0)
        price = t.get("price")
        if side not in {"buy", "sell"} or qty <= 0 or price is None:
            continue
        left = qty
        realized = 0.0
        matched = False
        queue = lots[t["symbol"]]
        while left > 1e-9 and queue and queue[0]["side"] != side:
            lot = queue[0]
            used = min(left, lot["qty"])
            multiplier = 100 if t.get("asset_class") == "options" else 1
            realized += ((float(price) - lot["price"]) if side == "sell" else (lot["price"] - float(price))) * used * multiplier
            if t.get("datetime") and lot.get("dt"):
                holds.append(max(0.0, (t["datetime"] - lot["dt"]).total_seconds() / 86400))
            lot["qty"] -= used
            left -= used
            matched = True
            approx_roundtrips += 1
            if lot["qty"] <= 1e-9:
                queue.popleft()
        if matched and t.get("pnl") is None:
            t["pnl"] = round(realized, 4)
            inferred_pnl_count += 1
        if left > 1e-9:
            queue.append({"side": side, "qty": left, "price": float(price), "dt": t.get("datetime")})

    symbols = Counter(t["symbol"] for t in trades)
    sides = Counter(t["side"] for t in trades)
    total_turnover = sum(float(t["turnover"] or 0) for t in trades)
    total_fee = sum(float(t["fee"] or 0) for t in trades)
    pnl_values = [float(t["pnl"]) for t in trades if t.get("pnl") is not None]
    wins = [x for x in pnl_values if x > 0]
    losses = [x for x in pnl_values if x < 0]
    dates = sorted({t["date"] for t in trades if t.get("date")})

    daily: dict[str, dict[str, Any]] = defaultdict(lambda: {"trades": 0, "turnover": 0.0, "fee": 0.0, "pnl": 0.0})
    sym_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"trades": 0, "buy": 0, "sell": 0, "turnover": 0.0, "fee": 0.0, "pnl": 0.0})
    for t in trades:
        if t["date"]:
            d = daily[t["date"]]
            d["trades"] += 1
            d["turnover"] += t["turnover"]
            d["fee"] += t["fee"]
            d["pnl"] += t["pnl"] or 0
        s = sym_stats[t["symbol"]]
        s["trades"] += 1
        s[t["side"]] = int(s.get(t["side"], 0)) + 1
        s["turnover"] += t["turnover"]
        s["fee"] += t["fee"]
        s["pnl"] += t["pnl"] or 0

    day_count = max(1, len(dates))
    top_symbol, top_count = symbols.most_common(1)[0]
    avg_hold_days = sum(holds) / len(holds) if holds else None
    win_rate = (len(wins) / len(pnl_values) * 100.0) if pnl_values else None
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = sum(losses) / len(losses) if losses else None
    profit_loss_ratio = (avg_win / abs(avg_loss)) if avg_win is not None and avg_loss else None

    behavior: list[dict[str, Any]] = []
    if inferred_pnl_count:
        behavior.append({"severity": "info", "title": "FIFO 估算盈亏", "detail": f"已按实际成交价为 {inferred_pnl_count} 笔平仓估算已实现盈亏；券商订单接口不含完整费用，结果为未扣费估算。"})
    if not pnl_values:
        source_label = "券商 API 订单" if source == "broker_api" else "CSV"
        behavior.append({"severity": "info", "title": "盈亏字段缺失", "detail": f"本次 {source_label} 未识别到已实现盈亏字段，画像会以频率、集中度和规模为主。"})
    if len(trades) / day_count > 10:
        behavior.append({"severity": "warn", "title": "交易频率偏高", "detail": f"平均每天 {len(trades) / day_count:.1f} 笔，建议检查是否有过度交易。"})
    if top_count / len(trades) >= 0.5 and len(symbols) > 1:
        behavior.append({"severity": "warn", "title": "标的集中度高", "detail": f"{top_symbol} 占全部交易 {top_count / len(trades) * 100:.0f}%，收益波动可能主要由单一标的决定。"})
    if total_turnover > 0 and total_fee / total_turnover * 100 > 0.3:
        behavior.append({"severity": "warn", "title": "费用侵蚀明显", "detail": f"费用/成交额约 {total_fee / total_turnover * 100:.2f}%，短线交易需要重点看净收益。"})
    if win_rate is not None and win_rate < 40:
        behavior.append({"severity": "warn", "title": "胜率偏低", "detail": f"识别到胜率约 {win_rate:.1f}%，需要依赖盈亏比覆盖亏损。"})
    if profit_loss_ratio is not None and profit_loss_ratio < 1:
        behavior.append({"severity": "warn", "title": "盈亏比偏弱", "detail": f"平均盈利/平均亏损约 {profit_loss_ratio:.2f}，容易出现小赚大亏。"})
    if avg_hold_days is not None and avg_hold_days < 1:
        behavior.append({"severity": "info", "title": "偏日内交易", "detail": f"FIFO 估算平均持有 {avg_hold_days:.2f} 天，适合用更短周期回放入场/出场纪律。"})
    if not behavior:
        behavior.append({"severity": "ok", "title": "未发现明显异常画像", "detail": "当前样本没有触发高频、集中、费用或盈亏比告警。"})

    typical_value = total_turnover / len(trades) if trades else 0
    shadow_rules = [
        {"title": "偏好标的", "detail": "优先从 " + "、".join(sym for sym, _ in symbols.most_common(3)) + " 复盘你的有效交易。"},
        {"title": "典型单笔规模", "detail": f"平均单笔成交额约 {typical_value:,.0f}，后续影子回测可先用这个规模。"},
        {"title": "交易频率", "detail": f"样本覆盖 {day_count} 个交易日，平均每天 {len(trades) / day_count:.1f} 笔。"},
    ]
    if avg_hold_days is not None:
        shadow_rules.append({"title": "持仓节奏", "detail": f"FIFO 估算平均持有 {avg_hold_days:.2f} 天，可作为影子策略默认退出窗口。"})
    if avg_win is not None or avg_loss is not None:
        shadow_rules.append({"title": "止盈止损雏形", "detail": f"平均盈利 {avg_win or 0:,.0f} / 平均亏损 {avg_loss or 0:,.0f}，先用真实盈亏分布校准止盈止损。"})

    attribution = _strategy_attribution(trades, wanted_asset_class, owner_id=owner_id)

    return {
        "ok": True,
        "source": source,
        "asset_class": wanted_asset_class,
        "start_date": start,
        "end_date": end,
        "filename": filename,
        "row_count": len(raw_rows),
        "parsed_count": len(trades),
        "normalized_count": len(normalized),
        "filtered_count": len(filtered),
        "duplicate_count": duplicate_count,
        "warnings": warnings,
        "summary": {
            "total_trades": len(trades),
            "stock_trades": sum(1 for t in trades if t.get("asset_class") == "stock"),
            "option_trades": sum(1 for t in trades if t.get("asset_class") == "options"),
            "symbols": len(symbols),
            "days": day_count,
            "buy_count": sides.get("buy", 0),
            "sell_count": sides.get("sell", 0),
            "unknown_side_count": sides.get("unknown", 0),
            "total_turnover": total_turnover,
            "total_fee": total_fee,
            "total_pnl": sum(pnl_values) if pnl_values else None,
            "win_rate_pct": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_loss_ratio": profit_loss_ratio,
            "avg_hold_days": avg_hold_days,
            "approx_roundtrips": approx_roundtrips,
            "top_symbol": top_symbol,
            "top_symbol_share_pct": top_count / len(trades) * 100,
        },
        "behavior": behavior,
        "shadow_rules": shadow_rules,
        "strategy_attribution": attribution["summary"],
        "strategy_stats": attribution["strategy_stats"],
        "attributed_trades": attribution["attributed_trades"],
        "symbol_stats": [
            {"symbol": sym, **stats}
            for sym, stats in sorted(sym_stats.items(), key=lambda x: x[1]["turnover"], reverse=True)[:10]
        ],
        "daily_stats": [
            {"date": day, **stats}
            for day, stats in sorted(daily.items(), key=lambda x: x[0], reverse=True)[:10]
        ],
        "field_mapping": {field: hits.most_common(1)[0][0] for field, hits in field_hits.items() if hits},
    }


def _self_check() -> None:
    sample = "成交日期,证券代码,买卖方向,成交数量,成交价格,已实现盈亏,手续费\n2026-06-01,QQQ.US,买入,10,700,,1\n2026-06-02,QQQ.US,卖出,10,710,100,1\n"
    out = analyze_shadow_journal_csv(sample, "demo.csv")
    assert out["ok"] is True
    assert out["summary"]["total_trades"] == 2
    assert out["summary"]["win_rate_pct"] == 100
    assert "strategy_attribution" in out
    assert "strategy_stats" in out
    option_sample = "date,symbol,side,quantity,price\n2026-06-01,QQQ260603C744000.US,buy,1,1.9\n"
    option_out = analyze_shadow_journal_csv(option_sample, "demo.csv", asset_class="options")
    assert option_out["ok"] is True
    assert option_out["summary"]["option_trades"] == 1
    assert "attributed_trades" in option_out


if __name__ == "__main__":
    _self_check()
