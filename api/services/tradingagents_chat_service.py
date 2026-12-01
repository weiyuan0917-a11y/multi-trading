"""Conversational TradingAgents orchestration over the project's MCP tools.

The existing TradingAgents page is useful for long form research reports. This
module adds a smaller tool-calling loop for interactive requests such as
backtests, news lookup, trade review, and account inspection. Live trading
tools are intentionally gated behind an explicit confirmation supplied by the
caller; a language model never gets an implicit permission to place an order.
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.request
from datetime import datetime
from typing import Any, Callable


# Kept as a compatibility export for callers that imported the old constant.
# Tool discovery no longer uses this list: the MCP server registry is the
# source of truth, so newly registered tools are visible automatically.
TOOL_ALLOWLIST = {
    "get_account_info",
    "get_market_data",
    "analyze_stock",
    "get_historical_bars",
    "get_financials",
    "get_intraday",
    "get_watchlist",
    "get_positions",
    "get_orders",
    "check_risk",
    "get_risk_config",
    "list_strategies",
    "run_backtest",
    "compare_strategies",
    "run_option_backtest",
    "get_market_news",
    "get_market_sentiment",
    "get_macro_indicators",
    "get_market_analysis",
    "get_sector_rotation",
    "get_trade_history",
    "get_trade_statistics",
    "find_similar_trades",
    "generate_review",
    "analyze_decision_quality",
    "research_get_status",
    "research_get_snapshot",
    "research_get_fundamental_scores",
    "research_get_strategy_matrix_result",
    "agent_strategy_lab_status",
    "agent_strategy_lab_get_best_candidates",
}

TRADE_TOOL_NAMES = {
    "submit_order",
    "cancel_order",
    "submit_option_order_single_leg",
    "submit_option_order_multi_leg",
    "emergency_flatten",
    "set_risk_config",
}


def _mcp_tool_level(name: str) -> str:
    """Return the MCP registry's authorization level for a tool.

    Unknown names default to L2, matching the MCP server's own policy.  The
    server still performs the final authorization check when the call is sent.
    """
    try:
        from mcp_server.longport_mcp_server import TOOL_LEVELS

        return str(TOOL_LEVELS.get(str(name), "L2"))
    except Exception:
        return "L2"

MAX_TOOL_ROUNDS = 6
MAX_TOOL_CALLS = 10
MAX_CONTEXT_MESSAGES = 18
MAX_TOOL_OUTPUT_CHARS = 14000

FALLBACK_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "get_market_data": {"symbol": {"type": "string"}},
    "get_historical_bars": {"symbol": {"type": "string"}, "period": {"type": "string"}, "days": {"type": "integer"}},
    "get_financials": {"symbol": {"type": "string"}},
    "get_market_news": {"symbols": {"type": "string"}, "region": {"type": "string"}, "limit": {"type": "integer"}, "refresh": {"type": "boolean"}},
    "get_positions": {},
    "get_orders": {"status": {"type": "string"}},
    "get_account_info": {},
    "list_strategies": {},
    "run_backtest": {"symbol": {"type": "string"}, "strategy": {"type": "string"}, "days": {"type": "integer"}, "kline": {"type": "string"}, "initial_capital": {"type": "number"}, "params": {"type": "object"}},
    "compare_strategies": {"symbol": {"type": "string"}, "days": {"type": "integer"}, "kline": {"type": "string"}, "strategies": {"type": "array", "items": {"type": "string"}}},
    "get_trade_history": {"symbol": {"type": "string"}, "limit": {"type": "integer"}},
    "generate_review": {"period": {"type": "string"}, "symbol": {"type": "string"}},
    "analyze_decision_quality": {"days": {"type": "integer"}},
    "submit_order": {"symbol": {"type": "string"}, "action": {"type": "string"}, "quantity": {"type": "integer"}, "price": {"type": "number"}},
    "cancel_order": {"order_id": {"type": "string"}},
}


def _tool_dict(tool: Any) -> dict[str, Any]:
    name = str(getattr(tool, "name", "") or "")
    schema = getattr(tool, "inputSchema", None)
    if schema is None:
        schema = getattr(tool, "input_schema", None)
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}, "required": []}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": str(getattr(tool, "description", "") or "")[:1200],
            "parameters": schema,
        },
    }


def _load_mcp_tools() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load every tool from the in-process MCP registry.

    ``handle_list_tools`` is intentionally the only discovery API here.  This
    keeps the conversational agent synchronized with tools added to the MCP
    server without another allowlist that can silently go stale.
    """
    from mcp_server.longport_mcp_server import handle_list_tools, validate_tool_registry

    tools = asyncio.run(handle_list_tools())
    validation = asyncio.run(validate_tool_registry())
    if not validation.get("ok"):
        raise RuntimeError(f"MCP tool registry mismatch: {validation}")
    rows: dict[str, Any] = {}
    for tool in tools:
        name = _tool_dict(tool)["function"]["name"]
        if name:
            rows[name] = tool
    # Include L3 tools as schemas too. _execute_tool gates them until an
    # explicit confirmation, while the model can still prepare a confirmation
    # card with the exact arguments.
    selected = [_tool_dict(rows[name]) for name in sorted(rows)]
    return rows, selected


def _fallback_openai_tools() -> list[dict[str, Any]]:
    # If the typed MCP SDK cannot be imported, retain a generic callable entry
    # for every name known by the server registry. This keeps newly added tools
    # reachable while the normal path still supplies their exact schemas.
    fallback_rows = dict(FALLBACK_TOOL_SCHEMAS)
    try:
        from mcp_server.longport_mcp_server import TOOL_LEVELS
        from mcp_server.mcp_extensions import TOOL_DISPATCH

        for name in set(TOOL_LEVELS) | set(TOOL_DISPATCH):
            fallback_rows.setdefault(name, {})
    except Exception:
        pass
    rows: list[dict[str, Any]] = []
    for name, properties in sorted(fallback_rows.items()):
        required = ["symbol", "strategy"] if name == "run_backtest" else ["symbol"] if name in {"get_market_data", "get_financials"} else []
        rows.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"调用项目 MCP 工具 {name}",
                    "parameters": {"type": "object", "properties": properties, "required": required},
                },
            }
        )
    return rows


def _serialize_mcp_content(contents: Any) -> str:
    rows: list[str] = []
    for item in list(contents or []):
        text = getattr(item, "text", None)
        if text is not None:
            rows.append(str(text))
            continue
        try:
            rows.append(json.dumps(item, ensure_ascii=False, default=str))
        except Exception:
            rows.append(str(item))
    return "\n".join(rows).strip()[:MAX_TOOL_OUTPUT_CHARS]


def _json_from_text(text: str) -> Any:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        pass
    # MCP extensions sometimes wrap JSON in a short prefix or Markdown fence.
    fenced = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", raw, re.S | re.I)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except Exception:
            pass
    for start, end in ((raw.find("{"), raw.rfind("}")), (raw.find("["), raw.rfind("]"))):
        if start >= 0 and end > start:
            try:
                return json.loads(raw[start : end + 1])
            except Exception:
                continue
    return None


def _symbol_from_question(question: str, fallback: str, market: str) -> str:
    raw = str(fallback or "").strip().upper()
    question_text = str(question or "").upper()
    matches = list(re.finditer(r"(?<![A-Z0-9])([A-Z]{1,6})(?:\.(US|HK|SH|SZ|SG))?(?![A-Z0-9])", question_text))
    strategy_words = {"MA", "MACD", "RSI", "ADX", "US", "HK", "SH", "SZ", "SG"}
    suffixed = [match for match in matches if match.group(2)]
    candidates = suffixed or [match for match in matches if match.group(1) not in strategy_words]
    match = candidates[-1] if candidates else None
    market_hint = str(market or "").lower()
    has_cn_or_hk_hint = (
        market_hint in {"cn", "hk"}
        or any(token in question_text for token in ("港股", "香港", "A股", "上证", "深证", "沪深"))
    )
    if has_cn_or_hk_hint and re.search(r"(?<!\d)(\d{4,6})(?!\d)", question_text):
        # A standalone letter in text such as the "A" in A股 must not win
        # over an adjacent mainland numeric ticker.
        match = None
    if match:
        raw = match.group(1) + (f".{match.group(2)}" if match.group(2) else "")
    else:
        numeric = list(re.finditer(r"(?<!\d)(\d{1,6})\.(HK|SH|SZ)(?![A-Z0-9])", question_text))
        if not numeric:
            if has_cn_or_hk_hint:
                numeric_width = "1,6" if market_hint == "hk" or any(token in question_text for token in ("港股", "香港")) else "4,6"
                numeric = list(re.finditer(rf"(?<!\d)(\d{{{numeric_width}}})(?!\d)", question_text))
            else:
                numeric = []
        if numeric:
            numeric_match = numeric[-1]
            code = numeric_match.group(1)
            explicit_suffix = numeric_match.group(2) if numeric_match.lastindex and numeric_match.lastindex >= 2 else None
            if explicit_suffix:
                raw = f"{code}.{explicit_suffix}"
            else:
                text_market = str(market or "").lower()
                if any(token in question_text for token in ("港股", "香港", "HK")):
                    suffix = "HK"
                elif any(token in question_text for token in ("A股", "上证", "深证", "沪深", "SH", "SZ")):
                    suffix = "SH" if code.startswith("6") else "SZ"
                else:
                    suffix = {"hk": "HK", "cn": "SH"}.get(text_market, "US")
                raw = f"{code}.{suffix}"
    if "." in raw or not raw:
        return raw
    suffix = {"hk": "HK", "cn": "SH"}.get(str(market or "us").lower(), "US")
    return f"{raw}.{suffix}"


def _duration_days(question: str, default: int = 180) -> int:
    text = str(question or "")
    match = re.search(r"(?:最近|过去|近|回看)?\s*(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百]+)\s*(年|years?|个月|月|months?|天|日|days?)", text, re.I)
    if not match:
        return default
    raw_value = match.group(1)
    if re.fullmatch(r"\d+(?:\.\d+)?", raw_value):
        value = float(raw_value)
    else:
        digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "百": 100}
        if raw_value in digits:
            value = float(digits[raw_value])
        elif raw_value.endswith("十"):
            value = float(digits.get(raw_value[:-1], 1) * 10)
        elif "十" in raw_value:
            tens, ones = raw_value.split("十", 1)
            value = float(digits.get(tens, 1) * 10 + digits.get(ones, 0))
        else:
            value = float(default)
    unit = match.group(2).lower()
    if unit.startswith("年") or unit.startswith("year"):
        return max(30, min(3650, round(value * 365)))
    if unit.startswith("月") or unit.startswith("month"):
        return max(30, min(3650, round(value * 30)))
    return max(30, min(3650, round(value)))


def _ma_params(question: str) -> dict[str, int]:
    # Supports “5日/20日”, “5 和 20”, and leaves defaults untouched otherwise.
    numbers = [int(x) for x in re.findall(r"(?<![A-Za-z])\d{1,3}(?=\s*(?:日|天|day|days)?(?:\s*(?:和|/|,|、|\s)\s*)?)", question, re.I)]
    numbers = [n for n in numbers if 2 <= n <= 250]
    return {"fast": numbers[0], "slow": numbers[1]} if len(numbers) >= 2 and numbers[0] < numbers[1] else {}


_STRATEGY_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ma_cross", ("双均线", "均线交叉", "ma cross", "ma_cross")),
    ("rsi", ("rsi", "相对强弱", "超买超卖")),
    ("macd", ("macd", "金叉死叉")),
    ("bollinger", ("布林", "bollinger")),
    ("beiming", ("北冥", "北冥有鱼")),
    ("donchian_breakout", ("海龟", "唐奇安", "donchian", "突破策略")),
    ("supertrend", ("supertrend", "super trend")),
    ("adx_ma_filter", ("adx", "adx过滤", "趋势过滤均线")),
)


def _infer_backtest_kline(question: str) -> str:
    """Extract the requested candle size; daily is the safe default."""
    text = str(question or "").lower()
    minute_match = re.search(r"(?<![a-z])(?:周期|k线|bar)?\s*(1|5|10|15|30|60|120|240)\s*(?:分钟|min|m)(?![a-z])", text, re.I)
    if minute_match:
        value = int(minute_match.group(1))
        return {60: "1h", 120: "2h", 240: "4h"}.get(value, f"{value}m")
    if any(token in text for token in ("分时", "分钟线", "分钟k", "intraday", "盘中")):
        return "1m"
    hour_match = re.search(r"(?<![a-z])(1|2|4)\s*(?:小时|hour|h)(?![a-z])", text, re.I)
    if hour_match:
        return f"{hour_match.group(1)}h"
    return "1d"


def _infer_requested_strategies(question: str) -> list[str]:
    """Map Chinese/English strategy names and comparison wording to registry ids."""
    text = str(question or "").lower()
    selected = [name for name, aliases in _STRATEGY_ALIASES if any(alias in text for alias in aliases)]
    compare_requested = any(token in text for token in ("不同策略", "多策略", "各种策略", "所有策略", "策略对比", "横向对比", "分别回测"))
    if compare_requested:
        if selected:
            return list(dict.fromkeys(selected))
        try:
            from mcp_server.strategies import list_strategy_names

            return list_strategy_names()
        except Exception:
            return [name for name, _ in _STRATEGY_ALIASES]
    return selected[:1]


def infer_direct_tool_calls(question: str, symbol: str, market: str) -> list[tuple[str, dict[str, Any]]]:
    """Route unambiguous Chinese requests even when the LLM key is unavailable."""
    text = str(question or "").strip()
    low = text.lower()
    sym = _symbol_from_question(text, symbol, market)
    calls: list[tuple[str, dict[str, Any]]] = []

    # Explicit MCP invocation is useful for tools without a dedicated natural
    # language shortcut and for diagnosing a newly added tool before an LLM
    # prompt has learned its preferred wording. Arguments may be a JSON object.
    explicit = re.search(
        r"(?:调用|执行|使用)\s*(?:mcp\s*)?(?:工具\s*)?([a-z][a-z0-9_]{2,})",
        text,
        re.I,
    )
    if explicit:
        name = explicit.group(1)
        args: dict[str, Any] = {}
        json_args = _json_from_text(text[explicit.end() :])
        if isinstance(json_args, dict):
            args = json_args
        elif name in {"get_market_data", "analyze_stock", "get_financials", "get_historical_bars", "get_intraday"}:
            args = {"symbol": sym}
        return [(name, args)]

    if any(key in text for key in ("回测", "复测", "策略表现", "策略收益")):
        strategies = _infer_requested_strategies(text)
        common: dict[str, Any] = {"symbol": sym, "days": _duration_days(text, 180)}
        if (
            any(token in text.lower() for token in ("日线", "日k", "分时", "分钟", "intraday", "盘中"))
            or re.search(r"(?<![a-z])(?:1|5|10|15|30|60|120|240)\s*(?:分钟|min|m|小时|hour|h)\b", text, re.I)
        ):
            common["kline"] = _infer_backtest_kline(text)
        if len(strategies) > 1 or any(token in text.lower() for token in ("不同策略", "多策略", "各种策略", "所有策略", "策略对比", "横向对比", "分别回测")):
            common["strategies"] = strategies or []
            calls.append(("compare_strategies", common))
        else:
            strategy = strategies[0] if strategies else "ma_cross"
            calls.append(("run_backtest", {**common, "strategy": strategy, "params": _ma_params(text) if strategy == "ma_cross" else {}}))
    if any(key in low for key in ("历史k线", "历史行情", "历史蜡烛", "历史 bars", "历史bars")) and not calls:
        calls.append(
            (
                "get_historical_bars",
                {
                    "symbol": sym,
                    "period": _infer_backtest_kline(text),
                    "days": _duration_days(text, 30),
                    "limit": 2000,
                },
            )
        )
    if any(key in text for key in ("新闻", "消息", "催化", "公告")):
        calls.append(("get_market_news", {"symbols": sym, "region": market, "limit": 10, "refresh": True}))
    if any(key in text for key in ("复盘", "交易记录", "交易历史")):
        calls.append(("get_trade_history", {"symbol": sym, "limit": 50}))
    if "决策质量" in text:
        calls.append(("analyze_decision_quality", {"days": _duration_days(text, 30)}))
    if any(key in text for key in ("基本面", "财务", "估值", "盈利", "营收", "现金流", "市盈率", "PE")) and not calls:
        if sym:
            calls.append(("get_financials", {"symbol": sym}))
    if any(key in text for key in ("趋势", "技术分析", "技术结构", "关键价位", "看涨", "看跌", "怎么走", "行情分析")) and not calls:
        calls.append(("analyze_stock", {"symbol": sym}) if sym else ("get_market_analysis", {}))
    if any(key in text for key in ("当前价格", "实时行情", "报价", "股价")) and not calls:
        calls.append(("get_market_data", {"symbol": sym}))
    if any(key in text for key in ("买入", "卖出", "下单", "买", "卖")) and not calls:
        action = "sell" if any(key in text for key in ("卖出", "卖")) else "buy"
        qty_match = re.search(r"(\d[\d,]*)\s*(?:股|shares?|张)", text, re.I)
        quantity = int(qty_match.group(1).replace(",", "")) if qty_match else 0
        if quantity > 0:
            price_match = re.search(r"(?:价格|价|@)\s*([0-9]+(?:\.[0-9]+)?)", text, re.I)
            args: dict[str, Any] = {"symbol": sym, "action": action, "quantity": quantity}
            if price_match:
                args["price"] = float(price_match.group(1))
            calls.append(("submit_order", args))
    if any(key in text for key in ("撤单", "取消订单")) and not calls:
        order_match = re.search(r"(?:订单|撤单)\s*([A-Za-z0-9_-]+)", text, re.I)
        if order_match:
            calls.append(("cancel_order", {"order_id": order_match.group(1)}))
    if any(key in low for key in ("持仓", "账户", "订单")) and not calls:
        if "持仓" in text:
            calls.append(("get_positions", {}))
        elif "订单" in text:
            calls.append(("get_orders", {"status": "all"}))
        else:
            calls.append(("get_account_info", {}))
    return calls[:4]


def _chat_config() -> dict[str, Any]:
    import os

    provider = str(os.getenv("TRADINGAGENTS_LLM_PROVIDER", "openai")).strip().lower() or "openai"
    if provider == "deepseek":
        return {
            "provider": provider,
            "api_key": str(os.getenv("DEEPSEEK_API_KEY", "")).strip(),
            "base_url": str(os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")).rstrip("/"),
            "model": str(os.getenv("TRADINGAGENTS_QUICK_MODEL") or os.getenv("TRADINGAGENTS_DEEP_MODEL") or "deepseek-chat").strip(),
        }
    return {
        "provider": provider,
        "api_key": str(os.getenv("OPENAI_API_KEY", "")).strip(),
        "base_url": str(os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/"),
        "model": str(os.getenv("TRADINGAGENTS_QUICK_MODEL") or os.getenv("TRADINGAGENTS_DEEP_MODEL") or "gpt-5.4-mini").strip(),
    }


def _request_completion(config: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": config["model"],
        "messages": messages,
        "temperature": 0.15,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    request = urllib.request.Request(
        f"{config['base_url']}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {config['api_key']}", "Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        parsed = json.loads(response.read().decode("utf-8", errors="ignore"))
    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    return choices[0].get("message") if choices and isinstance(choices[0], dict) else {}


def _system_prompt() -> str:
    return (
        "你是 MultiTrading 的 TradingAgents 对话助手，必须使用简体中文。"
        "当前消息中的 MCP 工具定义来自项目的完整注册表，所有已注册工具都可以调用；不要假设只有少数常用工具。"
        "你可以调用这些 MCP 工具完成行情、历史K线、财务、新闻、策略回测、研究、交易记录和复盘。"
        "凡是用户要求回测，必须调用 run_backtest 或 compare_strategies，不能凭空估算收益；"
        "用户说‘最近N年’时把 N 年换算为约 N*365 天，并在回答中说明实际数据区间。"
        "工具返回的数据优先于你的记忆，回答要区分数据、推断和建议。"
        "涉及 MCP L3 工具时，先解释参数并要求用户明确确认；没有明确确认不得执行。"
        "不要输出隐藏思维过程，只展示简洁的工具进度、结果和风险提示。"
    )


def _tool_result_summary(name: str, text: str) -> str:
    data = _json_from_text(text)
    if name == "run_backtest" and isinstance(data, dict):
        metrics = data.get("收益指标") or {}
        trades = data.get("交易统计") or {}
        return (
            f"### {data.get('股票代码', '-') } {data.get('策略名称', '策略')} 回测\n"
            f"- 区间：{data.get('回测区间', '-')}\n"
            f"- 总收益：{metrics.get('总收益率', '-')}，年化：{metrics.get('年化收益率', '-')}\n"
            f"- 最大回撤：{metrics.get('最大回撤', '-')}，夏普：{metrics.get('夏普比率', '-')}\n"
            f"- 交易：{trades.get('总交易次数', '-')} 次，胜率：{trades.get('胜率', '-')}，盈亏比：{trades.get('盈亏比', '-')}\n"
            "\n以上为历史模拟结果，不代表未来收益。"
        )
    if name == "compare_strategies" and isinstance(data, dict):
        rows = data.get("策略对比排名") or []
        lines = [
            f"### {data.get('股票代码', '-')} 多策略回测对比",
            f"- 区间：{data.get('回测区间', '-')} · K线：{data.get('K线周期', '1d')}",
        ]
        for idx, row in enumerate(rows[:12], start=1):
            lines.append(
                f"{idx}. {row.get('策略', '-')}：收益 {row.get('总收益率', '-')}, "
                f"回撤 {row.get('最大回撤', '-')}, 夏普 {row.get('夏普比率', '-')}, "
                f"交易 {row.get('交易次数', '-')} 次"
            )
        return "\n".join(lines) + "\n\n以上为历史模拟结果，不代表未来收益。"
    if name == "get_market_news" and isinstance(data, dict):
        return f"### 新闻工具结果\n```json\n{json.dumps(data, ensure_ascii=False, indent=2)[:9000]}\n```"
    return f"### {name}\n```text\n{text[:9000]}\n```"


def _execute_compatibility_tool(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Use the same project service layer when the optional MCP SDK cannot import."""
    if name == "get_market_data":
        from api.main import internal_longport_quote

        symbol = str(args.get("symbol") or "").strip().upper()
        try:
            payload = internal_longport_quote(symbol=symbol, x_local_owner=None, x_api_key=None, authorization=None)
        except Exception as exc:
            payload = {
                "symbol": symbol,
                "available": False,
                "reason": "market_data_unavailable",
                "detail": str(exc),
                "source": "api_compatibility",
            }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        status = "completed" if payload.get("available") else "failed"
        return text, {"status": status, "data": payload, "execution_path": "api_compatibility"}
    if name == "run_backtest":
        from api.main import BacktestEngine, _fetch_bars_calendar_days
        from mcp_server.strategies import get_strategy

        symbol = str(args.get("symbol") or "").strip().upper()
        days = max(30, min(3650, int(args.get("days") or 180)))
        kline = str(args.get("kline") or args.get("period") or "1d").strip().lower()
        bars = _fetch_bars_calendar_days(symbol, days, kline)
        if not bars:
            return "无法获取历史数据。", {"status": "failed", "data": None, "execution_path": "api_compatibility"}
        strategy_name = str(args.get("strategy") or "ma_cross")
        strategy_fn = get_strategy(strategy_name, args.get("params") if isinstance(args.get("params"), dict) else {})
        engine = BacktestEngine(
            bars=bars,
            symbol=symbol,
            strategy_name=strategy_fn.__name__,
            strategy_fn=strategy_fn,
            initial_capital=float(args.get("initial_capital") or 100000),
        )
        summary = engine.run().to_summary()
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        return text, {"status": "completed", "data": summary, "execution_path": "api_compatibility"}
    if name == "compare_strategies":
        from api.main import BacktestEngine, _fetch_bars_calendar_days
        from mcp_server.strategies import get_strategy, list_strategy_names

        symbol = str(args.get("symbol") or "").strip().upper()
        days = max(30, min(3650, int(args.get("days") or 180)))
        kline = str(args.get("kline") or args.get("period") or "1d").strip().lower()
        names = args.get("strategies")
        strategies = [str(x) for x in names if str(x).strip()] if isinstance(names, list) else list_strategy_names()
        bars = _fetch_bars_calendar_days(symbol, days, kline)
        if not bars:
            return "无法获取历史数据。", {"status": "failed", "data": None, "execution_path": "api_compatibility"}
        rows: list[dict[str, Any]] = []
        for strategy_name in strategies:
            try:
                strategy_fn = get_strategy(strategy_name, {})
                summary = BacktestEngine(
                    bars=bars,
                    symbol=symbol,
                    strategy_name=strategy_fn.__name__,
                    strategy_fn=strategy_fn,
                    initial_capital=float(args.get("initial_capital") or 100000),
                ).run().to_summary()
                metrics = summary.get("收益指标") or {}
                trades = summary.get("交易统计") or {}
                rows.append({
                    "策略": summary.get("策略名称") or strategy_name,
                    "总收益率": metrics.get("总收益率", "-"),
                    "年化收益率": metrics.get("年化收益率", "-"),
                    "最大回撤": metrics.get("最大回撤", "-"),
                    "夏普比率": metrics.get("夏普比率", "-"),
                    "胜率": trades.get("胜率", "-"),
                    "交易次数": trades.get("总交易次数", "-"),
                })
            except Exception as exc:
                rows.append({"策略": strategy_name, "错误": str(exc)})
        result = {"股票代码": symbol, "回测区间": f"近 {days} 天", "K线周期": kline, "策略对比排名": rows}
        text = json.dumps(result, ensure_ascii=False, indent=2)
        return text, {"status": "completed", "data": result, "execution_path": "api_compatibility"}
    if name == "get_historical_bars":
        from api.main import internal_longport_history_bars

        symbol = str(args.get("symbol") or "").strip().upper()
        days = max(1, min(3650, int(args.get("days") or 180)))
        period = str(args.get("period") or args.get("kline") or "1d").strip().lower()
        try:
            payload = internal_longport_history_bars(
                symbol=symbol,
                days=days,
                kline=period,
                fresh=bool(args.get("fresh", False)),
                authorization=None,
                x_local_owner=None,
                x_api_key=None,
            )
        except Exception as exc:
            payload = {
                "symbol": symbol,
                "kline": period,
                "days": days,
                "items": [],
                "available": False,
                "source": "api_compatibility",
                "reason": "history_data_unavailable",
                "detail": str(exc),
            }
        payload = payload if isinstance(payload, dict) else {"symbol": symbol, "items": []}
        rows = payload.get("items") if isinstance(payload.get("items"), list) else []
        text = json.dumps(payload, ensure_ascii=False)
        status = "completed" if rows else "failed"
        return text, {"status": status, "data": payload, "execution_path": "api_compatibility"}
    if name == "get_market_news":
        from api.services.market_news_service import get_market_news_feed

        symbols = [x.strip() for x in str(args.get("symbols") or "").split(",") if x.strip()]
        payload = get_market_news_feed(
            symbols=symbols,
            region=str(args.get("region") or "all"),
            limit=int(args.get("limit") or 10),
            refresh=bool(args.get("refresh")),
        )
        return json.dumps(payload, ensure_ascii=False), {"status": "completed", "data": payload, "execution_path": "api_compatibility"}
    return None


def _execute_tool(name: str, args: dict[str, Any], *, allow_trade: bool, confirmation_token: str | None) -> tuple[str, dict[str, Any]]:
    tool_level = _mcp_tool_level(name)
    if tool_level == "L3" and not allow_trade:
        pending = {"name": name, "arguments": args}
        return (
            "需要确认后才能执行实盘操作。请核对工具和参数后点击确认。",
            {
                "status": "confirmation_required",
                "pending_action": pending,
                "tool_level": tool_level,
            },
        )
    call_args = dict(args)
    if confirmation_token:
        call_args["confirmation_token"] = confirmation_token
    try:
        from mcp_server.longport_mcp_server import handle_call_tool

        contents = asyncio.run(handle_call_tool(name, call_args))
        text = _serialize_mcp_content(contents)
        parsed = _json_from_text(text)
        history_empty = name == "get_historical_bars" and isinstance(parsed, dict) and not (parsed.get("items") or parsed.get("bars") or [])
        quote_unavailable = name == "get_market_data" and (
            any(marker in text for marker in ("获取行情失败", "tool_not_found", "internal_error", "Unexpected UTF-8 BOM"))
            or (isinstance(parsed, dict) and parsed.get("available") is False)
        )
        if name in {"run_backtest", "get_historical_bars", "get_market_data"} and (
            any(marker in text for marker in ("回测失败", "无法获取", "tool_not_found", "internal_error", "Unexpected UTF-8 BOM"))
            or history_empty
            or quote_unavailable
        ):
            compatibility = _execute_compatibility_tool(name, call_args)
            if compatibility is not None:
                compat_text, compat_meta = compatibility
                compat_meta["mcp_error"] = text[:300]
                return compat_text, compat_meta
        return text, {
            "status": "completed",
            "data": _json_from_text(text),
            "execution_path": "mcp",
            "tool_level": tool_level,
        }
    except Exception as mcp_error:
        compatibility = _execute_compatibility_tool(name, call_args)
        if compatibility is not None:
            text, meta = compatibility
            meta["mcp_error"] = str(mcp_error)[:300]
            return text, meta
        raise


def run_tradingagents_chat(
    *,
    messages: list[dict[str, Any]],
    symbol: str,
    market: str,
    owner_id: str = "",
    allow_trade: bool = False,
    confirmation_token: str | None = None,
    confirmed_tool_call: dict[str, Any] | None = None,
    event_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run a bounded MCP tool loop and return a UI-friendly result payload."""
    del owner_id  # owner environment is applied by the API worker before entry.
    history = [
        {"role": str(row.get("role") or "user"), "content": str(row.get("content") or "")[:8000]}
        for row in (messages or [])[-MAX_CONTEXT_MESSAGES:]
        if str(row.get("role") or "") in {"user", "assistant"} and str(row.get("content") or "").strip()
    ]
    question = next((row["content"] for row in reversed(history) if row["role"] == "user"), "")
    tool_trace: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    pending_action: dict[str, Any] | None = None

    def emit(event: dict[str, Any]) -> None:
        if event_callback:
            try:
                event_callback(event)
            except Exception:
                pass

    if confirmed_tool_call:
        calls = [(str(confirmed_tool_call.get("name") or ""), dict(confirmed_tool_call.get("arguments") or {}))]
    else:
        calls = infer_direct_tool_calls(question, symbol, market)

    config = _chat_config()
    has_model = bool(config.get("api_key") and config.get("model") and config.get("base_url"))
    mcp_rows: dict[str, Any] = {}
    openai_tools: list[dict[str, Any]] = []
    registry_source = "unavailable"
    try:
        # Load the registry for every request, including direct intent routes,
        # so explicit confirmations and validation use the same complete tool
        # set as the LLM tool-calling path.
        mcp_rows, discovered_tools = _load_mcp_tools()
        registry_source = "mcp"
        emit({"kind": "tool_registry_loaded", "count": len(mcp_rows), "source": registry_source})
        if has_model and not calls:
            openai_tools = discovered_tools
    except Exception as exc:
        emit({"kind": "tool_registry_error", "message": str(exc)[:300]})
        if has_model and not calls:
            openai_tools = _fallback_openai_tools()
            registry_source = "fallback"

    def run_one(name: str, args: dict[str, Any]) -> str:
        nonlocal pending_action
        if not name or (mcp_rows and name not in mcp_rows):
            return "未知或未启用的工具。"
        started = datetime.now().isoformat()
        emit({"kind": "tool_call", "name": name, "arguments": args, "status": "running", "ts": started})
        try:
            text, meta = _execute_tool(name, args, allow_trade=allow_trade, confirmation_token=confirmation_token)
            row = {
                "name": name,
                "arguments": args,
                "status": meta.get("status", "completed"),
                "execution_path": meta.get("execution_path", "mcp"),
                "tool_level": meta.get("tool_level", _mcp_tool_level(name)),
                "output": text[:MAX_TOOL_OUTPUT_CHARS],
                "ts": started,
            }
            tool_trace.append(row)
            if meta.get("pending_action"):
                pending_action = meta["pending_action"]
            if meta.get("data") is not None:
                artifacts.append({"type": name, "data": meta.get("data")})
            emit({"kind": "tool_call", "name": name, "arguments": args, "status": row["status"], "ts": datetime.now().isoformat()})
            return text
        except Exception as exc:
            text = f"工具调用失败：{exc}"
            tool_trace.append({"name": name, "arguments": args, "status": "failed", "output": text, "ts": started})
            emit({"kind": "tool_call", "name": name, "status": "failed", "message": str(exc)[:500], "ts": datetime.now().isoformat()})
            return text

    # Clear, machine-detectable requests are executed directly so a missing or
    # tool-unaware model still supports the core workflow.
    if calls:
        direct_outputs: list[str] = []
        for name, args in calls:
            direct_outputs.append(run_one(name, args))
            if pending_action:
                break
        final_text = "\n\n".join(_tool_result_summary(name, output) for (name, _), output in zip(calls, direct_outputs))
        if has_model and not pending_action:
            try:
                summary_messages = [
                    {"role": "system", "content": _system_prompt() + "请基于工具结果回答用户，保留关键指标，不要重复调用工具。"},
                    *history,
                    {"role": "user", "content": f"用户问题：{question}\n\n工具结果：\n{final_text}"},
                ]
                message = _request_completion(config, summary_messages, None)
                final_text = str(message.get("content") or "").strip() or final_text
            except Exception as exc:
                emit({"kind": "chat_fallback", "message": str(exc)[:300], "ts": datetime.now().isoformat()})
        if pending_action:
            final_text += "\n\n请核对上面的操作参数，明确回复或点击“确认执行”后才会提交。"
        return {
            "symbol": _symbol_from_question(question, symbol, market),
            "market": market,
            "question": question,
            "assistant_message_markdown": final_text,
            "report_markdown": final_text,
            "tool_trace": tool_trace,
            "artifacts": artifacts,
            "pending_action": pending_action,
            "tool_registry": {"count": len(mcp_rows), "source": registry_source},
            "generated_at": datetime.now().isoformat(),
        }

    if not has_model:
        text = "当前未配置 TradingAgents 的 LLM API Key。你可以直接输入‘用双均线回测 TSLA 最近5年’、‘查看 TSLA 新闻’或‘生成交易复盘’，系统会调用对应 MCP 工具。"
        return {"symbol": symbol, "market": market, "question": question, "assistant_message_markdown": text, "report_markdown": text, "tool_trace": [], "artifacts": [], "tool_registry": {"count": len(mcp_rows), "source": registry_source}, "generated_at": datetime.now().isoformat()}

    llm_messages: list[dict[str, Any]] = [{"role": "system", "content": _system_prompt()}, *history]
    for _round in range(MAX_TOOL_ROUNDS):
        message = _request_completion(config, llm_messages, openai_tools)
        tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
        if not tool_calls:
            final_text = str(message.get("content") or "").strip() or "模型没有返回文本结果。"
            return {
                "symbol": _symbol_from_question(question, symbol, market),
                "market": market,
                "question": question,
                "assistant_message_markdown": final_text,
                "report_markdown": final_text,
                "tool_trace": tool_trace,
                "artifacts": artifacts,
                "pending_action": pending_action,
                "tool_registry": {"count": len(mcp_rows), "source": registry_source},
                "generated_at": datetime.now().isoformat(),
            }
        assistant_call = {"role": "assistant", "content": message.get("content"), "tool_calls": tool_calls}
        llm_messages.append(assistant_call)
        for call in tool_calls[: max(0, MAX_TOOL_CALLS - len(tool_trace))]:
            fn = call.get("function") if isinstance(call, dict) else {}
            name = str(fn.get("name") or "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            output = run_one(name, args if isinstance(args, dict) else {})
            llm_messages.append({"role": "tool", "tool_call_id": call.get("id") or name, "content": output})
            if pending_action:
                return {
                    "symbol": _symbol_from_question(question, symbol, market),
                    "market": market,
                    "question": question,
                    "assistant_message_markdown": "我已生成待确认的交易操作，请先核对参数。",
                    "report_markdown": "我已生成待确认的交易操作，请先核对参数。",
                    "tool_trace": tool_trace,
                    "artifacts": artifacts,
                    "pending_action": pending_action,
                    "tool_registry": {"count": len(mcp_rows), "source": registry_source},
                    "generated_at": datetime.now().isoformat(),
                }
        if len(tool_trace) >= MAX_TOOL_CALLS:
            break
    final_text = "工具调用次数达到本轮上限。\n\n" + "\n\n".join(_tool_result_summary(row["name"], row.get("output", "")) for row in tool_trace)
    return {"symbol": _symbol_from_question(question, symbol, market), "market": market, "question": question, "assistant_message_markdown": final_text, "report_markdown": final_text, "tool_trace": tool_trace, "artifacts": artifacts, "pending_action": pending_action, "tool_registry": {"count": len(mcp_rows), "source": registry_source}, "generated_at": datetime.now().isoformat()}
