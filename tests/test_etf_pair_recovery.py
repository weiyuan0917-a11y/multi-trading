from types import SimpleNamespace

import pytest

from api.etf_pair_recovery import PairJournal, managed_positions, recovery_summary, scope_key
from api.etf_pair_worker import EtfPairWorkerManager


CONTEXT = dict(owner_id='alice', account_id='a', broker_provider='longbridge')
SCOPE = scope_key(CONTEXT)
CONFIG = dict(pair_id='semi', long_symbol='SOXL.US', short_symbol='SOXS.US', market='us')
PAIR = SimpleNamespace(**CONFIG)
STAMP = '2026-11-25T15:00:00+00:00'


def report(n, status, price=10):
    return dict(order_id='100', remark='mt-signal', symbol=PAIR.long_symbol, side='buy', quantity=10,
                filled_quantity=n, filled_at=STAMP, avg_fill_price=price, status=status,
                receipts=[('fill1', 4, '10', STAMP)] if n == 4 else [('fill1', 4, '10', STAMP), ('fill2', 6, '12', STAMP)])


def test_recover_unknown_partial_terminal_then_sell_only_owned(tmp_path):
    path = tmp_path / 'ledger.db'
    j = PairJournal(path)
    j.reserve(SCOPE, 'semi', CONFIG, 'signal', PAIR.long_symbol, 'buy', 10)
    j = PairJournal(path)
    j.reconcile(SCOPE, [{**report(10, 'Filled'), 'remark': 'manual'}], lambda _: None)
    with pytest.raises(ValueError, match='unconfirmed'):
        j.reserve(SCOPE, 'semi', CONFIG, 'another', PAIR.long_symbol, 'buy', 10)
    j.reconcile(SCOPE, [report(4, 'PartialFilled')], lambda _: None)
    snapshot = dict(open_orders=[], positions={PAIR.long_symbol: dict(quantity=15, available_quantity=15)})
    with pytest.raises(ValueError, match='unconfirmed'):
        managed_positions(PAIR, snapshot, j.inventory(SCOPE))
    j = PairJournal(path)
    for _ in range(2):
        j.reconcile(SCOPE, [report(10, 'Filled', 11.2)], lambda _: None)
    ledger = j.inventory(SCOPE)
    held, _ = managed_positions(PAIR, snapshot, ledger)
    assert held == dict(quantity=10, cost_price=11.2, opened_at=STAMP)
    assert recovery_summary(PAIR, snapshot, ledger, True)['exit_only']
    assert j.inventory(scope_key({**CONTEXT, 'account_id': 'b'})) == {}
    with j.db() as db:
        assert db.execute('select count(*) from receipts').fetchone()[0] == 2
    with pytest.raises(ValueError, match='mismatch'):
        j.reserve(SCOPE, 'semi', CONFIG, 'too_many', PAIR.long_symbol, 'sell', 11)
    with pytest.raises(ValueError, match='active_order'):
        managed_positions(PAIR, {**snapshot, 'open_orders': [{'symbol': PAIR.long_symbol}]}, ledger)
    j.reserve(SCOPE, 'semi', CONFIG, 'sell', PAIR.long_symbol, 'sell', 10)
    with pytest.raises(ValueError, match='unconfirmed'):
        j.reserve(SCOPE, 'semi', CONFIG, 'sell2', PAIR.long_symbol, 'sell', 10)


def test_uncertain_legacy_identity_never_seeds_holdings(tmp_path):
    j = PairJournal(tmp_path / 'db')
    fill = dict(**CONTEXT, order_id='100', signal_id='signal', symbol=PAIR.long_symbol, action='buy', filled_quantity=10)
    legacy = dict(positions={PAIR.long_symbol: dict(source='worker', quantity=10)}, fills={'100': fill})
    sig = dict(**fill, quantity=10, created_at=STAMP, pair_trading={'pair_id': 'semi'})
    j.seed_legacy(SCOPE, {'semi': CONFIG}, {'signal': {**sig, 'account_id': 'b'}}, legacy)
    assert not j.rows(SCOPE)
    j.seed_legacy(SCOPE, {'semi': CONFIG}, {'signal': sig}, legacy)
    assert j.inventory(SCOPE)['semi']['pending']
    assert not j.rows(SCOPE)[0]['filled']
    j.reconcile(SCOPE, [], lambda _: report(10, 'Filled'))
    assert j.rows(SCOPE)[0]['filled'] == 10


def test_opt_in_restart_scope_lock_and_manual_stop(tmp_path):
    j = PairJournal(tmp_path / 'worker.db')
    cfg = dict(enabled=True, pairs={'semi': CONFIG})
    service = SimpleNamespace(_account_context=lambda: CONTEXT, get_config=lambda: {'pair_trading': cfg}, run_scan_once=lambda **_: {'ok': True})
    manager = lambda: EtfPairWorkerManager(lambda _: service, journal=j)
    first, second = manager(), manager()
    try:
        first.start('alice')
        with pytest.raises(RuntimeError, match='already_owned'):
            second.start('alice')
        first.shutdown()
        second.resume()
        assert not second.status('alice')['running']
        cfg['resume_after_restart'] = True
        second.resume()
        assert second.status('alice')['running']
        second.stop('alice')
        first.resume()
        assert not first.status('alice')['running'] and j.restart_scopes() == []
    finally:
        first.shutdown()
        second.shutdown()


def test_manual_stop_blocks_inflight_worker_intent(tmp_path):
    from threading import Event
    from api.etf_pair_recovery import worker_session
    j = PairJournal(tmp_path / 'db')
    j.desired(SCOPE, True)
    token = worker_session.set((SCOPE, Event()))
    try:
        PairJournal(j.path).desired(SCOPE, False)
        with pytest.raises(ValueError, match='stopped'):
            j.reserve(SCOPE, 'semi', CONFIG, 'signal', PAIR.long_symbol, 'buy', 10)
        assert not j.rows(SCOPE)
    finally:
        worker_session.reset(token)


def test_reconnect_after_offline_fill_uses_execution_price_and_time(tmp_path, monkeypatch):
    from datetime import datetime
    from api import factor_lab_live_runtime as runtime
    from api.etf_pair_recovery import broker_snapshot
    j = PairJournal(tmp_path / 'db')
    j.reserve(SCOPE, 'semi', CONFIG, 'signal', PAIR.long_symbol, 'buy', 10)
    fills = [SimpleNamespace(trade_id=tid, order_id='100', quantity=qty, price=price,
                             trade_done_at=datetime.fromisoformat(STAMP))
             for tid, qty, price in [('1', 4, 10), ('2', 6, 12)]]
    broker = SimpleNamespace(inventory=lambda: {'positions': {}, 'open_orders': []},
                             lookup=lambda _: {**report(10, 'Filled'), 'filled_at': None},
                             tctx=SimpleNamespace(history_executions=lambda **_: fills, today_executions=lambda **_: fills))
    monkeypatch.setattr(runtime, 'LiveBroker', lambda *args: broker)
    _, ledger = broker_snapshot(j, SCOPE, 'us')
    assert ledger['semi']['positions'][PAIR.long_symbol] == dict(quantity=10, cost_price=11.2, opened_at=STAMP)
    with j.db() as db:
        assert db.execute('select count(*) from receipts').fetchone()[0] == 2


def seeded(tmp_path):
    j = PairJournal(tmp_path / 'db')
    j.reserve(SCOPE, 'semi', CONFIG, 'signal', PAIR.long_symbol, 'buy', 10)
    j.reconcile(SCOPE, [report(10, 'Filled')], lambda _: None)
    return j


def balance(qty, available=None):
    return dict(quantity=qty, available_quantity=qty if available is None else available)


def test_manual_opposite_activity_does_not_block_owned_exit(tmp_path):
    j = seeded(tmp_path)
    account = dict(positions={PAIR.long_symbol:balance(15), PAIR.short_symbol:balance(9)},
                   open_orders=[dict(symbol=PAIR.short_symbol)])
    held, other = managed_positions(PAIR, account, j.inventory(SCOPE), purpose='sell', sell_symbol=PAIR.long_symbol)
    assert (held['quantity'], other['quantity']) == (10, 0)
    with pytest.raises(ValueError, match='active_order'):
        managed_positions(PAIR, account, j.inventory(SCOPE), purpose='buy')
    account['open_orders'].append(dict(symbol=PAIR.long_symbol))
    with pytest.raises(ValueError, match='active_order'):
        managed_positions(PAIR, account, j.inventory(SCOPE), purpose='sell', sell_symbol=PAIR.long_symbol)


def test_order_error_isolated_except_for_shared_symbol(tmp_path):
    j = PairJournal(tmp_path / 'db')
    other = dict(pair_id='nas', market='us', long_symbol='TQQQ.US', short_symbol='SQQQ.US')
    j.reserve(SCOPE, 'semi', CONFIG, 'signal', PAIR.long_symbol, 'buy', 10)
    j.reserve(SCOPE, 'nas', other, 'nas-buy', other['long_symbol'], 'buy', 10)
    first = report(0, 'New'); second = dict(report(10,'Filled'), order_id='200', symbol='TQQQ.US', remark='mt-nas-buy')
    j.reconcile(SCOPE, [first, second], lambda _: None)
    def timeout(_): raise TimeoutError('private upstream message')
    j.reconcile(SCOPE, [], timeout)
    ledger = j.inventory(SCOPE); account = dict(positions={'TQQQ.US':balance(10)},open_orders=[])
    issue = recovery_summary(PAIR, account, ledger, False)['issues'][0]
    assert issue['error'] == 'order_lookup_failed' and issue['last_ok']
    assert not recovery_summary(SimpleNamespace(**other), account, ledger, False)['issues']
    assert managed_positions(SimpleNamespace(**other), account, ledger)[0]['quantity']==10
    shared = SimpleNamespace(**dict(other, pair_id='shared', long_symbol=PAIR.long_symbol))
    with pytest.raises(ValueError,match='unconfirmed'): managed_positions(shared, account, ledger)
    j.reconcile(SCOPE, [first], lambda _:None)
    assert not recovery_summary(PAIR, account, j.inventory(SCOPE), False)['issues']


def test_inventory_unavailable_keeps_last_good_account_time(tmp_path):
    from api.etf_pair_recovery import broker_snapshot, BrokerInventoryUnavailable
    j = PairJournal(tmp_path / 'db')
    ok, _ = broker_snapshot(j, SCOPE, 'us', broker=SimpleNamespace(inventory=lambda: dict(open_orders=[],positions={})))
    with pytest.raises(BrokerInventoryUnavailable) as ex:
        broker_snapshot(PairJournal(j.path), SCOPE, 'us', broker=SimpleNamespace(inventory=lambda: {}))
    assert ex.value.recovery['last_inventory_ok'] == ok['checked_at']
    with pytest.raises(BrokerInventoryUnavailable) as ex:
        broker_snapshot(j, scope_key(dict(CONTEXT,account_id='b')), 'us', broker=SimpleNamespace(inventory=lambda: {}))
    assert ex.value.recovery['last_inventory_ok'] is None


def stop_report(**changes):
    row = dict(order_id='st', remark='mt-s', symbol=PAIR.long_symbol, side='sell', quantity=10,
               filled_quantity=0, status='New', order_type='mit', trigger_status='active',
               tif='gtc', outside_rth='rthonly', trigger_price='9.0')
    return dict(row, **changes)


@pytest.mark.parametrize('change',[{'trigger_status':'released'},{'outside_rth':'anytime'},{'trigger_price':'8'},{'order_type':'mo'},{'tif':'day'}])
def test_stop_requires_positive_provider_confirmation(tmp_path,change):
    j=seeded(tmp_path); j.reserve(SCOPE,'semi',CONFIG,'s',PAIR.long_symbol,'sell',10,stop_trigger=9)
    j.reconcile(SCOPE,[stop_report(**change)],lambda _:None)
    assert j.inventory(SCOPE)['semi']['stop']['stop_state']=='unconfirmed'
    assert not j.claim_cancel('s')


def test_stop_serializes_exit_and_partial_fill_across_restart(tmp_path):
    j=seeded(tmp_path); j.reserve(SCOPE,'semi',CONFIG,'s',PAIR.long_symbol,'sell',10,stop_trigger=9)
    order=stop_report(); j.reconcile(SCOPE,[order],lambda _:None)
    account=dict(positions={PAIR.long_symbol:balance(15,5)},open_orders=[order])
    ledger=j.inventory(SCOPE); assert ledger['semi']['stop']['stop_state']=='working'
    assert managed_positions(PAIR, account, ledger)[0]['quantity']==10
    with pytest.raises(ValueError,match='unconfirmed'):
        managed_positions(PAIR, account, ledger,purpose='sell',sell_symbol=PAIR.long_symbol)
    assert j.claim_cancel('s') and not PairJournal(j.path).claim_cancel('s')
    partial=stop_report(status='PartialFilled',filled_quantity=4, avg_fill_price=8.95,filled_at=STAMP)
    j.reconcile(SCOPE,[partial],lambda _:None)
    with pytest.raises(ValueError,match='unconfirmed'):
        j.reserve(SCOPE,'semi',CONFIG,'duplicate',PAIR.long_symbol,'sell',6)
    j=PairJournal(j.path); j.reconcile(SCOPE,[dict(partial,status='Canceled')],lambda _:None)
    account.update(positions={PAIR.long_symbol:balance(11)},open_orders=[])
    assert managed_positions(PAIR,account,j.inventory(SCOPE),purpose='sell',sell_symbol=PAIR.long_symbol)[0]['quantity']==6
    assert not j.claim_cancel('s')
    with pytest.raises(ValueError,match='mismatch'): j.reserve(SCOPE,'semi',CONFIG,'excess',PAIR.long_symbol,'sell',7)
    j.reserve(SCOPE,'semi',CONFIG,'ordinary',PAIR.long_symbol,'sell',6)


@pytest.mark.parametrize('outcome', ['accepted', 'lost', 'blocked'])
def test_opt_in_stop_survives_worker_restart_without_duplicate(tmp_path, monkeypatch, outcome):
    from datetime import datetime, timezone
    from decimal import Decimal
    from threading import Event
    from unittest.mock import Mock
    from api import etf_pair_stop as s, main, factor_lab_live_runtime as rt, factor_lab_worker as fw
    from api.etf_pair_trading import PairConfig
    from api.etf_pair_recovery import worker_session

    j = seeded(tmp_path)
    j.desired(SCOPE, True)
    pair = PairConfig(**CONFIG)
    symbol = pair.long_symbol
    opts = dict(enabled=True, execution_mode='small_auto', broker_stop_enabled=False)
    cfg = dict(pair_trading=opts, auto_execute=True, pair_mode_allow_auto_execute=True, dry_run_mode=False)
    svc = SimpleNamespace(get_config=lambda: cfg, _account_context=lambda: CONTEXT,
                          _check_risk_limits=lambda *a, **kw: (True, ''))
    snapshot = dict(positions={symbol: balance(15)}, open_orders=[])
    monkeypatch.setattr(s, 'broker_snapshot', lambda journal,*a,**kw: (snapshot,journal.inventory(SCOPE)))
    broker = SimpleNamespace(identity='sim',current_identity=lambda: 'sim', tctx=object(), qctx=object())
    monkeypatch.setattr(rt, 'LiveBroker', lambda *a:broker)
    session = {'in_session': False}
    monkeypatch.setattr(fw, 'market_session_state', lambda _: session)
    for name in ['live_trading_dry_run_enabled','live_trading_kill_switch_enabled']:
        monkeypatch.setattr(s,name,lambda: False)
    monkeypatch.setattr(s,'resolve_l3_confirmation_token',lambda *a,**kw:'token')
    monkeypatch.setattr(main,'_ensure_l3_confirmation',Mock())
    monkeypatch.setattr(s.service_layer,'assert_pair_stop_context',Mock())
    monkeypatch.setattr(main,'broker_get_quotes',lambda *a: [SimpleNamespace(symbol=symbol,last_done=12,timestamp=datetime.now(timezone.utc))])
    submit = Mock(return_value=SimpleNamespace(order_id='st'))
    if outcome == 'lost': submit.side_effect = TimeoutError('reply lost')
    if outcome == 'blocked': submit.side_effect = s.service_layer.PairStopNotSubmitted('kill_switch')
    cancel = Mock()
    monkeypatch.setattr(s.service_layer,'submit_pair_stop',submit)
    monkeypatch.setattr(s.service_layer,'cancel_order',cancel)
    token = worker_session.set((SCOPE,Event()))
    def run(*,closing=False,stop=None):
        return s.sync_stop(svc,j,SCOPE,pair,symbol,closing=closing,stop=stop,root=tmp_path)
    try:
        run(); opts['broker_stop_enabled']=True; run(); submit.assert_not_called()
        session['in_session']=True
        why = run(); assert submit.call_count == 1, why
        kw=submit.call_args.kwargs
        assert (kw['symbol'],kw['qty'],kw['owner'],kw['account'],kw['trigger']) == (symbol,10,'alice','a',Decimal('9.88'))
        j = PairJournal(j.path)
        stop=j.inventory(SCOPE)['semi']['stop']
        if outcome == 'blocked':
            assert stop['stop_state']=='not_submitted' and stop['done']
            assert managed_positions(pair,snapshot,j.inventory(SCOPE),purpose='sell',sell_symbol=symbol)[0]['quantity']==10
            return
        assert not stop['done'] and stop['stop_state']!='working'
        run(); run(closing=True,stop=stop); cancel.assert_not_called(); assert submit.call_count==1
        order=stop_report(remark='mt-'+kw['key'],trigger_price=str(kw['trigger']))
        snapshot.update(open_orders=[order],positions={symbol:balance(15,5)})
        j.reconcile(SCOPE,[order],lambda _:None)
        stop=j.inventory(SCOPE)['semi']['stop']; assert stop['stop_state']=='working'
        run(closing=True,stop=stop); run(closing=True,stop=stop)
        cancel.assert_called_once_with(broker.tctx,'st'); assert submit.call_count==1
    finally:
        worker_session.reset(token)


def test_native_stop_checks_context_before_submission_and_uses_rth_only(monkeypatch):
    from decimal import Decimal
    from unittest.mock import Mock
    from longbridge.openapi import OrderType, OrderSide, TimeInForceType, OutsideRTH
    from api.brokers import service_layer as sl
    ctx=SimpleNamespace(submit_order=Mock(return_value=SimpleNamespace(order_id='st')))
    monkeypatch.setitem(sl._CONTEXT_TRADE_IDENTITIES,id(ctx),CONTEXT)
    guard=Mock(return_value=('test',None))
    monkeypatch.setattr(sl,'guard_before_submit_order',guard)
    for name in ('_begin_order_mutation','_invalidate_orders_after_mutation','record_submit_result'):
        monkeypatch.setattr(sl,name,Mock())
    kw=dict(symbol=PAIR.long_symbol,qty=2,trigger=Decimal('7.95'),owner='alice',key='abc')
    with pytest.raises(sl.PairStopNotSubmitted): sl.submit_pair_stop(ctx,account='wrong',**kw)
    guard.assert_not_called(); ctx.submit_order.assert_not_called()
    assert sl.submit_pair_stop(ctx,account='a',**kw).order_id=='st'
    ctx.submit_order.assert_called_once_with(symbol=PAIR.long_symbol,order_type=OrderType.MIT,side=OrderSide.Sell,
        submitted_quantity=Decimal(2),time_in_force=TimeInForceType.GoodTilCanceled,
        trigger_price=Decimal('7.95'),outside_rth=OutsideRTH.RTHOnly,remark='mt-abc')


@pytest.mark.parametrize('stage',['today_orders','history_orders','positions'])
def test_inventory_unavailable_exposes_safe_failure_stage(tmp_path,stage):
    from api.etf_pair_recovery import broker_snapshot, BrokerInventoryUnavailable
    from api.factor_lab_live_runtime import BrokerInventoryQueryError
    journal=PairJournal(tmp_path/'diagnostics.db')
    failure=BrokerInventoryQueryError(stage,RuntimeError('private provider detail'))
    broker=SimpleNamespace(inventory=lambda: (_ for _ in ()).throw(failure))
    with pytest.raises(BrokerInventoryUnavailable) as error:
        broker_snapshot(journal,SCOPE,'us',broker=broker)
    assert error.value.recovery['inventory_stage']==stage
    assert error.value.recovery['inventory_error_code']=='RuntimeError'
    assert error.value.recovery['last_inventory_ok'] is None
    assert 'private provider detail' not in repr(error.value.recovery)
