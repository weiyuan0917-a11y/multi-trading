from api.routers.agent_strategy_lab import router as agent_strategy_lab_router
from api.routers.auto_trader import router as auto_trader_router
from api.routers.backtest import router as backtest_router
from api.routers.backtests import router as backtests_router
from api.routers.cloud_collector_status import router as cloud_collector_status_router
from api.routers.dashboard_market import router as dashboard_market_router
from api.routers.fees_risk import router as fees_risk_router
from api.routers.market_data import router as market_data_router
from api.routers.market_news import router as market_news_router
from api.routers.notifications import router as notifications_router
from api.routers.options_trade import router as options_trade_router
from api.routers.qqq_0dte_quote_collector import router as qqq_0dte_quote_collector_router
from api.routers.qqq_0dte_strategy import router as qqq_0dte_strategy_router
from api.routers.setup import router as setup_router
from api.routers.auto_trading import router as auto_trading_router
from api.routers.audit import router as audit_router
from api.routers.workflow import router as workflow_router

__all__ = [
    "auto_trader_router",
    "agent_strategy_lab_router",
    "backtest_router",
    "backtests_router",
    "cloud_collector_status_router",
    "dashboard_market_router",
    "fees_risk_router",
    "market_data_router",
    "market_news_router",
    "notifications_router",
    "options_trade_router",
    "qqq_0dte_quote_collector_router",
    "qqq_0dte_strategy_router",
    "setup_router",
    "auto_trading_router",
    "audit_router",
    "workflow_router",
]
