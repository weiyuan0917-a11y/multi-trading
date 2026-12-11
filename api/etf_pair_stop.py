"""Account-scoped, opt-in protection. A submission acknowledgement is not protection."""
import json
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from uuid import uuid4

from api.brokers import service_layer
from api.etf_pair_recovery import worker_session, scope_key, managed_positions, broker_snapshot
from api.services.trade_permissions import resolve_l3_confirmation_token
from api.services.trade_safety import live_trading_kill_switch_enabled, live_trading_dry_run_enabled

log = logging.getLogger(__name__)


def _permitted(service, journal, scope, closing):
    session = worker_session.get()
    cfg = service.get_config()
    opts = cfg.get('pair_trading') or {}
    return bool(session and session[0] == scope and not session[1].is_set()
                and scope_key(service._account_context()) == scope and scope in journal.restart_scopes()
                and opts.get('enabled') and opts.get('execution_mode') == 'small_auto'
                and (closing or opts.get('broker_stop_enabled') is True)
                and cfg.get('auto_execute') and cfg.get('pair_mode_allow_auto_execute') and not cfg.get('dry_run_mode', True)
                and not live_trading_kill_switch_enabled() and not live_trading_dry_run_enabled())


def sync_stop(service, journal, scope, pair, symbol, *, closing, stop, root):
    from api import main
    from api.factor_lab_live_runtime import LiveBroker
    from api.factor_lab_worker import market_session_state
    try:
        if pair.market != 'us' or not _permitted(service, journal, scope, closing):
            return '未操作：实盘授权、账户或 Worker 状态不满足。'
        if not closing and not market_session_state('us')['in_session']:
            return '尚未挂券商止损：仅在美股常规交易时段挂单及触发。'
        owner, provider, account = json.loads(scope)
        if provider != 'longbridge':
            return '当前券商不支持托管止损。'
        broker = LiveBroker(main, owner, account, pair.market)
        snapshot, ledger = broker_snapshot(journal, scope, pair.market, broker=broker)
        current = ledger.get(pair.pair_id, {}).get('stop') or {}

        def authorize():
            if not _permitted(service, journal, scope, closing) or broker.current_identity() != broker.identity:
                raise ValueError('pair_stop_authorization_changed')
            service_layer.assert_pair_stop_context(broker.tctx, owner, account)
            token = resolve_l3_confirmation_token(None, owner_id=owner, root=root)
            main._ensure_l3_confirmation(token, owner_id=owner)

        if closing:
            if (not stop or current.get('key') != stop['key'] or current.get('symbol') != symbol or current.get('done')
                    or current.get('error') or current.get('stop_state') != 'working' or not current.get('oid')):
                return '止损状态已变化；等下一轮核实剩余持仓，不另行卖出。'
            managed_positions(pair, snapshot, ledger)
            authorize()
            if not journal.claim_cancel(current['key']):
                return '撤单待核实，不重复撤单或卖出；长时间未确认请到券商核对。'
            service_layer.cancel_order(broker.tctx, current['oid'])
            return '已请求撤销止损单；确认撤单及剩余可卖数量后再平仓。'

        if stop or current or not 0 < pair.hard_stop_pct < 100:
            return '未新增止损单：已有止损记录或止损比例无效。'
        positions = managed_positions(pair, snapshot, ledger, purpose='sell', sell_symbol=symbol)
        position = positions[0 if symbol == pair.long_symbol else 1]
        qty = position['quantity']
        trigger = (Decimal(str(position['cost_price'])) * (1 - Decimal(str(pair.hard_stop_pct)) / 100)).quantize(Decimal('.01'), rounding=ROUND_DOWN)
        quote = main.broker_get_quotes(broker.qctx, [symbol])[0]
        stamp = main._extract_quote_timestamp(quote)
        last = Decimal(str(quote.last_done))
        if (quote.symbol != symbol or not stamp or not 0 <= (datetime.now(timezone.utc)-stamp).total_seconds() <= pair.max_quote_age_seconds
                or not last.is_finite() or not 0 < trigger < last):
            return '未挂止损：报价过期、标的不符或已到触发价。'
        risk_ok, _ = service._check_risk_limits(symbol, qty, float(last), action='sell')
        if not risk_ok:
            return '未挂止损：未通过卖出风控。'
        authorize()
        key = uuid4().hex[:28]
        journal.reserve(scope, pair.pair_id, asdict(pair), key, symbol, 'sell', qty, stop_trigger=trigger)
        try:
            response = service_layer.submit_pair_stop(broker.tctx, symbol=symbol, qty=qty, trigger=trigger, owner=owner, account=account, key=key)
        except service_layer.PairStopNotSubmitted:
            journal.acknowledge(key, unsent=True)
            return '未提交止损单：实盘安全校验未通过，当前没有券商止损保护。'
        oid = str(getattr(response, 'order_id', '') or '')
        if getattr(response, 'dry_run', False) and not getattr(response, 'idempotent_replay', False):
            journal.acknowledge(key, unsent=True)
            return '未挂止损：安全层为模拟模式，没有实盘保护。'
        if oid and not getattr(response, 'dry_run', False):
            journal.acknowledge(key, oid)
        return '止损单待券商核实，尚不能确认保护生效。'
    except Exception as exc:
        log.warning('ETF protection %s: %s', pair.pair_id, type(exc).__name__)
        return '券商止损未确认，请到券商核对订单；结果不明时不重复卖出。'
