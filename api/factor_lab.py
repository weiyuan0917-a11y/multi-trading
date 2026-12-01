from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, pstdev
from typing import Any, Callable

import numpy as np
import pandas as pd

from mcp_server.backtest_engine import coerce_bar_datetime
from api.factor_lab_sessions import calendar_for, completed_session
from api.factor_lab_fundamentals import build_pit_fundamental_panels


FACTOR_LAB_VERSION = "factor_lab_v1"
_FACTOR_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_SUPPORTED_FAMILIES = {
    "momentum",
    "reversal",
    "volatility",
    "volume_ratio",
    "price_volume_confirm",
    "volume_growth",
    "volume_slope",
    "volume_acceleration",
    "volume_surprise",
    "return_slope",
    "momentum_acceleration",
    "trend_efficiency",
    "downside_volatility",
    "volume_volatility",
    "volume_persistence",
    "price_volume_correlation",
    "price_volume_divergence",
    "dollar_volume_growth",
    "amihud_illiquidity",
    "atr",
    "intraday_range",
    "upper_shadow",
    "lower_shadow",
    "gap",
    "fundamental_metric",
}
_FAMILY_LABELS = {
    "momentum": "动量",
    "reversal": "反转",
    "volatility": "低波动",
    "volume_ratio": "量能比",
    "price_volume_confirm": "量价确认",
    "volume_growth": "量能增长",
    "volume_slope": "量能斜率",
    "volume_acceleration": "量能加速度",
    "volume_surprise": "异常量能",
    "return_slope": "收益趋势斜率",
    "momentum_acceleration": "动量加速度",
    "trend_efficiency": "趋势效率",
    "downside_volatility": "下行波动",
    "volume_volatility": "量能稳定性",
    "volume_persistence": "量能持续性",
    "price_volume_correlation": "量价相关",
    "price_volume_divergence": "量价背离",
    "dollar_volume_growth": "成交额增长",
    "amihud_illiquidity": "Amihud 流动性",
    "atr": "ATR 波动",
    "intraday_range": "日内振幅",
    "upper_shadow": "上影线",
    "lower_shadow": "下影线",
    "gap": "跳空",
    "fundamental_metric": "点时基本面",
}
_WINDOW_FAMILY_DEFAULTS = {
    "momentum": 20,
    "reversal": 5,
    "volatility": 20,
    "volume_growth": 10,
    "volume_slope": 20,
    "volume_surprise": 20,
    "return_slope": 20,
    "trend_efficiency": 20,
    "downside_volatility": 20,
    "volume_volatility": 20,
    "volume_persistence": 20,
    "price_volume_correlation": 20,
    "price_volume_divergence": 20,
    "amihud_illiquidity": 20,
    "atr": 20,
    "intraday_range": 20,
    "upper_shadow": 20,
    "lower_shadow": 20,
    "gap": 20,
}
_SHORT_LONG_FAMILY_DEFAULTS = {
    "volume_ratio": (5, 20),
    "volume_acceleration": (5, 20),
    "momentum_acceleration": (5, 20),
    "dollar_volume_growth": (5, 20),
}
_SUPPORTED_FUNDAMENTAL_METRICS = (
    "net_margin_ttm",
    "gross_margin_ttm",
    "market_cap",
    "float_market_cap",
)
_FAMILY_FEASIBILITY_SPECS: dict[str, dict[str, Any]] = {
    "momentum": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (2, 504)},
        "history_offsets": {"window": 1},
        "window_rule": "window + 1 consecutive daily close observations",
    },
    "reversal": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (2, 60)},
        "history_offsets": {"window": 1},
        "window_rule": "window + 1 consecutive daily close observations",
    },
    "volatility": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "window returns require window + 1 consecutive daily close observations",
    },
    "volume_ratio": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"short_window": (2, 60), "long_window": (5, 252)},
        "history_offsets": {"short_window": 0, "long_window": 0},
        "window_rule": "each rolling volume window requires consecutive positive daily volume observations",
    },
    "price_volume_confirm": {
        "required_fields": ("close", "volume"),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"price_window": (2, 252), "volume_window": (5, 252)},
        "history_offsets": {"price_window": 1, "volume_window": 0},
        "window_rule": "price_window + 1 close observations and volume_window positive volume observations",
    },
    "volume_growth": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (2, 120)},
        "history_offsets": {"window": 1},
        "window_rule": "window + 1 consecutive positive daily volume observations",
    },
    "volume_slope": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (3, 120)},
        "history_offsets": {"window": 0},
        "window_rule": "window consecutive positive daily volume observations",
    },
    "volume_acceleration": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"short_window": (3, 60), "long_window": (5, 252)},
        "history_offsets": {"short_window": 0, "long_window": 0},
        "window_rule": "long_window positive volume observations; short_window must be smaller",
    },
    "volume_surprise": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "current volume plus window prior positive volume observations",
    },
    "return_slope": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (3, 252)},
        "history_offsets": {"window": 0},
        "window_rule": "window consecutive daily close observations",
    },
    "momentum_acceleration": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"short_window": (2, 60), "long_window": (5, 252)},
        "history_offsets": {"short_window": 1, "long_window": 1},
        "window_rule": "long_window + 1 close observations; short_window must be smaller",
    },
    "trend_efficiency": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (2, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "window + 1 consecutive daily close observations",
    },
    "downside_volatility": {
        "required_fields": ("close",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "window returns require window + 1 consecutive daily close observations",
    },
    "volume_volatility": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "window volume changes require window + 1 positive volume observations",
    },
    "volume_persistence": {
        "required_fields": ("volume",),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 2},
        "window_rule": "lag-1 correlation over window changes requires window + 2 positive volume observations",
    },
    "price_volume_correlation": {
        "required_fields": ("close", "volume"),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "window paired price and volume changes require window + 1 observations",
    },
    "price_volume_divergence": {
        "required_fields": ("close", "volume"),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "normalized price and volume slopes require window + 1 observations",
    },
    "dollar_volume_growth": {
        "required_fields": ("close", "volume"),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"short_window": (2, 60), "long_window": (5, 252)},
        "history_offsets": {"short_window": 0, "long_window": 0},
        "window_rule": "long_window close and positive volume observations; short_window must be smaller",
    },
    "amihud_illiquidity": {
        "required_fields": ("close", "volume"),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "window returns and traded values require window + 1 observations",
    },
    "atr": {
        "required_fields": ("high", "low", "close"),
        "evaluation_fields": ("open", "high", "low", "close"),
        "parameter_bounds": {"window": (5, 252)},
        "history_offsets": {"window": 1},
        "window_rule": "true range requires high, low, prior close and window + 1 daily observations",
    },
    "intraday_range": {
        "required_fields": ("high", "low", "close"),
        "evaluation_fields": ("open", "high", "low", "close"),
        "parameter_bounds": {"window": (2, 252)},
        "history_offsets": {"window": 0},
        "window_rule": "window consecutive daily high/low/close observations",
    },
    "upper_shadow": {
        "required_fields": ("open", "high", "close"),
        "evaluation_fields": ("open", "high", "low", "close"),
        "parameter_bounds": {"window": (2, 120)},
        "history_offsets": {"window": 0},
        "window_rule": "window consecutive daily open/high/close observations",
    },
    "lower_shadow": {
        "required_fields": ("open", "low", "close"),
        "evaluation_fields": ("open", "high", "low", "close"),
        "parameter_bounds": {"window": (2, 120)},
        "history_offsets": {"window": 0},
        "window_rule": "window consecutive daily open/low/close observations",
    },
    "gap": {
        "required_fields": ("open", "close"),
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {"window": (2, 120)},
        "history_offsets": {"window": 1},
        "window_rule": "window + 1 consecutive daily open/close observations",
    },
    # Fundamental metrics are selected by name rather than by a numeric
    # lookback.  Their actual availability is supplied by the frozen PIT
    # context in ``prepare_factor_feasibility_report``.
    "fundamental_metric": {
        "required_fields": _SUPPORTED_FUNDAMENTAL_METRICS,
        "evaluation_fields": ("open", "close"),
        "parameter_bounds": {},
        "history_offsets": {},
        "window_rule": "metric values become usable only after their PIT filing availability date",
    },
}
_UNSUPPORTED_RESEARCH_REQUIREMENTS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "fundamental_financial_data",
        (
            "\u57fa\u672c\u9762", "\u8d22\u62a5", "\u8d22\u52a1\u62a5\u8868", "\u5b63\u62a5", "\u5b63\u5ea6\u8d22\u62a5", "\u5b63\u5ea6\u5229\u6da6", "\u5b63\u5ea6\u5229\u6da6\u7387", "\u5b63\u5ea6\u6bdb\u5229\u7387", "\u5b63\u5ea6\u51c0\u5229\u7387", "\u8425\u6536", "\u6536\u5165", "\u5229\u6da6", "\u5229\u6da6\u7387", "\u51c0\u5229\u6da6", "\u51c0\u5229\u7387", "\u6bdb\u5229\u7387", "\u8425\u4e1a\u5229\u6da6\u7387", "\u7ecf\u8425\u5229\u6da6\u7387", "\u4f30\u503c", "\u5e02\u503c", "\u603b\u5e02\u503c", "\u6d41\u901a\u5e02\u503c", "\u5e02\u4f01\u7387", "\u5e02\u9500\u7387", "\u5e02\u76c8\u7387", "\u5e02\u51c0\u7387", "\u73b0\u91d1\u6d41", "\u8d44\u4ea7\u8d1f\u503a", "\u6bcf\u80a1\u6536\u76ca",
            "fundamental", "earnings", "revenue", "quarterly earnings", "quarterly profit", "profit margin", "net margin", "gross margin", "operating margin", "valuation", "market cap", "market capitalization", "market capitalisation", "market value", "float market cap", "free float market cap", "enterprise value", "balance sheet", "income statement", "cash flow", "p/e", "p/b", "p/s", "eps", "roe", "roa",
        ),
        "requires fundamental or financial-statement fields; this run fetches daily open, close, and volume only",
    ),
    (
        "news_or_sentiment",
        (
            "\u65b0\u95fb", "\u8206\u60c5", "\u60c5\u7eea\u6307\u6570", "\u516c\u544a", "\u4e8b\u4ef6\u9a71\u52a8", "news sentiment", "sentiment score", "social sentiment", "event driven",
        ),
        "requires news, filings, or sentiment data; this run fetches daily open, close, and volume only",
    ),
    (
        "intraday_or_order_book",
        (
            "\u5206\u65f6", "\u9010\u7b14", "\u76d8\u53e3", "\u59d4\u6258\u7c3f", "\u8ba2\u5355\u7c3f", "intraday", "minute bar", "order book", "tick data",
        ),
        "requires intraday or order-book data; this run fetches daily bars only",
    ),
    (
        "options_or_derivatives",
        (
            "\u671f\u6743", "\u9690\u542b\u6ce2\u52a8\u7387", "greeks", "implied volatility", "options chain",
        ),
        "requires options or derivatives data; this run fetches daily stock bars only",
    ),
)
_STORE_LOCK = threading.RLock()


class FactorLabError(ValueError):
    pass


def factor_catalog() -> dict[str, Any]:
    catalog = {
        "version": FACTOR_LAB_VERSION,
        "execution_mode": "shadow_only",
        "families": {
            "momentum": {"label": "动量", "description": "过去一段时间的相对强势是否会延续。", "params": {"window": [2, 504]}, "formula": "close / delay(close, window) - 1"},
            "reversal": {"label": "反转", "description": "短期涨跌压力是否会在下一持有期部分修复。", "params": {"window": [2, 60]}, "formula": "-(close / delay(close, window) - 1)"},
            "volatility": {"label": "低波动", "description": "较低历史波动是否对应更稳健的横截面收益。", "params": {"window": [5, 252]}, "formula": "-std(return(close, 1), window)"},
            "volume_ratio": {
                "label": "量能比",
                "description": "近期成交量相对长期基线是否代表参与度增加。",
                "params": {"short_window": [2, 60], "long_window": [5, 252]},
                "formula": "mean(volume, short_window) / mean(volume, long_window) - 1",
            },
            "price_volume_confirm": {
                "label": "量价确认",
                "description": "价格趋势是否同时获得成交量参与度支持。",
                "params": {"price_window": [2, 252], "volume_window": [5, 252]},
                "formula": "momentum(price_window) * clip(volume / mean(volume, volume_window), 0, 3)",
            },
            "volume_growth": {
                "label": "量能增长",
                "description": "成交量相对自身历史是否持续增长。",
                "params": {"window": [2, 120]},
                "formula": "(log1p(volume) - delay(log1p(volume), window)) / window",
            },
            "volume_slope": {
                "label": "量能斜率",
                "description": "对数成交量在滚动窗口内的线性趋势。",
                "params": {"window": [3, 120]},
                "formula": "slope(log1p(volume), window)",
            },
            "volume_acceleration": {
                "label": "量能加速度",
                "description": "短期量能斜率相对长期量能斜率是否增强。",
                "params": {"short_window": [3, 60], "long_window": [5, 252]},
                "formula": "slope(log1p(volume), short_window) - slope(log1p(volume), long_window)",
            },
            "volume_surprise": {
                "label": "异常量能",
                "description": "当前量能相对此前历史分布的异常程度。",
                "params": {"window": [5, 252]},
                "formula": "zscore(log1p(volume), delay_window=window)",
            },
            "return_slope": {
                "label": "收益趋势斜率",
                "description": "对数价格在滚动窗口内的线性趋势。",
                "params": {"window": [3, 252]},
                "formula": "slope(log(close), window)",
            },
            "momentum_acceleration": {
                "label": "动量加速度",
                "description": "短周期日均动量相对长周期日均动量是否增强。",
                "params": {"short_window": [2, 60], "long_window": [5, 252]},
                "formula": "log_return(short_window) / short_window - log_return(long_window) / long_window",
            },
            "trend_efficiency": {
                "label": "趋势效率",
                "description": "净价格位移占窗口内总路径长度的比例。",
                "params": {"window": [2, 252]},
                "formula": "log_return(window) / sum(abs(log_return(1)), window)",
            },
            "downside_volatility": {
                "label": "下行波动",
                "description": "只衡量负收益的波动，并以低下行风险为高分。",
                "params": {"window": [5, 252]},
                "formula": "-sqrt(mean(min(return(close, 1), 0)^2, window))",
            },
            "volume_volatility": {
                "label": "量能稳定性",
                "description": "衡量成交量变化的稳定程度，以低波动为高分。",
                "params": {"window": [5, 252]},
                "formula": "-std(change(log1p(volume), 1), window)",
            },
            "volume_persistence": {
                "label": "量能持续性",
                "description": "成交量变化是否具有连续延续特征。",
                "params": {"window": [5, 252]},
                "formula": "corr(change(log1p(volume), 1), delay(change(log1p(volume), 1), 1), window)",
            },
            "price_volume_correlation": {
                "label": "量价相关",
                "description": "价格收益与成交量变化在窗口内是否同向。",
                "params": {"window": [5, 252]},
                "formula": "corr(log_return(close, 1), change(log1p(volume), 1), window)",
            },
            "price_volume_divergence": {
                "label": "量价背离",
                "description": "价格与成交量标准化趋势之间的绝对偏离程度。",
                "params": {"window": [5, 252]},
                "formula": "abs(normalized_slope(log(close), window) - normalized_slope(log1p(volume), window))",
            },
            "dollar_volume_growth": {
                "label": "成交额增长",
                "description": "近期成交金额相对长期基线是否增长。",
                "params": {"short_window": [2, 60], "long_window": [5, 252]},
                "formula": "mean(close * volume, short_window) / mean(close * volume, long_window) - 1",
            },
            "amihud_illiquidity": {
                "label": "Amihud 流动性",
                "description": "单位成交金额引起的价格变化越低，流动性得分越高。",
                "params": {"window": [5, 252]},
                "formula": "-mean(abs(return(close, 1)) / (close * volume), window)",
            },
            "atr": {
                "label": "ATR 波动",
                "description": "用真实波动范围衡量历史波动，要求日线 high/low。",
                "params": {"window": [5, 252]},
                "formula": "-mean(true_range / close, window)",
            },
            "intraday_range": {
                "label": "日内振幅",
                "description": "用日线高低价振幅衡量日内噪声。",
                "params": {"window": [2, 252]},
                "formula": "-mean((high-low) / close, window)",
            },
            "upper_shadow": {
                "label": "上影线",
                "description": "衡量收盘前上方抛压的日线影线暴露。",
                "params": {"window": [2, 120]},
                "formula": "mean((high-max(open, close)) / max(high-low, eps), window)",
            },
            "lower_shadow": {
                "label": "下影线",
                "description": "衡量盘中下探后承接力度的日线影线暴露。",
                "params": {"window": [2, 120]},
                "formula": "mean((min(open, close)-low) / max(high-low, eps), window)",
            },
            "gap": {
                "label": "跳空",
                "description": "衡量开盘相对前收的平均跳空幅度。",
                "params": {"window": [2, 120]},
                "formula": "mean(open / delay(close, 1) - 1, window)",
            },
            "fundamental_metric": {
                "label": "点时基本面",
                "description": "使用冻结、按披露时点生效的基本面面板进行横截面排序。",
                "params": {"metric": list(_SUPPORTED_FUNDAMENTAL_METRICS)},
                "formula": "pit(metric)",
            },
        },
        "proposal_contract": {
            "required": ["id", "family"],
            "optional": ["source", "params", "direction", "hypothesis", "model", "run_id"],
            "allowed_sources": ["template", "llm", "manual"],
        },
        "default_template_count": len(default_factor_proposals()),
    }
    catalog["feasibility_contract"] = {
        "version": "factor_feasibility_v1",
        "statuses": ["computable", "degraded", "blocked"],
        "fields": ["open", "high", "low", "close", "volume", "turnover"],
        # Expose only fields that Factor Lab can currently evaluate.  The PIT
        # snapshot may retain additional normalized raw fields for future
        # adapters, but they must not appear as usable factor inputs yet.
        "fundamental_fields": sorted(_SUPPORTED_FUNDAMENTAL_METRICS),
        "family_requirements": {
            family: {
                "required_fields": list(spec["required_fields"]),
                "evaluation_fields": list(spec["evaluation_fields"]),
                "parameter_bounds": {
                    name: {"min": bounds[0], "max": bounds[1]}
                    for name, bounds in spec["parameter_bounds"].items()
                },
                "window_rule": spec["window_rule"],
            }
            for family, spec in _FAMILY_FEASIBILITY_SPECS.items()
        },
        "snapshot_fields": [
            "summary",
            "formula_status",
            "fields",
            "symbols",
            "calendar",
            "label_capacity",
            "families",
            "unsupported_research_requirements",
            "research_requirement_status",
            "allow_price_volume_proxy",
            "candidate_summary",
            "candidate_rows",
            "llm_generation_plan",
            "fundamental",
        ],
    }
    catalog["feasibility_contract"]["family_requirements"]["fundamental_metric"]["parameter_bounds"] = {
        "metric": {"allowed": list(_SUPPORTED_FUNDAMENTAL_METRICS)}
    }
    return catalog


def default_factor_proposals() -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    for window in (10, 20, 40, 60, 120):
        proposals.append(
            {
                "id": f"momentum_{window}",
                "family": "momentum",
                "source": "template",
                "params": {"window": window},
                "direction": 1,
                "hypothesis": "过去窗口的相对强势可能在下一调仓周期延续，涨幅越高的股票预期相对收益越高。",
            }
        )
    for window in (3, 5, 10, 20):
        proposals.append(
            {
                "id": f"reversal_{window}",
                "family": "reversal",
                "source": "template",
                "params": {"window": window},
                "direction": 1,
                "hypothesis": "短期价格压力可能部分反转，近期跌幅较大的股票预期出现相对修复。",
            }
        )
    for window in (10, 20, 60):
        proposals.append(
            {
                "id": f"low_volatility_{window}",
                "family": "volatility",
                "source": "template",
                "params": {"window": window},
                "direction": 1,
                "hypothesis": "较低的已实现波动率可能带来更稳健的风险调整后横截面收益。",
            }
        )
    for short_window, long_window in ((3, 20), (5, 20), (10, 60)):
        proposals.append(
            {
                "id": f"volume_ratio_{short_window}_{long_window}",
                "family": "volume_ratio",
                "source": "template",
                "params": {"short_window": short_window, "long_window": long_window},
                "direction": 1,
                "hypothesis": "近期成交量相对长期基线放大，可能代表参与度和需求得到确认。",
            }
        )
    for price_window, volume_window in ((20, 20), (60, 20), (120, 60)):
        proposals.append(
            {
                "id": f"price_volume_confirm_{price_window}_{volume_window}",
                "family": "price_volume_confirm",
                "source": "template",
                "params": {"price_window": price_window, "volume_window": volume_window},
                "direction": 1,
                "hypothesis": "价格强势同时得到成交量支持时，趋势延续的可信度可能更高。",
            }
        )
    single_window_templates: dict[str, tuple[tuple[int, ...], int, str]] = {
        "volume_growth": ((5, 20), 1, "对数成交量持续增长可能反映新增交易参与和关注度。"),
        "volume_slope": ((10, 20), 1, "平滑后的量能上升趋势可能比单日放量更具持续性。"),
        "volume_surprise": ((20, 60), 1, "相对此前分布的异常放量可能确认新的信息冲击。"),
        "return_slope": ((20, 60), 1, "稳定的对数价格斜率可能比端点涨幅更能代表趋势质量。"),
        "trend_efficiency": ((10, 20), 1, "以较少反复完成的上涨路径可能具有更高趋势延续质量。"),
        "downside_volatility": ((20, 60), 1, "下行波动较低的股票可能提供更稳健的风险调整后收益。"),
        "volume_volatility": ((20, 60), 1, "成交量变化更稳定可能降低偶发噪声放量造成的误判。"),
        "volume_persistence": ((20, 60), 1, "量能变化的正向持续性可能表示交易参与正在连续扩张。"),
        "price_volume_correlation": ((20, 60), 1, "价格收益与量能变化同向时，趋势可能获得更可信的确认。"),
        "price_volume_divergence": ((20, 60), -1, "量价标准化趋势偏离较小时，价格运动可能更容易获得量能确认。"),
        "amihud_illiquidity": ((20, 60), 1, "单位成交金额造成的价格冲击较低时，策略容量和可交易性可能更好。"),
    }
    for family, (windows, direction, hypothesis) in single_window_templates.items():
        for window in windows:
            proposals.append(
                {
                    "id": f"{family}_{window}",
                    "family": family,
                    "source": "template",
                    "params": {"window": window},
                    "direction": direction,
                    "hypothesis": hypothesis,
                }
            )
    pair_window_templates: dict[str, tuple[tuple[tuple[int, int], ...], int, str]] = {
        "volume_acceleration": (
            ((5, 20), (10, 60)),
            1,
            "短期量能趋势超过长期趋势时，交易参与度可能正在加速。",
        ),
        "momentum_acceleration": (
            ((5, 20), (10, 60)),
            1,
            "短期日均动量超过长期日均动量时，价格趋势可能正在增强。",
        ),
        "dollar_volume_growth": (
            ((5, 20), (10, 60)),
            1,
            "近期成交金额相对长期基线增长，可能代表可交易资金参与度提高。",
        ),
    }
    for family, (window_pairs, direction, hypothesis) in pair_window_templates.items():
        for short_window, long_window in window_pairs:
            proposals.append(
                {
                    "id": f"{family}_{short_window}_{long_window}",
                    "family": family,
                    "source": "template",
                    "params": {"short_window": short_window, "long_window": long_window},
                    "direction": direction,
                    "hypothesis": hypothesis,
                }
            )
    return proposals


def _proposal_formula(family: str, params: dict[str, Any]) -> str:
    if family == "momentum":
        return f"close / delay(close, {params['window']}) - 1"
    if family == "reversal":
        return f"-(close / delay(close, {params['window']}) - 1)"
    if family == "volatility":
        return f"-std(return(close, 1), {params['window']})"
    if family == "volume_ratio":
        return f"mean(volume, {params['short_window']}) / mean(volume, {params['long_window']}) - 1"
    if family == "volume_growth":
        return f"(log1p(volume) - delay(log1p(volume), {params['window']})) / {params['window']}"
    if family == "volume_slope":
        return f"slope(log1p(volume), {params['window']})"
    if family == "volume_acceleration":
        return (
            f"slope(log1p(volume), {params['short_window']}) - "
            f"slope(log1p(volume), {params['long_window']})"
        )
    if family == "volume_surprise":
        return f"zscore(log1p(volume), prior_window={params['window']})"
    if family == "return_slope":
        return f"slope(log(close), {params['window']})"
    if family == "momentum_acceleration":
        return (
            f"log_return(close, {params['short_window']}) / {params['short_window']} - "
            f"log_return(close, {params['long_window']}) / {params['long_window']}"
        )
    if family == "trend_efficiency":
        return f"log_return(close, {params['window']}) / sum(abs(log_return(close, 1)), {params['window']})"
    if family == "downside_volatility":
        return f"-sqrt(mean(min(return(close, 1), 0)^2, {params['window']}))"
    if family == "volume_volatility":
        return f"-std(change(log1p(volume), 1), {params['window']})"
    if family == "volume_persistence":
        return f"corr(change(log1p(volume), 1), delay(change(log1p(volume), 1), 1), {params['window']})"
    if family == "price_volume_correlation":
        return f"corr(log_return(close, 1), change(log1p(volume), 1), {params['window']})"
    if family == "price_volume_divergence":
        return (
            f"abs(normalized_slope(log(close), {params['window']}) - "
            f"normalized_slope(log1p(volume), {params['window']}))"
        )
    if family == "dollar_volume_growth":
        return (
            f"mean(close * volume, {params['short_window']}) / "
            f"mean(close * volume, {params['long_window']}) - 1"
        )
    if family == "amihud_illiquidity":
        return f"-mean(abs(return(close, 1)) / (close * volume), {params['window']})"
    if family == "atr":
        return f"-mean(max(high-low, abs(high-delay(close, 1)), abs(low-delay(close, 1))) / close, {params['window']})"
    if family == "intraday_range":
        return f"-mean((high-low) / close, {params['window']})"
    if family == "upper_shadow":
        return f"mean((high-max(open, close)) / max(high-low, eps), {params['window']})"
    if family == "lower_shadow":
        return f"mean((min(open, close)-low) / max(high-low, eps), {params['window']})"
    if family == "gap":
        return f"mean(open / delay(close, 1) - 1, {params['window']})"
    if family == "fundamental_metric":
        return f"pit({params['metric']})"
    if family == "price_volume_confirm":
        return (
            f"momentum(close, {params['price_window']}) * "
            f"clip(volume / mean(volume, {params['volume_window']}), 0, 3)"
        )
    raise FactorLabError(f"unsupported_factor_family:{family}")


def _proposal_description(family: str, params: dict[str, Any]) -> str:
    if family == "momentum":
        return f"过去 {params['window']} 个交易日涨幅越高，预期下一持有期相对收益越高（趋势延续）。"
    if family == "reversal":
        return f"过去 {params['window']} 个交易日跌幅越大，预期下一持有期反弹越强（短期反转）。"
    if family == "volatility":
        return f"过去 {params['window']} 个交易日波动越低，作为防御性暴露可能更稳健。"
    if family == "volume_ratio":
        return f"近 {params['short_window']} 日成交量相对 {params['long_window']} 日基线越高，代表参与度可能增加。"
    if family == "volume_growth":
        return f"过去 {params['window']} 日对数成交量的日均增长越高，代表量能扩张速度可能越快。"
    if family == "volume_slope":
        return f"过去 {params['window']} 日对数成交量的回归斜率越高，代表量能上升趋势越明确。"
    if family == "volume_acceleration":
        return f"{params['short_window']} 日量能斜率超过 {params['long_window']} 日斜率越多，代表量能加速越明显。"
    if family == "volume_surprise":
        return f"当前成交量相对此前 {params['window']} 日分布的标准分越高，异常放量越明显。"
    if family == "return_slope":
        return f"过去 {params['window']} 日对数价格的回归斜率越高，代表价格趋势越强。"
    if family == "momentum_acceleration":
        return f"{params['short_window']} 日均动量相对 {params['long_window']} 日均动量越高，代表趋势正在加速。"
    if family == "trend_efficiency":
        return f"过去 {params['window']} 日净价格位移占总波动路径的比例越高，趋势越直接。"
    if family == "downside_volatility":
        return f"过去 {params['window']} 日负收益波动越低，因子得分越高。"
    if family == "volume_volatility":
        return f"过去 {params['window']} 日成交量变化越稳定，因子得分越高。"
    if family == "volume_persistence":
        return f"过去 {params['window']} 日成交量变化的一阶自相关越高，量能延续性越强。"
    if family == "price_volume_correlation":
        return f"过去 {params['window']} 日价格收益与量能变化的相关性越高，量价同步性越强。"
    if family == "price_volume_divergence":
        return f"过去 {params['window']} 日价格与量能的标准化趋势偏离越大，量价背离越明显。"
    if family == "dollar_volume_growth":
        return f"近 {params['short_window']} 日成交金额相对 {params['long_window']} 日基线越高，资金参与度可能增加。"
    if family == "amihud_illiquidity":
        return f"过去 {params['window']} 日单位成交金额造成的价格冲击越低，流动性得分越高。"
    if family == "atr":
        return f"过去 {params['window']} 日 ATR 相对收盘价越低，历史真实波动越低。"
    if family == "intraday_range":
        return f"过去 {params['window']} 日高低价振幅越低，日内波动越小。"
    if family == "upper_shadow":
        return f"过去 {params['window']} 日上影线占比越高，上方抛压越明显。"
    if family == "lower_shadow":
        return f"过去 {params['window']} 日下影线占比越高，下方承接越明显。"
    if family == "gap":
        return f"过去 {params['window']} 日开盘相对前收的平均跳空幅度越高，信息冲击越强。"
    if family == "fundamental_metric":
        return f"按披露时点可得的 {params['metric']} 进行横截面排序，不使用未来财报数据。"
    if family == "price_volume_confirm":
        return f"过去 {params['price_window']} 日价格动量同时获得 {params['volume_window']} 日成交量支持，趋势可信度可能更高。"
    raise FactorLabError(f"unsupported_factor_family:{family}")


def _bounded_int(value: Any, *, name: str, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except Exception as exc:
        raise FactorLabError(f"invalid_{name}") from exc
    if parsed < low or parsed > high:
        raise FactorLabError(f"{name}_out_of_range")
    return parsed


def normalize_factor_proposal(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise FactorLabError("factor_proposal_must_be_object")
    factor_id = str(raw.get("id") or "").strip()
    if not _FACTOR_ID_RE.fullmatch(factor_id):
        raise FactorLabError("invalid_factor_id")
    family = str(raw.get("family") or "").strip().lower()
    if family not in _SUPPORTED_FAMILIES:
        raise FactorLabError(f"unsupported_factor_family:{family}")
    source = str(raw.get("source") or "manual").strip().lower()
    if source not in {"template", "llm", "manual"}:
        raise FactorLabError("invalid_factor_source")
    try:
        direction = int(raw["direction"] if "direction" in raw else 1)
    except Exception as exc:
        raise FactorLabError("invalid_factor_direction") from exc
    if direction not in {-1, 1}:
        raise FactorLabError("invalid_factor_direction")
    params = dict(raw.get("params") or {})
    if family == "fundamental_metric":
        metric = str(params.get("metric") or "").strip().lower()
        if metric not in _SUPPORTED_FUNDAMENTAL_METRICS:
            raise FactorLabError("unsupported_fundamental_metric")
        params = {"metric": metric}
    elif family in _WINDOW_FAMILY_DEFAULTS:
        minimum, maximum = _FAMILY_FEASIBILITY_SPECS[family]["parameter_bounds"]["window"]
        params = {
            "window": _bounded_int(
                params.get("window", _WINDOW_FAMILY_DEFAULTS[family]),
                name="window",
                low=int(minimum),
                high=int(maximum),
            )
        }
    elif family in _SHORT_LONG_FAMILY_DEFAULTS:
        short_bounds = _FAMILY_FEASIBILITY_SPECS[family]["parameter_bounds"]["short_window"]
        long_bounds = _FAMILY_FEASIBILITY_SPECS[family]["parameter_bounds"]["long_window"]
        default_short, default_long = _SHORT_LONG_FAMILY_DEFAULTS[family]
        short = _bounded_int(
            params.get("short_window", default_short),
            name="short_window",
            low=int(short_bounds[0]),
            high=int(short_bounds[1]),
        )
        long = _bounded_int(
            params.get("long_window", default_long),
            name="long_window",
            low=int(long_bounds[0]),
            high=int(long_bounds[1]),
        )
        if short >= long:
            raise FactorLabError("short_window_must_be_less_than_long_window")
        params = {"short_window": short, "long_window": long}
    elif family == "price_volume_confirm":
        price = _bounded_int(params.get("price_window", 20), name="price_window", low=2, high=252)
        volume = _bounded_int(params.get("volume_window", 20), name="volume_window", low=5, high=252)
        params = {"price_window": price, "volume_window": volume}
    else:
        raise FactorLabError(f"unsupported_factor_family:{family}")
    formula = _proposal_formula(family, params)
    if direction < 0:
        formula = f"-({formula})"
    return {
        "id": factor_id,
        "family": family,
        "display_name": f"{_FAMILY_LABELS[family]} · {factor_id}",
        "description": _proposal_description(family, params),
        "source": source,
        "params": params,
        "formula": formula,
        "direction": direction,
        "hypothesis": str(raw.get("hypothesis") or "").strip()[:1000],
        "model": str(raw.get("model") or "").strip()[:120],
        "run_id": str(raw.get("run_id") or "").strip()[:120],
    }


def _bar_value(bar: Any, name: str, default: float = 0.0) -> float:
    value = bar.get(name, default) if isinstance(bar, dict) else getattr(bar, name, default)
    try:
        return float(value)
    except Exception:
        return float(default)


def _bar_date(bar: Any) -> datetime:
    value = bar.get("date") if isinstance(bar, dict) else getattr(bar, "date", None)
    return coerce_bar_datetime(value)


def _bars_to_frame(bars: list[Any]) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for bar in list(bars or []):
        try:
            dt = pd.Timestamp(_bar_date(bar)).normalize()
            row = {
                "date": dt,
                "open": _bar_value(bar, "open"),
                "high": _bar_value(bar, "high"),
                "low": _bar_value(bar, "low"),
                "close": _bar_value(bar, "close"),
                "volume": max(0.0, _bar_value(bar, "volume")),
            }
            if row["high"] <= 0:
                row["high"] = max(row["open"], row["close"])
            if row["low"] <= 0:
                row["low"] = min(row["open"], row["close"])
            turnover = _bar_value(bar, "turnover")
            if turnover <= 0:
                turnover = _bar_value(bar, "amount")
            row["turnover"] = max(0.0, turnover if turnover > 0 else row["close"] * row["volume"])
            if row["open"] > 0 and row["close"] > 0 and row["high"] > 0 and row["low"] > 0:
                rows.append(row)
        except Exception:
            continue
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume", "turnover"])
    frame = pd.DataFrame(rows).drop_duplicates(subset=["date"], keep="last").set_index("date").sort_index()
    return frame.astype(float)


@dataclass
class FactorLabFetchedBars:
    """One immutable-in-practice daily-bar fetch shared by preflight and evaluation."""

    bars_by_symbol: dict[str, list[Any]]
    fetch_errors: dict[str, str]
    symbols: list[str]
    lookback_days: int


@dataclass
class _PreparedFactorLabData:
    market: str
    closed_date: pd.Timestamp
    expected_symbols: list[str]
    raw_frames: dict[str, pd.DataFrame]
    frames: dict[str, pd.DataFrame]
    excluded_rows: dict[str, int]
    sessions: pd.DatetimeIndex
    calendar: list[pd.Timestamp]
    close_prices: pd.DataFrame
    open_prices: pd.DataFrame
    high_prices: pd.DataFrame
    low_prices: pd.DataFrame
    volume_prices: pd.DataFrame
    turnover_prices: pd.DataFrame


def _canonical_factor_lab_symbols(request: dict[str, Any]) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()
    for raw in list(request.get("symbols") or []):
        symbol = str(raw or "").strip().upper()
        if symbol and symbol not in seen:
            symbols.append(symbol)
            seen.add(symbol)
    return symbols


def fetch_factor_lab_bars(
    *, fetch_bars: Callable[[str, int, str], list[Any]], request: dict[str, Any]
) -> FactorLabFetchedBars:
    """Fetch the full scan universe once before applying the candidate cap."""

    scan_limit = _bounded_int(request.get("scan_symbols", 100), name="scan_symbols", low=3, high=200)
    symbols = _canonical_factor_lab_symbols(request)[:scan_limit]
    if len(symbols) < 3:
        raise FactorLabError("at_least_three_symbols_required")
    lookback_days = _bounded_int(
        request.get("lookback_days", 730), name="lookback_days", low=120, high=3650
    )
    bars_by_symbol: dict[str, list[Any]] = {}
    fetch_errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(symbols))) as executor:
        futures = {executor.submit(fetch_bars, symbol, lookback_days, "1d"): symbol for symbol in symbols}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                bars = list(future.result() or [])
                if bars:
                    bars_by_symbol[symbol] = bars
                else:
                    fetch_errors[symbol] = "bars_empty"
            except Exception as exc:
                fetch_errors[symbol] = str(exc)[:300]
    return FactorLabFetchedBars(
        bars_by_symbol=bars_by_symbol,
        fetch_errors=fetch_errors,
        symbols=symbols,
        lookback_days=lookback_days,
    )


def _select_liquidity_candidates(
    *,
    close_prices: pd.DataFrame,
    volume_prices: pd.DataFrame,
    as_of: pd.Timestamp,
    universe: list[str],
    limit: int,
    window: int = 20,
) -> tuple[list[str], dict[str, Any]]:
    """Select liquid candidates using only data available on ``as_of``.

    The selector is shared by historical rebalances and the current shadow
    plan.  A symbol without a current close/volume or a sufficiently complete
    trailing dollar-volume window is excluded before factor ranking.
    """

    ranked: list[tuple[str, float]] = []
    unavailable: dict[str, str] = {}
    for symbol in universe:
        if symbol not in close_prices.columns or symbol not in volume_prices.columns:
            unavailable[symbol] = "price_or_volume_missing"
            continue
        close = pd.to_numeric(close_prices[symbol].loc[:as_of], errors="coerce")
        volume = pd.to_numeric(volume_prices[symbol].loc[:as_of], errors="coerce")
        if close.empty or volume.empty or as_of not in close.index:
            unavailable[symbol] = "signal_date_missing"
            continue
        if not np.isfinite(float(close.loc[as_of])) or float(close.loc[as_of]) <= 0:
            unavailable[symbol] = "signal_price_missing"
            continue
        dollar_volume = (close * volume).replace([np.inf, -np.inf], np.nan)
        trailing = dollar_volume.tail(window)
        valid = trailing[np.isfinite(trailing) & (trailing > 0)]
        if len(valid) < max(5, min(window, 10)):
            unavailable[symbol] = "liquidity_window_incomplete"
            continue
        average = float(valid.mean())
        if not np.isfinite(average) or average <= 0:
            unavailable[symbol] = "liquidity_unavailable"
            continue
        ranked.append((symbol, average))
    ranked.sort(key=lambda row: (-row[1], row[0]))
    selected = [symbol for symbol, _ in ranked[: max(1, int(limit))]]
    return selected, {
        "window": int(window),
        "ranked": [{"symbol": symbol, "average_dollar_volume": round(value, 4)} for symbol, value in ranked],
        "selected_symbols": selected,
        "unavailable_symbols": sorted(unavailable),
        "unavailable_reasons": unavailable,
    }


def _prepare_factor_lab_data(
    *,
    bars_by_symbol: dict[str, list[Any]],
    request: dict[str, Any],
    fetch_errors: dict[str, str] | None = None,
    now: datetime | None = None,
) -> _PreparedFactorLabData:
    market = str(request.get("market") or "us").strip().lower()
    if market not in {"us", "hk", "cn"}:
        raise FactorLabError("invalid_market")
    current = now or datetime.now(timezone.utc)
    try:
        closed_date = pd.Timestamp(completed_session(market, current)).normalize()
        exchange = calendar_for(market)
    except (ValueError, KeyError) as exc:
        raise FactorLabError(str(exc)) from exc

    requested = _canonical_factor_lab_symbols(request)
    expected_symbols = sorted(set(requested or bars_by_symbol) | set(fetch_errors or {}))
    raw_frames = {symbol: _bars_to_frame(bars) for symbol, bars in bars_by_symbol.items()}
    excluded_rows: dict[str, int] = {}
    session_frames: dict[str, pd.DataFrame] = {}
    allowed_sessions = exchange.sessions[exchange.sessions <= closed_date]
    for symbol, frame in raw_frames.items():
        keep = frame.index.isin(allowed_sessions)
        excluded_rows[symbol] = int((~keep).sum())
        session_frames[symbol] = frame.loc[keep].replace([np.inf, -np.inf], np.nan)
    raw_frames = session_frames
    base_frames = {symbol: frame for symbol, frame in raw_frames.items() if len(frame) >= 40}
    if base_frames:
        first_date = min(frame.index[0] for frame in base_frames.values())
        sessions = pd.DatetimeIndex(exchange.sessions_in_range(first_date, closed_date))
        frames = {symbol: frame.reindex(sessions) for symbol, frame in base_frames.items()}
    else:
        sessions = pd.DatetimeIndex([])
        frames = {}
    close_prices = pd.DataFrame({symbol: frame["close"] for symbol, frame in frames.items()}).sort_index()
    open_prices = pd.DataFrame({symbol: frame["open"] for symbol, frame in frames.items()}).sort_index()
    high_prices = pd.DataFrame({symbol: frame["high"] for symbol, frame in frames.items()}).sort_index()
    low_prices = pd.DataFrame({symbol: frame["low"] for symbol, frame in frames.items()}).sort_index()
    volume_prices = pd.DataFrame({symbol: frame["volume"] for symbol, frame in frames.items()}).sort_index()
    turnover_prices = pd.DataFrame({symbol: frame["turnover"] for symbol, frame in frames.items()}).sort_index()
    calendar = [
        dt for dt in close_prices.index
        if int(close_prices.loc[dt].notna().sum()) >= 3
    ]
    return _PreparedFactorLabData(
        market=market,
        closed_date=closed_date,
        expected_symbols=expected_symbols,
        raw_frames=raw_frames,
        frames=frames,
        excluded_rows=excluded_rows,
        sessions=sessions,
        calendar=calendar,
        close_prices=close_prices,
        open_prices=open_prices,
        high_prices=high_prices,
        low_prices=low_prices,
        volume_prices=volume_prices,
        turnover_prices=turnover_prices,
    )


def _valid_field_mask(frame: pd.DataFrame, field: str) -> pd.Series:
    if field not in frame:
        return pd.Series(False, index=frame.index, dtype=bool)
    values = pd.to_numeric(frame[field], errors="coerce")
    return values.notna() & (values > 0.0)


def _longest_true_run(mask: pd.Series) -> int:
    longest = 0
    current = 0
    for value in mask.fillna(False).astype(bool).to_numpy():
        if value:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return int(longest)


def _field_capability(frames: dict[str, pd.DataFrame], fields: tuple[str, ...]) -> dict[str, Any]:
    masks: dict[str, pd.Series] = {}
    for symbol, frame in frames.items():
        mask = pd.Series(True, index=frame.index, dtype=bool)
        for field in fields:
            mask &= _valid_field_mask(frame, field)
        masks[symbol] = mask
    if not masks:
        return {
            "usable_symbols": [],
            "usable_symbol_count": 0,
            "common_calendar_rows": 0,
            "longest_common_history": 0,
            "third_symbol_history": 0,
            "coverage": 0.0,
        }
    panel = pd.DataFrame(masks).fillna(False).astype(bool)
    common = panel.sum(axis=1) >= 3
    runs = sorted((_longest_true_run(mask) for mask in masks.values()), reverse=True)
    usable = [symbol for symbol, mask in masks.items() if bool(mask.any())]
    cells = int(panel.size)
    return {
        "usable_symbols": sorted(usable),
        "usable_symbol_count": len(usable),
        "common_calendar_rows": int(common.sum()),
        "longest_common_history": _longest_true_run(common),
        "third_symbol_history": int(runs[2]) if len(runs) >= 3 else 0,
        "coverage": round(float(panel.to_numpy(dtype=float).sum()) / cells, 8) if cells else 0.0,
    }


def _iso_date(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    return pd.Timestamp(value).date().isoformat()


def _unsupported_llm_requirements(context: Any) -> list[dict[str, Any]]:
    text = str(context or "").casefold()
    if not text:
        return []
    unsupported: list[dict[str, Any]] = []
    for category, terms, reason in _UNSUPPORTED_RESEARCH_REQUIREMENTS:
        matched: list[str] = []
        for term in terms:
            normalized = term.casefold()
            if normalized.isascii() and normalized.replace("/", "").isalnum():
                if re.search(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])", text):
                    matched.append(term)
            elif normalized in text:
                matched.append(term)
        if matched:
            unsupported.append({"category": category, "matched_terms": matched, "reason": reason})
    return unsupported


_PIT_TERM_METRICS: dict[str, str] = {
    "净利润率": "net_margin_ttm",
    "净利率": "net_margin_ttm",
    "net margin": "net_margin_ttm",
    "profit margin": "net_margin_ttm",
    "毛利率": "gross_margin_ttm",
    "gross margin": "gross_margin_ttm",
    "市值": "market_cap",
    "总市值": "market_cap",
    "market cap": "market_cap",
    "market capitalization": "market_cap",
    "market capitalisation": "market_cap",
    "market value": "market_cap",
    "流通市值": "float_market_cap",
    "float market cap": "float_market_cap",
    "free float market cap": "float_market_cap",
}


def _filter_pit_supported_requirements(
    requirements: list[dict[str, Any]],
    *,
    context: Any,
    fundamental_family: dict[str, Any],
) -> list[dict[str, Any]]:
    """Remove only exact TTM/PIT terms backed by available metric panels.

    Broad requests such as ``fundamental`` or ``quarterly earnings`` remain
    blocked.  This deliberately conservative filter merely lets a request for
    an explicitly supported metric proceed when its field is actually usable.
    """

    text = str(context or "").casefold()
    if not text:
        return requirements
    if any(token in text for token in ("季度", "季报", "quarter", "quarterly")):
        return requirements
    capabilities = fundamental_family.get("metric_capabilities") if isinstance(fundamental_family, dict) else {}
    output: list[dict[str, Any]] = []
    for row in requirements:
        if str(row.get("category") or "") != "fundamental_financial_data":
            output.append(row)
            continue
        matched_terms = [str(term) for term in list(row.get("matched_terms") or [])]
        supported_terms = {
            term
            for term in matched_terms
            for metric in [_PIT_TERM_METRICS.get(term.casefold())]
            if metric
            and isinstance(capabilities, dict)
            and isinstance(capabilities.get(metric), dict)
            and bool(capabilities[metric].get("available"))
        }
        remaining: list[str] = []
        for term in matched_terms:
            metric = _PIT_TERM_METRICS.get(str(term).casefold())
            metric_row = capabilities.get(metric) if metric and isinstance(capabilities, dict) else None
            if metric is None or not isinstance(metric_row, dict) or not bool(metric_row.get("available")):
                # The deterministic requirement scanner may report the
                # components (``利润``/``利润率``/``净利润``) rather than the
                # combined phrase ``净利润率``.  Treat that exact phrase as a
                # supported alias, while keeping broad profit requests blocked.
                if "净利润率" in text and term in {"利润", "利润率", "净利润"}:
                    net_row = capabilities.get("net_margin_ttm") if isinstance(capabilities, dict) else None
                    if isinstance(net_row, dict) and bool(net_row.get("available")):
                        continue
                if any(term.casefold() in supported.casefold() for supported in supported_terms):
                    continue
                remaining.append(str(term))
        if remaining:
            output.append({**row, "matched_terms": remaining})
    return output


def _family_parameter_bounds(
    family: str,
    *,
    capability: dict[str, Any],
    label_samples: dict[str, int],
    min_ic_periods: int,
) -> dict[str, dict[str, int]]:
    spec = _FAMILY_FEASIBILITY_SPECS[family]
    # A factor with a W-day warm-up only has labels from its first usable date
    # onward.  Count *labelled* train dates rather than all calendar rows, so a
    # long holding horizon cannot make a parameter look available by accident.
    train_window_cap = max(0, int(label_samples.get("train", 0)) - int(min_ic_periods))
    history_cap = min(
        int(capability["longest_common_history"]),
        int(capability["third_symbol_history"]),
        train_window_cap,
    )
    bounds: dict[str, dict[str, int]] = {}
    for name, (minimum, maximum) in spec["parameter_bounds"].items():
        offset = int(spec["history_offsets"].get(name, 0))
        bounds[name] = {"min": int(minimum), "max": max(0, min(int(maximum), history_cap - offset))}
    if family in _SHORT_LONG_FAMILY_DEFAULTS:
        bounds["short_window"]["max"] = min(
            bounds["short_window"]["max"], bounds["long_window"]["max"] - 1
        )
    return bounds


def _family_parameter_combination_count(
    family: str,
    bounds: dict[str, dict[str, Any]],
) -> int:
    """Count allowed parameter grids, not statistically validated factors."""

    if family == "fundamental_metric":
        metric = bounds.get("metric") if isinstance(bounds, dict) else None
        return len(list(metric.get("allowed") or [])) if isinstance(metric, dict) else 0

    if any(int(row.get("max", -1)) < int(row.get("min", 0)) for row in bounds.values()):
        return 0
    if set(bounds) == {"window"}:
        window = bounds.get("window") or {}
        return max(0, int(window.get("max", -1)) - int(window.get("min", 0)) + 1)
    if set(bounds) == {"short_window", "long_window"}:
        short = bounds.get("short_window") or {}
        long = bounds.get("long_window") or {}
        return sum(
            max(0, int(long.get("max", -1)) - max(int(long.get("min", 0)), value + 1) + 1)
            for value in range(int(short.get("min", 0)), int(short.get("max", -1)) + 1)
        )
    combinations = 1
    for row in bounds.values():
        combinations *= max(0, int(row.get("max", -1)) - int(row.get("min", 0)) + 1)
    return combinations


def _label_sample_capacity(
    calendar: list[pd.Timestamp],
    *,
    horizon_days: int,
    train_ratio: float,
    validation_ratio: float,
) -> dict[str, Any]:
    """Return split-level dates that have a realized forward-return label.

    The evaluator labels date *t* with the open-to-open return ending
    ``horizon_days + 1`` sessions later.  The final such dates are therefore
    deliberately unavailable and must not be counted as IC samples in a
    preflight report.
    """

    segments = _segment_dates(calendar, train_ratio, validation_ratio)
    label_cutoff = max(0, len(calendar) - int(horizon_days) - 1)
    labelled_dates = set(calendar[:label_cutoff])
    samples = {
        name: sum(1 for dt in dates if dt in labelled_dates)
        for name, dates in segments.items()
    }
    return {
        "horizon_days": int(horizon_days),
        "forward_label_offset_sessions": int(horizon_days) + 1,
        "total_labelled_dates": len(labelled_dates),
        "segments": samples,
    }


def _family_status_and_reason(
    *,
    family: str,
    bounds: dict[str, dict[str, int]],
    capability: dict[str, Any],
    frame_count: int,
    calendar_rows: int,
    label_samples: dict[str, int],
    min_ic_periods: int,
) -> tuple[str, str]:
    spec = _FAMILY_FEASIBILITY_SPECS[family]
    if frame_count < 3:
        return "blocked", "at_least_three_symbols_with_sufficient_bars_required"
    if calendar_rows < 60:
        return "blocked", "insufficient_common_history"
    if capability["usable_symbol_count"] < 3 or capability["common_calendar_rows"] == 0:
        return "blocked", f"required_fields_unavailable:{','.join(spec['required_fields'])}"
    if int(label_samples.get("train", 0)) < int(min_ic_periods):
        return "blocked", "insufficient_train_label_samples_for_minimum_ic_periods"
    if int(label_samples.get("validation", 0)) < int(min_ic_periods):
        return "blocked", "insufficient_validation_label_samples_for_minimum_ic_periods"
    if any(bounds[name]["max"] < bounds[name]["min"] for name in bounds):
        return "blocked", "insufficient_history_for_minimum_parameter_window"
    static_maxima = spec["parameter_bounds"]
    if any(bounds[name]["max"] < static_maxima[name][1] for name in bounds):
        return "degraded", "parameter_upper_bounds_reduced_by_available_history_or_calendar"
    return "computable", "all_supported_parameter_bounds_available"


def prepare_factor_lab_fundamental_context(
    *,
    bars_by_symbol: dict[str, list[Any]],
    request: dict[str, Any],
    snapshot: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a reusable PIT panel context for one fetched OHLCV batch.

    The returned ``panels`` contain DataFrames for in-process evaluation and
    must not be persisted directly.  ``diagnostics``/``fields`` are JSON-safe
    and are the only portions copied into the feasibility report and result.
    """

    mode = str(request.get("fundamental_data_mode") or "off").strip().lower()
    market = str(request.get("market") or "us").strip().lower()
    if mode != "pit_us_v1":
        return {
            "mode": "off",
            "snapshot": {},
            "panels": {},
            "fields": {},
            "diagnostics": {
                "status": "blocked",
                "reason": "fundamental_data_mode_off",
                "mode": "off",
                "market": market,
            },
        }
    if market != "us":
        return {
            "mode": mode,
            "snapshot": {},
            "panels": {},
            "fields": {},
            "diagnostics": {
                "status": "blocked",
                "reason": "pit_us_v1_market_unsupported",
                "mode": mode,
                "market": market,
            },
        }
    if not isinstance(snapshot, dict) or not snapshot:
        return {
            "mode": mode,
            "snapshot": {},
            "panels": {},
            "fields": {},
            "diagnostics": {
                "status": "blocked",
                "reason": "pit_snapshot_not_selected",
                "mode": mode,
                "market": market,
            },
        }
    prepared = _prepare_factor_lab_data(
        bars_by_symbol=bars_by_symbol,
        request=request,
        fetch_errors=None,
        now=now,
    )
    # Use the canonical symbols present in the fetched frames.  This keeps a
    # request such as ``AAPL`` aligned with bars keyed as ``AAPL.US``.
    symbols = sorted(prepared.frames) or sorted(prepared.expected_symbols)
    canonical_symbols = [
        symbol if "." in str(symbol) else f"{symbol}.{market.upper()}"
        for symbol in symbols
    ]
    close_prices = pd.DataFrame(
        {symbol: frame["close"] for symbol, frame in prepared.frames.items()}
    ).reindex(index=prepared.sessions, columns=symbols)
    close_prices.columns = canonical_symbols
    result = build_pit_fundamental_panels(
        snapshot=snapshot,
        market=market,
        symbols=symbols,
        sessions=prepared.sessions,
        close_prices=close_prices,
    )
    return {
        "mode": mode,
        "snapshot": result.get("snapshot") or snapshot,
        "panels": result.get("panels") or {},
        "fields": result.get("fields") or {},
        "diagnostics": {
            **(result.get("diagnostics") or {}),
            "mode": mode,
            "market": market,
        },
    }


def _fundamental_family_report(
    *,
    request: dict[str, Any],
    context: dict[str, Any] | None,
    prepared: _PreparedFactorLabData,
    label_samples: dict[str, int],
    min_ic_periods: int,
) -> dict[str, Any]:
    """Summarize the four explicitly supported PIT metrics."""

    mode = str(request.get("fundamental_data_mode") or "off").strip().lower()
    context = context if isinstance(context, dict) else {}
    diagnostics = context.get("diagnostics") if isinstance(context.get("diagnostics"), dict) else {}
    raw_fields = context.get("fields") if isinstance(context.get("fields"), dict) else {}
    metric_capabilities: dict[str, dict[str, Any]] = {}
    allowed: list[str] = []
    for metric in _SUPPORTED_FUNDAMENTAL_METRICS:
        row = raw_fields.get(metric) if isinstance(raw_fields.get(metric), dict) else {}
        # A panel must exist as well as having a positive cross-sectional
        # capability row; this prevents a stale diagnostics-only snapshot from
        # being treated as evaluable.
        panel = (context.get("panels") or {}).get(metric) if isinstance(context.get("panels"), dict) else None
        available = bool(row.get("available")) and isinstance(panel, pd.DataFrame) and not panel.empty
        unavailable_reason = (
            "fundamental_data_mode_off"
            if mode != "pit_us_v1"
            else str(row.get("reason") or "pit_field_not_present_in_frozen_snapshot")
        )
        normalized = {
            **row,
            "available": available,
            "status": "computable" if available else "blocked",
            "reason": None if available else unavailable_reason,
            "coverage": float(row.get("coverage") or 0.0),
            "usable_symbol_count": int(row.get("usable_symbol_count") or 0),
            "requested_symbol_count": int(row.get("requested_symbol_count") or len(prepared.expected_symbols)),
            "common_calendar_rows": int(row.get("common_calendar_rows") or 0),
        }
        metric_capabilities[metric] = normalized
        if available:
            allowed.append(metric)

    status = "computable"
    reason: str | None = None
    if mode != "pit_us_v1":
        status, reason = "blocked", "fundamental_data_mode_off"
    elif not context:
        status, reason = "blocked", "pit_snapshot_not_selected"
    elif str(diagnostics.get("status") or "") == "blocked":
        status, reason = "blocked", str(diagnostics.get("reason") or "pit_snapshot_unavailable")
    elif len(prepared.frames) < 3:
        status, reason = "blocked", "at_least_three_symbols_with_sufficient_bars_required"
    elif len(prepared.calendar) < 60:
        status, reason = "blocked", "insufficient_common_history"
    elif int(label_samples.get("train", 0)) < int(min_ic_periods):
        status, reason = "blocked", "insufficient_train_label_samples_for_minimum_ic_periods"
    elif int(label_samples.get("validation", 0)) < int(min_ic_periods):
        status, reason = "blocked", "insufficient_validation_label_samples_for_minimum_ic_periods"
    elif not allowed:
        status, reason = "blocked", "no_supported_pit_metric_with_cross_sectional_coverage"
    elif len(allowed) < len(_SUPPORTED_FUNDAMENTAL_METRICS):
        status, reason = "degraded", "some_pit_metrics_unavailable_in_frozen_snapshot"

    usable_counts = [int(metric_capabilities[name].get("usable_symbol_count") or 0) for name in allowed]
    common_rows = [int(metric_capabilities[name].get("common_calendar_rows") or 0) for name in allowed]
    coverages = [float(metric_capabilities[name].get("coverage") or 0.0) for name in allowed]
    return {
        "status": status,
        "reason": reason,
        "required_fields": list(_SUPPORTED_FUNDAMENTAL_METRICS),
        "evaluation_fields": ["open", "close"],
        "required_window": _FAMILY_FEASIBILITY_SPECS["fundamental_metric"]["window_rule"],
        "parameter_bounds": {"metric": {"allowed": allowed}},
        "metric_capabilities": metric_capabilities,
        "usable_metrics": allowed,
        "usable_symbol_count": min(usable_counts) if usable_counts else 0,
        "common_calendar_rows": min(common_rows) if common_rows else 0,
        "longest_common_history": max(common_rows, default=0),
        "coverage": min(coverages) if coverages else 0.0,
        "minimum_evaluation_samples": int(min_ic_periods),
        "label_samples": dict(label_samples),
        "theoretical_parameter_combinations": len(_SUPPORTED_FUNDAMENTAL_METRICS),
        "available_parameter_combinations": len(allowed) if status != "blocked" else 0,
    }


def prepare_factor_feasibility_report(
    *,
    bars_by_symbol: dict[str, list[Any]],
    request: dict[str, Any],
    fetch_errors: dict[str, str] | None = None,
    now: datetime | None = None,
    fundamental_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe daily-bar capabilities without attempting to evaluate a factor."""

    prepared = _prepare_factor_lab_data(
        bars_by_symbol=bars_by_symbol,
        request=request,
        fetch_errors=fetch_errors,
        now=now,
    )
    min_ic_periods = _bounded_int(request.get("min_ic_periods", 10), name="min_ic_periods", low=3, high=252)
    train_ratio = float(request.get("train_ratio", 0.6))
    validation_ratio = float(request.get("validation_ratio", 0.2))
    if train_ratio < 0.4 or train_ratio > 0.8 or validation_ratio < 0.1 or validation_ratio > 0.3:
        raise FactorLabError("invalid_data_split")
    if train_ratio + validation_ratio > 0.9:
        raise FactorLabError("test_split_too_small")
    horizon_days = _bounded_int(request.get("horizon_days", 5), name="horizon_days", low=1, high=20)
    label_capacity = _label_sample_capacity(
        prepared.calendar,
        horizon_days=horizon_days,
        train_ratio=train_ratio,
        validation_ratio=validation_ratio,
    )
    label_samples = dict(label_capacity["segments"])

    field_capabilities = {
        field: _field_capability(prepared.frames, (field,))
        for field in ("open", "high", "low", "close", "volume", "turnover")
    }
    families: dict[str, dict[str, Any]] = {}
    theoretical_parameter_combinations = 0
    available_parameter_combinations = 0
    for family, spec in _FAMILY_FEASIBILITY_SPECS.items():
        if family == "fundamental_metric":
            continue
        capability = _field_capability(prepared.frames, tuple(spec["required_fields"]))
        bounds = _family_parameter_bounds(
            family,
            capability=capability,
            label_samples=label_samples,
            min_ic_periods=min_ic_periods,
        )
        status, reason = _family_status_and_reason(
            family=family,
            bounds=bounds,
            capability=capability,
            frame_count=len(prepared.frames),
            calendar_rows=len(prepared.calendar),
            label_samples=label_samples,
            min_ic_periods=min_ic_periods,
        )
        static_bounds = {
            name: {"min": int(bound[0]), "max": int(bound[1])}
            for name, bound in spec["parameter_bounds"].items()
        }
        theoretical_count = _family_parameter_combination_count(family, static_bounds)
        available_count = _family_parameter_combination_count(family, bounds) if status != "blocked" else 0
        theoretical_parameter_combinations += theoretical_count
        available_parameter_combinations += available_count
        families[family] = {
            "status": status,
            "reason": reason,
            "required_fields": list(spec["required_fields"]),
            "evaluation_fields": list(spec["evaluation_fields"]),
            "required_window": spec["window_rule"],
            "parameter_bounds": bounds,
            "theoretical_parameter_combinations": theoretical_count,
            "available_parameter_combinations": available_count,
            "usable_symbols": capability["usable_symbols"],
            "usable_symbol_count": capability["usable_symbol_count"],
            "common_calendar_rows": capability["common_calendar_rows"],
            "longest_common_history": capability["longest_common_history"],
            "minimum_evaluation_samples": min_ic_periods,
            "label_samples": label_samples,
        }

    fundamental_family = _fundamental_family_report(
        request=request,
        context=fundamental_context,
        prepared=prepared,
        label_samples=label_samples,
        min_ic_periods=min_ic_periods,
    )
    families["fundamental_metric"] = fundamental_family
    if str(request.get("fundamental_data_mode") or "off") == "pit_us_v1":
        theoretical_parameter_combinations += int(fundamental_family.get("theoretical_parameter_combinations") or 0)
        available_parameter_combinations += int(fundamental_family.get("available_parameter_combinations") or 0)

    history: dict[str, dict[str, Any]] = {}
    unavailable = dict(fetch_errors or {})
    for symbol in prepared.expected_symbols:
        frame = prepared.raw_frames.get(symbol)
        if frame is None:
            unavailable.setdefault(symbol, "bars_not_returned")
            continue
        history[symbol] = {
            "rows": int(len(frame)),
            "first_date": _iso_date(frame.index[0]) if len(frame) else None,
            "last_date": _iso_date(frame.index[-1]) if len(frame) else None,
            "open_rows": int(_valid_field_mask(frame, "open").sum()),
            "high_rows": int(_valid_field_mask(frame, "high").sum()),
            "low_rows": int(_valid_field_mask(frame, "low").sum()),
            "close_rows": int(_valid_field_mask(frame, "close").sum()),
            "volume_rows": int(_valid_field_mask(frame, "volume").sum()),
            "turnover_rows": int(_valid_field_mask(frame, "turnover").sum()),
        }
        if symbol not in prepared.frames:
            unavailable.setdefault(symbol, "insufficient_history_under_40_session_rows")

    # Keep the legacy OHLCV summary stable while mode=off.  When PIT is
    # explicitly enabled, include its family in the aggregate counts.
    count_families = [
        row for family, row in families.items()
        if family != "fundamental_metric" or str(request.get("fundamental_data_mode") or "off") == "pit_us_v1"
    ]
    counts = {status: sum(1 for row in count_families if row["status"] == status)
              for status in ("computable", "degraded", "blocked")}
    formula_status = "blocked" if counts["computable"] + counts["degraded"] == 0 else (
        "degraded" if counts["degraded"] or counts["blocked"] else "computable"
    )
    unsupported_requirements = _unsupported_llm_requirements(request.get("llm_context"))
    if str(request.get("fundamental_data_mode") or "off") == "pit_us_v1":
        unsupported_requirements = _filter_pit_supported_requirements(
            unsupported_requirements,
            context=request.get("llm_context"),
            fundamental_family=fundamental_family,
        )
    allow_price_volume_proxy = bool(request.get("allow_price_volume_proxy", False))
    research_requirement_status = (
        "blocked" if unsupported_requirements and not allow_price_volume_proxy
        else "degraded" if unsupported_requirements
        else "computable"
    )
    overall_status = "blocked" if research_requirement_status == "blocked" else formula_status
    requested_symbol_count = len(prepared.expected_symbols)
    usable_symbol_count = len(prepared.frames)
    fields = {
        field: {
            "available": capability["usable_symbol_count"] >= 3 and capability["common_calendar_rows"] > 0,
            "usable_symbol_count": capability["usable_symbol_count"],
            "requested_symbol_count": requested_symbol_count,
            "common_calendar_rows": capability["common_calendar_rows"],
            "longest_common_history": capability["longest_common_history"],
            "coverage": capability["coverage"],
        }
        for field, capability in field_capabilities.items()
    }
    return {
        "version": "factor_feasibility_v1",
        "status": overall_status,
        "formula_status": formula_status,
        "as_of": prepared.closed_date.date().isoformat(),
        "summary": {
            **counts,
                "total": len(count_families),
                "all_family_total": len(families),
            "requested_symbols": requested_symbol_count,
            "usable_symbols": usable_symbol_count,
            "requested_symbol_count": requested_symbol_count,
            "usable_symbol_count": usable_symbol_count,
            "calendar_rows": len(prepared.calendar),
            "theoretical_parameter_combinations": theoretical_parameter_combinations,
            "available_parameter_combinations": available_parameter_combinations,
            "unavailable_parameter_combinations": max(
                0, theoretical_parameter_combinations - available_parameter_combinations
            ),
        },
        "fields": fields,
        "symbols": {
            "requested_symbol_count": requested_symbol_count,
            "fetched_symbol_count": len(bars_by_symbol),
            "usable_symbol_count": usable_symbol_count,
            "requested": prepared.expected_symbols,
            "fetched": sorted(bars_by_symbol),
            "usable": sorted(prepared.frames),
            "unavailable": unavailable,
            "history": history,
        },
        "calendar": {
            "session_rows": len(prepared.sessions),
            "common_close_rows": len(prepared.calendar),
            "first_date": _iso_date(prepared.calendar[0]) if prepared.calendar else None,
            "last_date": _iso_date(prepared.calendar[-1]) if prepared.calendar else None,
        },
        "label_capacity": label_capacity,
        "families": families,
        "fundamental": {
            "mode": str(request.get("fundamental_data_mode") or "off"),
            "snapshot_id": ((fundamental_context or {}).get("snapshot") or {}).get("snapshot_id")
            if isinstance(fundamental_context, dict) else None,
            "status": fundamental_family.get("status"),
            "reason": fundamental_family.get("reason"),
            "diagnostics": (fundamental_context or {}).get("diagnostics")
            if isinstance(fundamental_context, dict) else {},
            "fields": {
                metric: fundamental_family.get("metric_capabilities", {}).get(metric, {})
                for metric in _SUPPORTED_FUNDAMENTAL_METRICS
            },
            "metrics": list(_SUPPORTED_FUNDAMENTAL_METRICS),
        },
        "unsupported_research_requirements": unsupported_requirements,
        "research_requirement_status": research_requirement_status,
        "allow_price_volume_proxy": allow_price_volume_proxy,
        "research_requirement_reason": (
            "explicit_price_volume_proxy_confirmation_required"
            if research_requirement_status == "blocked"
            else "price_volume_proxy_explicitly_allowed"
            if unsupported_requirements
            else None
        ),
        "candidate_summary": {"computable": 0, "degraded": 0, "blocked": 0, "total": 0},
        "candidate_rows": [],
    }


def factor_proposal_feasibility(proposal: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Assess normalized proposal parameters against an already-computed report."""

    family = str(proposal.get("family") or "")
    family_report = (report.get("families") or {}).get(family)
    if not isinstance(family_report, dict):
        return {"status": "blocked", "reason": "family_not_present_in_feasibility_report"}
    status = str(family_report.get("status") or "blocked")
    bounds = family_report.get("parameter_bounds") if isinstance(family_report.get("parameter_bounds"), dict) else {}
    if status == "blocked":
        if family == "fundamental_metric":
            metric = str((proposal.get("params") or {}).get("metric") or "").strip().lower()
            metric_rows = family_report.get("metric_capabilities") if isinstance(family_report.get("metric_capabilities"), dict) else {}
            metric_row = metric_rows.get(metric) if isinstance(metric_rows.get(metric), dict) else {}
            return {
                "status": "blocked",
                "reason": str(family_report.get("reason") or metric_row.get("reason") or "pit_metric_unavailable_in_frozen_snapshot"),
                "required_fields": [metric] if metric else list(_SUPPORTED_FUNDAMENTAL_METRICS),
                "required_history": 0,
                "required_window": family_report.get("required_window"),
                "parameter_bounds": bounds,
                "coverage": metric_row.get("coverage"),
                "fallback": (
                    "启用 pit_us_v1 并选择包含该字段的冻结快照"
                    if str(family_report.get("reason") or "") in {"fundamental_data_mode_off", "pit_snapshot_not_selected"}
                    else None
                ),
            }
        return {
            "status": "blocked",
            "reason": str(family_report.get("reason") or "family_not_computable"),
            "required_fields": list(family_report.get("required_fields") or []),
            "required_window": family_report.get("required_window"),
            "parameter_bounds": bounds,
        }
    if family == "fundamental_metric":
        metric = str((proposal.get("params") or {}).get("metric") or "").strip().lower()
        allowed_metrics = []
        metric_bounds = bounds.get("metric") if isinstance(bounds, dict) else None
        if isinstance(metric_bounds, dict):
            allowed_metrics = [str(value) for value in list(metric_bounds.get("allowed") or [])]
        metric_capabilities = family_report.get("metric_capabilities") if isinstance(family_report.get("metric_capabilities"), dict) else {}
        metric_row = metric_capabilities.get(metric) if isinstance(metric_capabilities.get(metric), dict) else {}
        if metric not in _SUPPORTED_FUNDAMENTAL_METRICS:
            return {
                "status": "blocked",
                "reason": "unsupported_fundamental_metric",
                "required_fields": [metric] if metric else list(_SUPPORTED_FUNDAMENTAL_METRICS),
                "required_window": family_report.get("required_window"),
                "parameter_bounds": bounds,
            }
        if metric not in allowed_metrics or not bool(metric_row.get("available")):
            return {
                "status": "blocked",
                "reason": str(metric_row.get("reason") or "pit_metric_unavailable_in_frozen_snapshot"),
                "required_fields": [metric],
                "required_window": family_report.get("required_window"),
                "parameter_bounds": bounds,
                "coverage": metric_row.get("coverage"),
                "usable_symbol_count": metric_row.get("usable_symbol_count"),
                "fallback": "选择可用的 PIT metric，或刷新并显式选择包含该字段的冻结快照",
            }
        return {
            "status": "computable",
            "reason": "candidate_parameters_supported",
            "required_fields": [metric],
            "required_history": 0,
            "required_window": family_report.get("required_window"),
            "parameter_bounds": bounds,
            "usable_symbol_count": metric_row.get("usable_symbol_count"),
            "requested_symbol_count": (report.get("summary") or {}).get("requested_symbols"),
            "coverage": metric_row.get("coverage"),
        }
    for name, value in (proposal.get("params") or {}).items():
        allowed = bounds.get(name) if isinstance(bounds, dict) else None
        if isinstance(allowed, dict) and int(value) > int(allowed.get("max", 0)):
            return {
                "status": "blocked",
                "reason": f"parameter_exceeds_feasible_upper_bound:{name}:{value}>{allowed.get('max')}",
                "required_fields": list(family_report.get("required_fields") or []),
                "required_window": family_report.get("required_window"),
                "parameter_bounds": bounds,
                "fallback": f"将 {name} 窗口缩短至不超过 {allowed.get('max')} 个交易日后可重试",
            }
    spec = _FAMILY_FEASIBILITY_SPECS.get(family, {})
    parameters = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
    required_history = max(
        (
            int(parameters.get(name, 0)) + int(offset)
            for name, offset in dict(spec.get("history_offsets") or {}).items()
        ),
        default=0,
    )
    required_fields = list(family_report.get("required_fields") or [])
    field_reports = report.get("fields") if isinstance(report.get("fields"), dict) else {}
    field_coverages = [
        float(field_reports.get(field, {}).get("coverage"))
        for field in required_fields
        if isinstance(field_reports.get(field), dict)
        and field_reports.get(field, {}).get("coverage") is not None
    ]
    return {
        # A constrained family can still calculate this specific candidate.  The
        # family-level report retains the "degraded" status to make the lost
        # parameter range visible; candidate-level status describes the actual
        # formula that will be evaluated.
        "status": "computable",
        "reason": "candidate_parameters_supported",
        "required_fields": required_fields,
        "required_history": required_history,
        "required_window": family_report.get("required_window"),
        "parameter_bounds": bounds,
        "usable_symbol_count": family_report.get("usable_symbol_count"),
        "requested_symbol_count": (report.get("summary") or {}).get("requested_symbols"),
        # A price-volume factor is only as usable as its least-covered required
        # input.  Do not report close coverage for a volume-dependent formula.
        "coverage": min(field_coverages) if field_coverages else None,
    }


def normalize_factor_lab_proposals(request: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the complete deterministic candidate set used by preflight and evaluation."""

    raw_proposals: list[dict[str, Any]] = []
    if bool(request.get("include_default_factors", True)):
        raw_proposals.extend(default_factor_proposals())
    raw_proposals.extend(list(request.get("proposals") or []))
    proposals: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_proposals:
        proposal = normalize_factor_proposal(raw)
        if proposal["id"] in seen:
            raise FactorLabError(f"duplicate_factor_id:{proposal['id']}")
        seen.add(proposal["id"])
        proposals.append(proposal)
    if not proposals:
        raise FactorLabError("factor_proposals_empty")
    return proposals


def attach_factor_proposal_feasibility(
    proposals: list[dict[str, Any]], report: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Attach proposal-level outcomes without modifying a shared preflight family report."""

    annotated: list[dict[str, Any]] = []
    candidate_rows: list[dict[str, Any]] = []
    counts = {"computable": 0, "degraded": 0, "blocked": 0}
    for proposal in proposals:
        feasibility = factor_proposal_feasibility(proposal, report)
        status = str(feasibility.get("status") or "blocked")
        counts[status if status in counts else "blocked"] += 1
        annotated_proposal = {**proposal, "feasibility": feasibility}
        annotated.append(annotated_proposal)
        candidate_rows.append(
            {
                "id": proposal["id"],
                "family": proposal["family"],
                "source": proposal["source"],
                "params": dict(proposal.get("params") or {}),
                "status": status,
                "reason": feasibility.get("reason"),
                "required_fields": feasibility.get("required_fields") or [],
                "required_history": feasibility.get("required_history"),
                "required_window": feasibility.get("required_window"),
                "coverage": feasibility.get("coverage"),
                "fallback": feasibility.get("fallback"),
            }
        )
    annotated_report = dict(report)
    annotated_report["candidate_summary"] = {**counts, "total": len(candidate_rows)}
    annotated_report["candidate_rows"] = candidate_rows
    return annotated, annotated_report


def _rolling_slope(series: pd.Series, window: int) -> pd.Series:
    """Least-squares slope over a fixed trailing window, using only past rows."""

    size = int(window)
    x = np.arange(size, dtype=float)
    centered = x - float(x.mean())
    denominator = float(np.dot(centered, centered))
    return series.rolling(size, min_periods=size).apply(
        lambda values: float(np.dot(values, centered) / denominator),
        raw=True,
    )


def _safe_divide(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    return numerator.div(denominator.replace(0.0, np.nan)).replace([np.inf, -np.inf], np.nan)


def _factor_series(frame: pd.DataFrame, proposal: dict[str, Any]) -> pd.Series:
    family = proposal["family"]
    params = proposal["params"]
    close = frame["close"]
    volume = frame["volume"]
    safe_close = close.where(close > 0.0)
    safe_volume = volume.where(volume > 0.0)
    log_close = np.log(safe_close)
    log_volume = np.log1p(safe_volume)
    if family == "momentum":
        out = close.pct_change(int(params["window"]), fill_method=None)
    elif family == "reversal":
        out = -close.pct_change(int(params["window"]), fill_method=None)
    elif family == "volatility":
        returns = close.pct_change(fill_method=None)
        out = -returns.rolling(int(params["window"]), min_periods=int(params["window"])).std(ddof=0)
    elif family == "volume_ratio":
        short = safe_volume.rolling(int(params["short_window"]), min_periods=int(params["short_window"])).mean()
        long = safe_volume.rolling(int(params["long_window"]), min_periods=int(params["long_window"])).mean()
        out = _safe_divide(short, long) - 1.0
    elif family == "price_volume_confirm":
        momentum = close.pct_change(int(params["price_window"]), fill_method=None)
        baseline = safe_volume.rolling(
            int(params["volume_window"]), min_periods=int(params["volume_window"])
        ).mean()
        participation = _safe_divide(safe_volume, baseline).clip(lower=0.0, upper=3.0)
        out = momentum * participation
    elif family == "volume_growth":
        window = int(params["window"])
        out = log_volume.diff(window) / float(window)
    elif family == "volume_slope":
        out = _rolling_slope(log_volume, int(params["window"]))
    elif family == "volume_acceleration":
        out = _rolling_slope(log_volume, int(params["short_window"])) - _rolling_slope(
            log_volume, int(params["long_window"])
        )
    elif family == "volume_surprise":
        window = int(params["window"])
        prior = log_volume.shift(1)
        baseline = prior.rolling(window, min_periods=window).mean()
        dispersion = prior.rolling(window, min_periods=window).std(ddof=0)
        out = _safe_divide(log_volume - baseline, dispersion)
    elif family == "return_slope":
        out = _rolling_slope(log_close, int(params["window"]))
    elif family == "momentum_acceleration":
        short_window = int(params["short_window"])
        long_window = int(params["long_window"])
        out = log_close.diff(short_window) / float(short_window) - log_close.diff(long_window) / float(long_window)
    elif family == "trend_efficiency":
        window = int(params["window"])
        path = log_close.diff().abs().rolling(window, min_periods=window).sum()
        out = _safe_divide(log_close.diff(window), path)
    elif family == "downside_volatility":
        window = int(params["window"])
        downside = close.pct_change(fill_method=None).clip(upper=0.0)
        out = -np.sqrt(downside.pow(2).rolling(window, min_periods=window).mean())
    elif family == "volume_volatility":
        window = int(params["window"])
        out = -log_volume.diff().rolling(window, min_periods=window).std(ddof=0)
    elif family == "volume_persistence":
        window = int(params["window"])
        changes = log_volume.diff()
        out = changes.rolling(window, min_periods=window).corr(changes.shift(1))
    elif family == "price_volume_correlation":
        window = int(params["window"])
        out = log_close.diff().rolling(window, min_periods=window).corr(log_volume.diff())
    elif family == "price_volume_divergence":
        window = int(params["window"])
        price_changes = log_close.diff()
        volume_changes = log_volume.diff()
        normalized_price_slope = _safe_divide(
            _rolling_slope(log_close, window),
            price_changes.rolling(window, min_periods=window).std(ddof=0),
        )
        normalized_volume_slope = _safe_divide(
            _rolling_slope(log_volume, window),
            volume_changes.rolling(window, min_periods=window).std(ddof=0),
        )
        out = (normalized_price_slope - normalized_volume_slope).abs()
    elif family == "dollar_volume_growth":
        traded_value = safe_close * safe_volume
        short_window = int(params["short_window"])
        long_window = int(params["long_window"])
        short = traded_value.rolling(short_window, min_periods=short_window).mean()
        long = traded_value.rolling(long_window, min_periods=long_window).mean()
        out = _safe_divide(short, long) - 1.0
    elif family == "amihud_illiquidity":
        window = int(params["window"])
        traded_value = safe_close * safe_volume
        price_impact = _safe_divide(close.pct_change(fill_method=None).abs(), traded_value)
        out = -price_impact.rolling(window, min_periods=window).mean()
    elif family == "atr":
        window = int(params["window"])
        high = frame["high"].where(frame["high"] > 0.0)
        low = frame["low"].where(frame["low"] > 0.0)
        previous_close = close.shift(1)
        true_range = pd.concat(
            [high - low, (high - previous_close).abs(), (low - previous_close).abs()], axis=1
        ).max(axis=1)
        out = -_safe_divide(true_range, safe_close).rolling(window, min_periods=window).mean()
    elif family == "intraday_range":
        window = int(params["window"])
        range_ratio = _safe_divide(frame["high"] - frame["low"], safe_close)
        out = -range_ratio.rolling(window, min_periods=window).mean()
    elif family == "upper_shadow":
        window = int(params["window"])
        candle_range = (frame["high"] - frame["low"]).clip(lower=0.0)
        shadow = (frame["high"] - pd.concat([frame["open"], close], axis=1).max(axis=1)).clip(lower=0.0)
        out = _safe_divide(shadow, candle_range).rolling(window, min_periods=window).mean()
    elif family == "lower_shadow":
        window = int(params["window"])
        candle_range = (frame["high"] - frame["low"]).clip(lower=0.0)
        shadow = (pd.concat([frame["open"], close], axis=1).min(axis=1) - frame["low"]).clip(lower=0.0)
        out = _safe_divide(shadow, candle_range).rolling(window, min_periods=window).mean()
    elif family == "gap":
        window = int(params["window"])
        gap = _safe_divide(frame["open"], close.shift(1)) - 1.0
        out = gap.rolling(window, min_periods=window).mean()
    else:
        raise FactorLabError(f"unsupported_factor_family:{family}")
    return (out * int(proposal["direction"])).replace([np.inf, -np.inf], np.nan)


def _panel_for_series(frames: dict[str, pd.DataFrame], fn: Callable[[pd.DataFrame], pd.Series]) -> pd.DataFrame:
    return pd.DataFrame({symbol: fn(frame) for symbol, frame in frames.items()}).sort_index()


def _rank_ic(values: pd.Series, forward: pd.Series) -> float | None:
    pair = pd.concat([values.rename("factor"), forward.rename("forward")], axis=1).dropna()
    if len(pair) < 3 or pair["factor"].nunique() < 2 or pair["forward"].nunique() < 2:
        return None
    corr = pair["factor"].rank(method="average").corr(pair["forward"].rank(method="average"))
    return float(corr) if pd.notna(corr) else None


def _evaluate_factor(values: pd.DataFrame, forward: pd.DataFrame, dates: list[pd.Timestamp]) -> dict[str, Any]:
    ics: list[float] = []
    spreads: list[float] = []
    valid_points = 0
    possible_points = 0
    for dt in dates:
        if dt not in values.index or dt not in forward.index:
            continue
        factor_row = values.loc[dt]
        forward_row = forward.loc[dt]
        possible_points += int(forward_row.notna().sum())
        pair = pd.concat([factor_row.rename("factor"), forward_row.rename("forward")], axis=1).dropna()
        valid_points += len(pair)
        ic = _rank_ic(pair["factor"], pair["forward"])
        if ic is None:
            continue
        ics.append(ic)
        ordered = pair.sort_values("factor")
        bucket = max(1, len(ordered) // 5)
        if len(ordered) >= 3:
            spreads.append(float(ordered["forward"].iloc[-bucket:].mean() - ordered["forward"].iloc[:bucket].mean()))
    ic_mean = mean(ics) if ics else 0.0
    ic_std = pstdev(ics) if len(ics) > 1 else 0.0
    return {
        "rank_ic_mean": round(ic_mean, 8),
        "rank_ic_std": round(ic_std, 8),
        "rank_ic_ir": round(ic_mean / ic_std, 8) if ic_std > 1e-12 else 0.0,
        "rank_ic_positive_ratio": round(sum(1 for item in ics if item > 0) / len(ics), 8) if ics else 0.0,
        "quantile_spread_mean": round(mean(spreads), 8) if spreads else 0.0,
        "samples": len(ics),
        "coverage": round(valid_points / possible_points, 8) if possible_points else 0.0,
    }


def _empty_factor_evaluation() -> dict[str, Any]:
    return {
        "rank_ic_mean": 0.0,
        "rank_ic_std": 0.0,
        "rank_ic_ir": 0.0,
        "rank_ic_positive_ratio": 0.0,
        "quantile_spread_mean": 0.0,
        "samples": 0,
        "coverage": 0.0,
    }


def _segment_dates(dates: list[pd.Timestamp], train_ratio: float, validation_ratio: float) -> dict[str, list[pd.Timestamp]]:
    count = len(dates)
    train_end = max(1, min(count - 2, int(count * train_ratio)))
    validation_end = max(train_end + 1, min(count - 1, int(count * (train_ratio + validation_ratio))))
    return {
        "train": dates[:train_end],
        "validation": dates[train_end:validation_end],
        "test": dates[validation_end:],
    }


def _factor_correlation(left: pd.DataFrame, right: pd.DataFrame, dates: list[pd.Timestamp]) -> float:
    aligned = pd.concat(
        [left.reindex(dates).stack().rename("left"), right.reindex(dates).stack().rename("right")], axis=1
    ).dropna()
    if len(aligned) < 3:
        return 0.0
    corr = aligned["left"].corr(aligned["right"])
    return float(corr) if pd.notna(corr) else 0.0


def _composite_scores(
    factor_frames: dict[str, pd.DataFrame], factor_weights: dict[str, float], dt: pd.Timestamp
) -> pd.Series:
    score: pd.Series | None = None
    weight_sum: pd.Series | None = None
    for factor_id, weight in factor_weights.items():
        frame = factor_frames[factor_id]
        if dt not in frame.index:
            continue
        ranked = frame.loc[dt].rank(method="average", pct=True)
        contribution = ranked * float(weight)
        available_weight = ranked.notna().astype(float) * float(weight)
        score = contribution if score is None else score.add(contribution, fill_value=0.0)
        weight_sum = available_weight if weight_sum is None else weight_sum.add(available_weight, fill_value=0.0)
    if score is None or weight_sum is None:
        return pd.Series(dtype=float)
    return score.div(weight_sum.replace(0.0, np.nan)).dropna().sort_values(ascending=False)


def _portfolio_metrics(equity_curve: list[dict[str, Any]], daily_returns: list[float], initial_capital: float) -> dict[str, Any]:
    final_equity = float(equity_curve[-1]["equity"]) if equity_curve else float(initial_capital)
    total_return = final_equity / float(initial_capital) - 1.0 if initial_capital > 0 else 0.0
    periods = len(daily_returns)
    annual_return = (1.0 + total_return) ** (252.0 / periods) - 1.0 if periods > 0 and total_return > -1 else -1.0
    volatility = float(np.std(daily_returns, ddof=0) * math.sqrt(252.0)) if daily_returns else 0.0
    sharpe = float(np.mean(daily_returns) / np.std(daily_returns, ddof=0) * math.sqrt(252.0)) if daily_returns and np.std(daily_returns, ddof=0) > 1e-12 else 0.0
    peak = float(initial_capital)
    max_drawdown = 0.0
    for row in equity_curve:
        value = float(row["equity"])
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - value) / peak)
    return {
        "initial_capital": round(float(initial_capital), 2),
        "final_equity": round(final_equity, 2),
        "total_return_pct": round(total_return * 100.0, 4),
        "annual_return_pct": round(annual_return * 100.0, 4),
        "annual_volatility_pct": round(volatility * 100.0, 4),
        "sharpe_ratio": round(sharpe, 6),
        "max_drawdown_pct": round(max_drawdown * 100.0, 4),
        "trading_days": periods,
    }


def _run_portfolio_backtest(
    *,
    open_prices: pd.DataFrame,
    close_prices: pd.DataFrame,
    volume_prices: pd.DataFrame,
    factor_frames: dict[str, pd.DataFrame],
    factor_weights: dict[str, float],
    test_dates: list[pd.Timestamp],
    rebalance_days: int,
    top_k: int,
    candidate_limit: int,
    initial_capital: float,
    cost_bps: float,
) -> dict[str, Any]:
    calendar = [dt for dt in test_dates if dt in open_prices.index]
    if len(calendar) < 2:
        return {"ok": False, "error": "insufficient_test_dates", "equity_curve": [], "rebalances": []}
    signal_dates = calendar[:-1:rebalance_days]
    pending: dict[pd.Timestamp, tuple[pd.Timestamp, dict[str, float]]] = {}
    for signal_dt in signal_dates:
        current_idx = calendar.index(signal_dt)
        if current_idx + 1 >= len(calendar):
            continue
        effective_dt = calendar[current_idx + 1]
        scores = _composite_scores(factor_frames, factor_weights, signal_dt)
        candidates, _ = _select_liquidity_candidates(
            close_prices=close_prices,
            volume_prices=volume_prices,
            as_of=signal_dt,
            universe=list(scores.index),
            limit=candidate_limit,
        )
        executable = [
            symbol for symbol in candidates
            if symbol in scores.index and pd.notna(open_prices.at[effective_dt, symbol])
        ]
        selected = list(scores.reindex(executable).dropna().sort_values(ascending=False).index[:top_k])
        if len(selected) == top_k:
            pending[effective_dt] = (signal_dt, {symbol: 1.0 / len(selected) for symbol in selected})

    equity = float(initial_capital)
    benchmark_equity = float(initial_capital)
    current_weights: dict[str, float] = {}
    equity_curve: list[dict[str, Any]] = []
    daily_returns: list[float] = []
    benchmark_returns: list[float] = []
    rebalances: list[dict[str, Any]] = []
    total_cost = 0.0
    total_turnover = 0.0
    for idx in range(len(calendar) - 1):
        dt = calendar[idx]
        next_dt = calendar[idx + 1]
        rebalance_cost = 0.0
        if dt in pending:
            signal_dt, target = pending[dt]
            names = set(current_weights) | set(target)
            turnover = sum(abs(float(target.get(name, 0.0)) - float(current_weights.get(name, 0.0))) for name in names)
            rebalance_cost = turnover * float(cost_bps) / 10000.0
            cost_value = equity * rebalance_cost
            equity -= cost_value
            total_cost += cost_value
            total_turnover += turnover
            current_weights = target
            rebalances.append(
                {
                    "signal_date": signal_dt.date().isoformat(),
                    "execution_date": dt.date().isoformat(),
                    "target_weights": {key: round(value, 8) for key, value in target.items()},
                    "turnover": round(turnover, 8),
                    "estimated_cost": round(cost_value, 4),
                }
            )
        portfolio_return = 0.0
        for symbol, weight in current_weights.items():
            start = open_prices.at[dt, symbol] if symbol in open_prices.columns else np.nan
            end = open_prices.at[next_dt, symbol] if symbol in open_prices.columns else np.nan
            if pd.notna(start) and pd.notna(end) and float(start) > 0:
                portfolio_return += float(weight) * (float(end) / float(start) - 1.0)
        equity *= 1.0 + portfolio_return
        daily_returns.append((1.0 - rebalance_cost) * (1.0 + portfolio_return) - 1.0)

        valid = []
        for symbol in open_prices.columns:
            start = open_prices.at[dt, symbol]
            end = open_prices.at[next_dt, symbol]
            if pd.notna(start) and pd.notna(end) and float(start) > 0:
                valid.append(float(end) / float(start) - 1.0)
        benchmark_return = mean(valid) if valid else 0.0
        benchmark_equity *= 1.0 + benchmark_return
        benchmark_returns.append(benchmark_return)
        equity_curve.append(
            {
                "date": next_dt.date().isoformat(),
                "equity": round(equity, 4),
                "benchmark_equity": round(benchmark_equity, 4),
                "daily_return": round(portfolio_return - rebalance_cost, 8),
            }
        )
    metrics = _portfolio_metrics(equity_curve, daily_returns, initial_capital)
    benchmark_metrics = _portfolio_metrics(
        [{"equity": row["benchmark_equity"]} for row in equity_curve], benchmark_returns, initial_capital
    )
    metrics.update(
        {
            "benchmark_total_return_pct": benchmark_metrics["total_return_pct"],
            "excess_return_pct": round(metrics["total_return_pct"] - benchmark_metrics["total_return_pct"], 4),
            "total_turnover": round(total_turnover, 8),
            "average_rebalance_turnover": round(total_turnover / len(rebalances), 8) if rebalances else 0.0,
            "estimated_cost": round(total_cost, 4),
            "rebalance_count": len(rebalances),
        }
    )
    return {"ok": True, "metrics": metrics, "equity_curve": equity_curve, "rebalances": rebalances}


def _shadow_plan(
    *,
    close_prices: pd.DataFrame,
    volume_prices: pd.DataFrame | None = None,
    factor_frames: dict[str, pd.DataFrame],
    factor_weights: dict[str, float],
    top_k: int,
    candidate_limit: int | None = None,
    capital: float,
    artifact_hash: str,
    as_of: pd.Timestamp | None = None,
    expected_symbols: list[str] | None = None,
    unavailable_symbols: list[str] | None = None,
) -> dict[str, Any]:
    available_dates = sorted(set(close_prices.index).intersection(*(set(frame.index) for frame in factor_frames.values())))
    if not available_dates:
        return {"status": "empty", "signals": [], "target_positions": []}
    as_of = as_of if as_of is not None else available_dates[-1]
    universe = sorted(set(expected_symbols if expected_symbols is not None else close_prices.columns))
    if volume_prices is None:
        candidates = universe[: max(1, int(candidate_limit or len(universe)))]
        liquidity_check = {
            "window": 0,
            "ranked": [],
            "selected_symbols": candidates,
            "unavailable_symbols": [],
            "unavailable_reasons": {},
        }
    else:
        candidates, liquidity_check = _select_liquidity_candidates(
            close_prices=close_prices,
            volume_prices=volume_prices,
            as_of=as_of,
            universe=universe,
            limit=int(candidate_limit or len(universe)),
        )
    prices = close_prices.reindex(index=[as_of], columns=universe).iloc[0]
    unavailable_reasons = liquidity_check.get("unavailable_reasons") or {}
    data_unavailable = {
        symbol for symbol, reason in unavailable_reasons.items()
        if reason not in {"liquidity_window_incomplete", "liquidity_unavailable"}
    }
    missing = sorted(
        set(prices.index[~np.isfinite(prices) | (prices <= 0)]) & set(candidates)
        | data_unavailable
        | set(unavailable_symbols or [])
    )
    invalid_factors: set[str] = set()
    active = {key: weight for key, weight in factor_weights.items() if weight > 0}
    for key in active:
        values = factor_frames[key].reindex(index=[as_of], columns=candidates).iloc[0]
        invalid_factors.update(values.index[~np.isfinite(values)])
    valid = set(candidates) - set(missing) - invalid_factors if active else set()
    check = {
        "version": "closed_cross_section_v2",
        "as_of": as_of.date().isoformat(),
        "requested_top_k": top_k,
        "universe_count": len(universe),
        "scanned_count": len(universe),
        "candidate_limit": int(candidate_limit or len(universe)),
        "candidate_count": len(candidates),
        "available_count": len(valid),
        "missing_symbols": missing,
        "invalid_factor_symbols": sorted(invalid_factors),
        "liquidity_excluded_symbols": sorted(set(universe) - set(candidates) - set(missing)),
        "liquidity": liquidity_check,
        "status": "ready" if len(valid) >= top_k else "blocked",
    }
    if check["status"] != "ready":
        return {"status": "blocked", "execution_allowed": False, "as_of": check["as_of"], "data_check": check,
                "reason": "no_validated_factors" if not active else "shadow_top_k_not_met",
                "signals": [], "target_positions": []}
    scores = _composite_scores(factor_frames, active, as_of).reindex(sorted(valid)).dropna().sort_values(ascending=False)
    selected = list(scores.index[:top_k])
    weight = 1.0 / len(selected) if selected else 0.0
    targets: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []
    rebalance_id = f"shadow-{as_of.date().isoformat()}-{artifact_hash[:10]}"
    for symbol in selected:
        price = float(close_prices.at[as_of, symbol])
        notional = float(capital) * weight
        quantity = int(notional // price) if price > 0 else 0
        target = {
            "symbol": symbol,
            "rank": int(scores.index.get_loc(symbol)) + 1,
            "score": round(float(scores[symbol]), 8),
            "target_weight": round(weight, 8),
            "reference_price": round(price, 6),
            "target_notional": round(notional, 2),
            "target_quantity": quantity,
        }
        targets.append(target)
        signal_key = f"factor_lab|{artifact_hash}|{rebalance_id}|{symbol}"
        signals.append(
            {
                "signal_id": "FL-" + hashlib.sha256(signal_key.encode("utf-8")).hexdigest()[:20],
                "idempotency_key": hashlib.sha256(signal_key.encode("utf-8")).hexdigest(),
                "status": "shadow",
                "action": "target_position",
                **target,
            }
        )
    return {
        "status": "shadow_only",
        "data_check": check,
        "execution_allowed": False,
        "as_of": as_of.date().isoformat(),
        "execution_policy": "next_market_open",
        "rebalance_id": rebalance_id,
        "target_positions": targets,
        "signals": signals,
    }


def run_factor_lab(
    *, bars_by_symbol: dict[str, list[Any]], request: dict[str, Any], fetch_errors: dict[str, str] | None = None,
    now: datetime | None = None, feasibility_report: dict[str, Any] | None = None,
    fundamental_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    market = str(request.get("market") or "us").strip().lower()
    if market not in {"us", "hk", "cn"}:
        raise FactorLabError("invalid_market")
    horizon_days = _bounded_int(request.get("horizon_days", 5), name="horizon_days", low=1, high=20)
    rebalance_days = _bounded_int(request.get("rebalance_days", 5), name="rebalance_days", low=1, high=21)
    top_k = _bounded_int(request.get("top_k", 10), name="top_k", low=1, high=50)
    candidate_limit = _bounded_int(request.get("max_symbols", 60), name="max_symbols", low=3, high=60)
    max_factors = _bounded_int(request.get("max_factors", 4), name="max_factors", low=1, high=12)
    min_ic_periods = _bounded_int(request.get("min_ic_periods", 10), name="min_ic_periods", low=3, high=252)
    train_ratio = float(request.get("train_ratio", 0.6))
    validation_ratio = float(request.get("validation_ratio", 0.2))
    if train_ratio < 0.4 or train_ratio > 0.8 or validation_ratio < 0.1 or validation_ratio > 0.3:
        raise FactorLabError("invalid_data_split")
    if train_ratio + validation_ratio > 0.9:
        raise FactorLabError("test_split_too_small")
    min_mean_ic = float(request.get("min_mean_ic", 0.0))
    correlation_limit = float(request.get("correlation_limit", 0.85))
    if correlation_limit < 0.1 or correlation_limit > 1.0:
        raise FactorLabError("invalid_correlation_limit")
    initial_capital = float(request.get("initial_capital", 100000.0))
    cost_bps = float(request.get("cost_bps", 8.0))
    if initial_capital <= 0 or cost_bps < 0 or cost_bps > 500:
        raise FactorLabError("invalid_backtest_cost_or_capital")

    current = now or datetime.now(timezone.utc)
    prepared = _prepare_factor_lab_data(
        bars_by_symbol=bars_by_symbol,
        request=request,
        fetch_errors=fetch_errors,
        now=current,
    )
    closed_date = prepared.closed_date
    expected_symbols = prepared.expected_symbols
    frames = prepared.frames
    excluded_rows = prepared.excluded_rows
    if len(frames) < 3:
        raise FactorLabError("at_least_three_symbols_with_sufficient_bars_required")
    close_prices = prepared.close_prices
    volume_prices = prepared.volume_prices
    open_prices = prepared.open_prices
    calendar = prepared.calendar
    if len(calendar) < 60:
        raise FactorLabError("insufficient_common_history")
    forward = open_prices.shift(-(horizon_days + 1)).div(open_prices.shift(-1)) - 1.0

    if fundamental_context is None:
        fundamental_context = prepare_factor_lab_fundamental_context(
            bars_by_symbol=bars_by_symbol,
            request=request,
            snapshot=None,
            now=current,
        )

    report = feasibility_report or prepare_factor_feasibility_report(
        bars_by_symbol=bars_by_symbol,
        request=request,
        fetch_errors=fetch_errors,
        now=current,
        fundamental_context=fundamental_context,
    )
    proposals, report = attach_factor_proposal_feasibility(
        normalize_factor_lab_proposals(request), report
    )

    segments = _segment_dates(calendar, train_ratio, validation_ratio)
    factor_frames: dict[str, pd.DataFrame] = {}
    pit_panels = fundamental_context.get("panels") if isinstance(fundamental_context, dict) else {}
    for proposal in proposals:
        if (proposal.get("feasibility") or {}).get("status") == "blocked":
            continue
        if proposal.get("family") == "fundamental_metric":
            metric = str((proposal.get("params") or {}).get("metric") or "")
            panel = pit_panels.get(metric) if isinstance(pit_panels, dict) else None
            if isinstance(panel, pd.DataFrame):
                panel = panel.copy()
                # PIT normalizes symbols with a market suffix, while a broker
                # fetcher may key the same bars by bare ticker.  Align the
                # panel without changing the persisted symbol manifest.
                aliases = {
                    str(column): str(column).rsplit(".", 1)[0]
                    for column in panel.columns
                    if str(column) not in frames
                    and str(column).rsplit(".", 1)[-1].upper() in {"US", "HK", "SH", "SZ"}
                    and str(column).rsplit(".", 1)[0] in frames
                }
                if aliases:
                    panel = panel.rename(columns=aliases)
                factor_frames[proposal["id"]] = (
                    panel.reindex(index=prepared.sessions, columns=sorted(frames))
                    * int(proposal.get("direction") or 1)
                ).replace([np.inf, -np.inf], np.nan)
            continue
        factor_frames[proposal["id"]] = _panel_for_series(
            frames, lambda frame, p=proposal: _factor_series(frame, p)
        )
    # The candidate universe is selected on every date using only information
    # available then.  Apply the same mask to IC evaluation and correlation
    # screening so the research statistics describe the tradable universe.
    candidate_mask = pd.DataFrame(False, index=prepared.sessions, columns=sorted(frames))
    for dt in prepared.sessions:
        candidates, _ = _select_liquidity_candidates(
            close_prices=close_prices,
            volume_prices=volume_prices,
            as_of=dt,
            universe=sorted(frames),
            limit=candidate_limit,
        )
        if candidates:
            candidate_mask.loc[dt, candidates] = True
    evaluation_factor_frames = {
        factor_id: frame.reindex(index=prepared.sessions, columns=sorted(frames)).where(candidate_mask)
        for factor_id, frame in factor_frames.items()
    }
    evaluation_forward = forward.reindex(index=prepared.sessions, columns=sorted(frames)).where(candidate_mask)
    evaluations: list[dict[str, Any]] = []
    for proposal in proposals:
        feasibility = proposal.get("feasibility") or {}
        if feasibility.get("status") == "blocked":
            evaluations.append(
                {
                    "proposal": proposal,
                    "feasibility": feasibility,
                    "segments": {name: _empty_factor_evaluation() for name in segments},
                    "eligible": False,
                    "rejection_reason": feasibility.get("reason"),
                }
            )
            continue
        if proposal["id"] not in factor_frames:
            missing_feasibility = {
                **feasibility,
                "status": "blocked",
                "reason": "pit_panel_missing_for_candidate",
            }
            evaluations.append(
                {
                    "proposal": {**proposal, "feasibility": missing_feasibility},
                    "feasibility": missing_feasibility,
                    "segments": {name: _empty_factor_evaluation() for name in segments},
                    "eligible": False,
                    "rejection_reason": missing_feasibility["reason"],
                }
            )
            continue
        values = evaluation_factor_frames[proposal["id"]]
        stats = {name: _evaluate_factor(values, evaluation_forward, dates) for name, dates in segments.items()}
        train = stats["train"]
        validation = stats["validation"]
        eligible = (
            train["samples"] >= min_ic_periods
            and validation["samples"] >= min_ic_periods
            and train["rank_ic_mean"] > min_mean_ic
            and validation["rank_ic_mean"] > min_mean_ic
        )
        evaluations.append({"proposal": proposal, "feasibility": feasibility, "segments": stats, "eligible": eligible})

    ranked = sorted(
        [row for row in evaluations if row["eligible"]],
        key=lambda row: (
            float(row["segments"]["validation"]["rank_ic_mean"]),
            float(row["segments"]["train"]["rank_ic_mean"]),
        ),
        reverse=True,
    )
    selected: list[dict[str, Any]] = []
    rejected_correlated: list[dict[str, Any]] = []
    selection_dates = segments["train"] + segments["validation"]
    for row in ranked:
        factor_id = row["proposal"]["id"]
        conflicts = []
        for chosen in selected:
            chosen_id = chosen["proposal"]["id"]
            corr = _factor_correlation(evaluation_factor_frames[factor_id], evaluation_factor_frames[chosen_id], selection_dates)
            if abs(corr) >= correlation_limit:
                conflicts.append({"factor_id": chosen_id, "correlation": round(corr, 8)})
        if conflicts:
            rejected_correlated.append({"factor_id": factor_id, "conflicts": conflicts})
            continue
        selected.append(row)
        if len(selected) >= max_factors:
            break

    strengths = {
        row["proposal"]["id"]: max(
            0.0,
            float(row["segments"]["train"]["rank_ic_mean"])
            + float(row["segments"]["validation"]["rank_ic_mean"]),
        )
        for row in selected
    }
    strength_sum = sum(strengths.values())
    if selected and strength_sum <= 1e-12:
        factor_weights = {row["proposal"]["id"]: 1.0 / len(selected) for row in selected}
    else:
        factor_weights = {key: value / strength_sum for key, value in strengths.items()}

    data_manifest = {
        "latest_completed_date": closed_date.date().isoformat(),
        "excluded_unclosed_or_non_session_rows": excluded_rows,
        "requested_symbols": expected_symbols,
        "scan_symbols": len(expected_symbols),
        "candidate_limit": candidate_limit,
        "symbols": sorted(frames),
        "symbol_count": len(frames),
        "first_date": calendar[0].date().isoformat(),
        "last_date": calendar[-1].date().isoformat(),
        "calendar_rows": len(calendar),
        "bars": {
            symbol: {
                "rows": int(frame["close"].notna().sum()),
                "field_coverage": {
                    field: int(_valid_field_mask(frame, field).sum())
                    for field in ("open", "high", "low", "close", "volume", "turnover")
                },
                "first_date": frame["close"].first_valid_index().date().isoformat() if frame["close"].first_valid_index() is not None else None,
                "last_date": frame["close"].last_valid_index().date().isoformat() if frame["close"].last_valid_index() is not None else None,
            }
            for symbol, frame in sorted(frames.items())
        },
        "field_sources": {
            "open": "longbridge_daily_kline_or_public_fallback",
            "high": "longbridge_daily_kline_or_public_fallback",
            "low": "longbridge_daily_kline_or_public_fallback",
            "close": "longbridge_daily_kline_or_public_fallback",
            "volume": "longbridge_daily_kline_or_public_fallback",
            "turnover": "provider_turnover_or_close_times_volume",
        },
        "fetch_errors": dict(fetch_errors or {}),
        "feasibility_summary": report["summary"],
        "fundamental": report.get("fundamental") or {
            "mode": str(request.get("fundamental_data_mode") or "off"),
            "snapshot_id": ((fundamental_context or {}).get("snapshot") or {}).get("snapshot_id")
            if isinstance(fundamental_context, dict) else None,
            "diagnostics": (fundamental_context or {}).get("diagnostics")
            if isinstance(fundamental_context, dict) else {},
        },
    }
    artifact_input = {
        "version": FACTOR_LAB_VERSION,
        "market": market,
        "request": {
            key: value
            for key, value in request.items()
            if key not in {"generated_at", "llm_generation", "llm_context"}
        },
        "proposals": proposals,
        "data_manifest": data_manifest,
        "feasibility": report,
        "selected_factor_ids": [row["proposal"]["id"] for row in selected],
        "factor_weights": factor_weights,
    }
    artifact_hash = hashlib.sha256(
        json.dumps(artifact_input, ensure_ascii=True, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    backtest = _run_portfolio_backtest(
        open_prices=open_prices,
        close_prices=close_prices,
        volume_prices=volume_prices,
        factor_frames=factor_frames,
        factor_weights=factor_weights,
        test_dates=segments["test"],
        rebalance_days=rebalance_days,
        top_k=top_k,
        candidate_limit=candidate_limit,
        initial_capital=initial_capital,
        cost_bps=cost_bps,
    ) if selected else {"ok": False, "error": "no_validated_factors", "equity_curve": [], "rebalances": []}
    required_histories = [
        int((row.get("feasibility") or {}).get("required_history") or 0)
        for row in selected
        if factor_weights[row["proposal"]["id"]] > 0
    ]
    window = max(required_histories, default=1)
    incomplete_window = [symbol for symbol, frame in frames.items()
                         if len(frame) < window or not np.isfinite(frame.tail(window).to_numpy()).all()
                         or (frame.tail(window)[["open", "close"]] <= 0).any().any()]
    shadow = _shadow_plan(
        close_prices=close_prices,
        volume_prices=volume_prices,
        factor_frames={row["proposal"]["id"]: factor_frames[row["proposal"]["id"]] for row in selected},
        factor_weights=factor_weights,
        top_k=top_k,
        candidate_limit=candidate_limit,
        capital=initial_capital,
        artifact_hash=artifact_hash,
        as_of=closed_date,
        expected_symbols=expected_symbols,
        unavailable_symbols=incomplete_window,
    )
    generated_at = current.isoformat()
    snapshot_id = f"fl-{current.strftime('%Y%m%d%H%M%S')}-{artifact_hash[:10]}"
    source_summary: dict[str, dict[str, Any]] = {}
    selected_ids = {row["proposal"]["id"] for row in selected}
    for source in {proposal["source"] for proposal in proposals}:
        source_rows = [row for row in evaluations if row["proposal"]["source"] == source]
        evaluated_rows = [
            row for row in source_rows
            if str((row.get("feasibility") or {}).get("status") or "") != "blocked"
        ]
        source_summary[source] = {
            "candidates": len(source_rows),
            "evaluated": len(evaluated_rows),
            "blocked": len(source_rows) - len(evaluated_rows),
            "eligible": sum(1 for row in source_rows if row["eligible"]),
            "selected": sum(1 for row in source_rows if row["proposal"]["id"] in selected_ids),
            "validation_rank_ic_mean": round(
                mean(float(row["segments"]["validation"]["rank_ic_mean"]) for row in evaluated_rows), 8
            ) if evaluated_rows else 0.0,
        }
    return {
        "ok": True,
        "version": FACTOR_LAB_VERSION,
        "snapshot_id": snapshot_id,
        "artifact_hash": artifact_hash,
        "generated_at": generated_at,
        "market": market,
        "mode": "research_shadow",
        "approval": {"status": "shadow_only", "approved": False, "execution_allowed": False},
        "label_policy": "signal_close_to_next_open_forward_return",
        "split": {
            name: {
                "start": dates[0].date().isoformat() if dates else None,
                "end": dates[-1].date().isoformat() if dates else None,
                "rows": len(dates),
            }
            for name, dates in segments.items()
        },
        "config": {
            "horizon_days": horizon_days,
            "rebalance_days": rebalance_days,
            "top_k": top_k,
            "max_symbols": candidate_limit,
            "scan_symbols": len(expected_symbols),
            "max_factors": max_factors,
            "min_ic_periods": min_ic_periods,
            "min_mean_ic": min_mean_ic,
            "correlation_limit": correlation_limit,
            "initial_capital": initial_capital,
            "cost_bps": cost_bps,
        },
        "data_manifest": data_manifest,
        "feasibility": report,
        "fundamental": report.get("fundamental") or {},
        "factor_evaluations": evaluations,
        "selected_factors": [
            {**row["proposal"], "weight": round(factor_weights[row["proposal"]["id"]], 8)} for row in selected
        ],
        "rejected_correlated": rejected_correlated,
        "source_comparison": source_summary,
        "llm_generation": dict(request.get("llm_generation") or {}),
        "portfolio_backtest": backtest,
        "shadow_plan": shadow,
    }


class FactorLabStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
        os.replace(temp, path)

    def save_success(self, result: dict[str, Any]) -> None:
        with _STORE_LOCK:
            market = str(result.get("market") or "us").lower()
            snapshot_id = str(result.get("snapshot_id") or "")
            self._write_json(self.root / f"latest.{market}.json", result)
            self._write_json(self.root / "snapshots" / market / f"{snapshot_id}.json", result)
            self._append_experiment(
                {
                    "status": "completed",
                    "generated_at": result.get("generated_at"),
                    "market": market,
                    "snapshot_id": snapshot_id,
                    "artifact_hash": result.get("artifact_hash"),
                    "candidate_count": len(result.get("factor_evaluations") or []),
                    "selected_factor_ids": [row.get("id") for row in result.get("selected_factors") or []],
                    "backtest_metrics": (result.get("portfolio_backtest") or {}).get("metrics") or {},
                    "source_comparison": result.get("source_comparison") or {},
                    "llm_generation": result.get("llm_generation") or {},
                }
            )
            self._update_registry(result)

    def save_failure(self, *, market: str, request: dict[str, Any], error: str) -> None:
        with _STORE_LOCK:
            self._append_experiment(
                {
                    "status": "failed",
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "market": str(market or "us").lower(),
                    "error": str(error),
                    "request_hash": hashlib.sha256(
                        json.dumps(request, sort_keys=True, default=str).encode("utf-8")
                    ).hexdigest(),
                }
            )

    def _append_experiment(self, row: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "experiments.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    def _update_registry(self, result: dict[str, Any]) -> None:
        path = self.root / "factor_registry.json"
        registry = self._read_json(path) or {"version": FACTOR_LAB_VERSION, "markets": {}}
        markets = registry.get("markets") if isinstance(registry.get("markets"), dict) else {}
        market = str(result.get("market") or "us").lower()
        market_entry = markets.get(market) if isinstance(markets.get(market), dict) else {}
        factors = market_entry.get("factors") if isinstance(market_entry.get("factors"), dict) else {}
        selected_ids = {str(row.get("id")) for row in result.get("selected_factors") or []}
        for evaluation in result.get("factor_evaluations") or []:
            proposal = evaluation.get("proposal") or {}
            factor_id = str(proposal.get("id") or "")
            feasibility = evaluation.get("feasibility") or proposal.get("feasibility") or {}
            blocked = str(feasibility.get("status") or "") == "blocked"
            factors[factor_id] = {
                "factor_id": factor_id,
                "status": "blocked" if blocked else "validated" if factor_id in selected_ids else "candidate",
                "proposal": proposal,
                "last_evaluation": evaluation.get("segments") or {},
                "blocked_reason": feasibility.get("reason") if blocked else None,
                "last_snapshot_id": result.get("snapshot_id"),
                "last_artifact_hash": result.get("artifact_hash"),
                "updated_at": result.get("generated_at"),
            }
        markets[market] = {"updated_at": result.get("generated_at"), "factors": factors}
        registry.update({"version": FACTOR_LAB_VERSION, "updated_at": result.get("generated_at"), "markets": markets})
        self._write_json(path, registry)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def latest(self, market: str) -> dict[str, Any] | None:
        return self._read_json(self.root / f"latest.{str(market).lower()}.json")

    def registry(self) -> dict[str, Any]:
        return self._read_json(self.root / "factor_registry.json") or {"version": FACTOR_LAB_VERSION, "markets": {}}

    def experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        path = self.root / "experiments.jsonl"
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        value = json.loads(line)
                        if isinstance(value, dict):
                            rows.append(value)
                    except Exception:
                        continue
        except Exception:
            return []
        return rows[-max(1, min(500, int(limit))) :][::-1]


def run_factor_lab_with_fetcher(
    *, fetch_bars: Callable[[str, int, str], list[Any]], request: dict[str, Any], store: FactorLabStore,
    now: datetime | None = None, fetched: FactorLabFetchedBars | None = None,
    feasibility_report: dict[str, Any] | None = None,
    fundamental_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    market = str(request.get("market") or "us").lower()
    try:
        fetched = fetched or fetch_factor_lab_bars(fetch_bars=fetch_bars, request=request)
        feasibility = feasibility_report or prepare_factor_feasibility_report(
            bars_by_symbol=fetched.bars_by_symbol,
            request=request,
            fetch_errors=fetched.fetch_errors,
            now=now,
            fundamental_context=fundamental_context,
        )
        result = run_factor_lab(
            bars_by_symbol=fetched.bars_by_symbol,
            request=request,
            fetch_errors=fetched.fetch_errors,
            now=now,
            feasibility_report=feasibility,
            fundamental_context=fundamental_context,
        )
        store.save_success(result)
        return result
    except Exception as exc:
        store.save_failure(market=market, request=request, error=str(exc))
        raise
