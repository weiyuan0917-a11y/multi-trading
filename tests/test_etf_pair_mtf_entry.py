from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from threading import RLock
from unittest.mock import Mock

import pytest

from api import auto_trader as worker
from api.etf_pair_shadow import (
    begin_entry_dispatch,
    claim_entry,
    entry_claim_status,
    finish_entry_claim,
)
from api.etf_pair_trading import MTF_ENTRY, PairConfig, PairTradingController


AT = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)
PAIR = PairConfig('p', 'us', 'SOXL.US', 'SOXS.US', entry_strategy=MTF_ENTRY)


def quote(at):
    return dict(last=100, bid=100, ask=100.01, timestamp=at.isoformat())


def candidate(at=AT, side='long', long_symbol='SOXL.US', short_symbol='SOXS.US'):
    return dict(status='triggered', rule=MTF_ENTRY, entry_end=at.isoformat(), direction=side,
                symbol=long_symbol if side == 'long' else short_symbol)


def evaluate(sample, pair=PAIR, at=AT, ctrl=None, **kwargs):
    return (ctrl or PairTradingController()).evaluate(pair, now=at, long_quote=quote(at), short_quote=quote(at), mtf_sample=sample, **kwargs)


@pytest.mark.parametrize('side', ['long', 'short'])
def test_breakout_replaces_score_gate_only_when_selected(side):
    assert evaluate(candidate(side=side)).action == 'open_' + side
    assert evaluate(candidate(side=side), replace(PAIR, entry_strategy='score_lead')).action == 'hold'
    assert evaluate({'status': 'no_breakout'}, score_long=1).reason == 'mtf_no_entry'


def test_ineligible_samples_and_common_guards():
    assert evaluate({}).action == 'hold'
    assert evaluate(candidate(AT - timedelta(minutes=5))).reason == 'mtf_stale'
    assert evaluate(dict(candidate(), symbol='TSLL.US')).reason == 'mtf_stale'
    assert evaluate(candidate(), replace(PAIR, long_symbol='TSLL.US')).reason == 'mtf_unsupported'
    assert evaluate(candidate(), replace(PAIR, session_start='10:05')).reason == 'before_session_start'
    assert evaluate(candidate(), held_side='long', entry_price=100, current_price=90).reason == 'hard_stop'


def test_tqqq_sqqq_pair_is_supported_by_the_same_entry_rule():
    for long_symbol, short_symbol in [('TQQQ.US', 'SQQQ.US'), ('TQQQ', 'SQQQ')]:
        pair = replace(PAIR, long_symbol=long_symbol, short_symbol=short_symbol)
        decision = evaluate(candidate(long_symbol=pair.long_symbol, short_symbol=pair.short_symbol), pair)
        assert (decision.action, decision.target_symbol) == ('open_long', long_symbol)


def test_soxl_soxs_pair_accepts_symbols_without_us_suffix():
    pair = replace(PAIR, long_symbol='SOXL', short_symbol='SOXS')
    decision = evaluate(candidate(long_symbol=pair.long_symbol, short_symbol=pair.short_symbol), pair)
    assert (decision.action, decision.target_symbol) == ('open_long', 'SOXL')


def test_only_consecutive_confirmed_bars_in_one_direction_count():
    ctrl = PairTradingController()
    pair = replace(PAIR, confirmation_bars=2)
    for minutes, side, expected in [(0,'long',1), (0,'long',1), (10,'long',1), (15,'short',1), (20,'short',2)]:
        at = AT + timedelta(minutes=minutes)
        d = evaluate(candidate(at, side), pair, at, ctrl)
        assert d.guards['confirmation']['bars'] == expected
        assert d.action == ('open_short' if expected == 2 else 'hold')


def test_reservation_is_durable_and_paper_is_isolated(tmp_path):
    args = (tmp_path,'route','p',AT.isoformat())
    assert claim_entry(*args, True)
    assert not claim_entry(*args, True)
    assert claim_entry(*args, False)
    assert not claim_entry(*args, False)


def test_definite_no_submit_allows_one_delayed_retry(tmp_path):
    args = (tmp_path, 'route', 'p', AT.isoformat(), False)
    now = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)

    assert claim_entry(*args, now=now)
    assert begin_entry_dispatch(*args, now=now)
    result = finish_entry_claim(*args, 'not_submitted', now=now)
    assert result == {'status': 'retryable_failure', 'attempt_count': 1}
    assert not claim_entry(*args, now=now + timedelta(seconds=14))

    retry_at = now + timedelta(seconds=15)
    assert claim_entry(*args, now=retry_at)
    assert entry_claim_status(*args) == {'status': 'reserved', 'attempt_count': 2}
    assert begin_entry_dispatch(*args, now=retry_at)
    result = finish_entry_claim(*args, 'not_submitted', now=retry_at)
    assert result == {'status': 'failed', 'attempt_count': 2}
    assert not claim_entry(*args, now=retry_at + timedelta(minutes=1))


def test_unknown_submission_outcome_remains_deduplicated(tmp_path):
    args = (tmp_path, 'route', 'p', AT.isoformat(), False)
    now = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)

    assert claim_entry(*args, now=now)
    assert begin_entry_dispatch(*args, now=now)
    assert finish_entry_claim(*args, 'unknown', now=now)['status'] == 'submission_unknown'
    assert not claim_entry(*args, now=now + timedelta(days=1))


def test_expired_reservation_before_dispatch_can_be_reclaimed(tmp_path):
    args = (tmp_path, 'route', 'p', AT.isoformat(), False)
    now = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)

    assert claim_entry(*args, now=now)
    assert not claim_entry(*args, now=now + timedelta(seconds=29))
    assert claim_entry(*args, now=now + timedelta(seconds=30))
    assert entry_claim_status(*args) == {'status': 'reserved', 'attempt_count': 1}
    assert begin_entry_dispatch(*args, now=now + timedelta(seconds=30))
    assert finish_entry_claim(*args, 'unknown', now=now + timedelta(seconds=30))['status'] == 'submission_unknown'
    assert not claim_entry(*args, now=now + timedelta(days=1))


def test_legacy_claim_rows_migrate_as_consumed(tmp_path):
    args = (tmp_path, 'route', 'p', AT.isoformat(), False)
    db_path = tmp_path / 'mtf_entry_claims.sqlite3'
    with sqlite3.connect(db_path) as db:
        db.execute(
            'CREATE TABLE claims ('
            'source TEXT, pair_id TEXT, rule TEXT, bar_end TEXT, paper INTEGER, '
            'PRIMARY KEY(source,pair_id,rule,bar_end,paper))'
        )
        db.execute('INSERT INTO claims VALUES (?,?,?,?,?)', ('route', 'p', MTF_ENTRY, AT.isoformat(), 0))

    assert not claim_entry(*args)
    assert entry_claim_status(*args) == {'status': 'consumed', 'attempt_count': 1}


def test_scan_audit_persists_when_legacy_signal_store_is_read_only(tmp_path):
    path = tmp_path / 'owner' / 'scan_audit.json'
    service = worker.AutoTraderService(
        fetch_bars=lambda *_: [],
        quote_last=lambda *_: None,
        send_feishu=lambda *_: True,
        execute_trade=lambda *_args, **_kwargs: {'success': True},
        get_positions=lambda: {},
        get_account=lambda: {},
        signal_store_writable=False,
        scan_audit_context=lambda: {
            'path': str(path),
            'account_context': {'owner_id': 'owner', 'account_id': 'account', 'broker_provider': 'longbridge'},
        },
    )

    service._persist_scan_audit({
        'scan_time': '2026-11-24T15:00:00+00:00',
        'scan_round_market': 'us',
        'decision_log': [{'pair_id': 'p', 'reason': 'mtf_claim_unavailable'}],
    })

    persisted = json.loads(path.read_text(encoding='utf-8'))
    assert persisted['owner_id'] == 'owner'
    assert persisted['account_id'] == 'account'
    assert persisted['scans'][-1]['decision_log'][0]['reason'] == 'mtf_claim_unavailable'


def test_pair_auto_mode_routes_to_live_executor_only_with_auto_execute_enabled():
    service = Mock(spec=worker.AutoTraderService)
    service._create_and_execute_signal.return_value = {'status': 'submitted', 'signal_id': 'live-1'}

    signal, event = worker.AutoTraderService._pair_create_signal(
        service, 'buy', 'SOXS.US', {'strategy': MTF_ENTRY}, 1,
        {'auto_sell_enabled': True}, 'mtf_breakout', {}, True, False,
    )

    assert signal['status'] == 'submitted'
    assert event['result'] == 'submitted'
    service._create_and_execute_signal.assert_called_once()


def test_pair_auto_mode_keeps_exit_manual_when_auto_sell_is_disabled():
    service = Mock(spec=worker.AutoTraderService)
    service._create_pending_signal.return_value = {'status': 'pending', 'signal_id': 'pending-1'}

    signal, _event = worker.AutoTraderService._pair_create_signal(
        service, 'sell', 'SOXS.US', {'strategy': MTF_ENTRY}, 1,
        {'auto_sell_enabled': False}, 'risk_exit', {}, True, False,
    )

    assert signal['status'] == 'pending'
    service._create_and_execute_signal.assert_not_called()


@pytest.mark.parametrize('mode', ['paper','manual','shadow','small_auto'])
@pytest.mark.parametrize('long_symbol,short_symbol', [('SOXL.US','SOXS.US'),('TQQQ.US','SQQQ.US')])
def test_scanner_routes_rule_through_existing_execution_modes_and_deduplicates(tmp_path, monkeypatch, mode, long_symbol, short_symbol):
    svc = Mock(spec=worker.AutoTraderService)
    svc._positions_confirmed.return_value = True, '', {'positions': []}
    svc._simulated_positions = []
    svc._quote_last = Mock(return_value=quote(AT))
    svc._pair_position_snapshot.return_value = {}
    svc._pair_trading_controller = PairTradingController()
    svc._pair_shadow = Mock(); svc._pair_shadow.sample.return_value = candidate(long_symbol=long_symbol, short_symbol=short_symbol)
    svc._pair_bar_store = Mock(directory=tmp_path); svc._pair_bar_store.source.return_value = 'route'
    svc._safe_float = worker.AutoTraderService._safe_float
    svc._lock = RLock(); svc._last_scan_summary_by_market = {}
    svc._consecutive_no_signal_rounds = svc._daily_trade_count = 0
    svc._ml_passes_for_buy.return_value = True, {}
    svc._can_open_symbol_now_verbose.return_value = True, '', {}
    svc._check_portfolio_risk_budget.return_value = True, ''
    svc._resolve_buy_quantity.return_value = 2
    svc._signal_store_writable = False
    svc._pair_create_signal.return_value = None, {}
    clock = Mock(wraps=datetime); clock.now.return_value = AT; monkeypatch.setattr(worker, 'datetime', clock)
    cfg = {'kline':'1h','pair_mode_allow_auto_execute':True,'pair_trading':{'enabled':True, 'entry_strategy':MTF_ENTRY,'execution_mode':mode,
           'pairs':{'p':{'long_symbol':long_symbol,'short_symbol':short_symbol}}}}
    def scan():
        return worker.AutoTraderService._run_pair_trading_scan_once(
            svc, cfg, 0, 'us', 1, {'us': 1}, False, mode == 'small_auto', False
        )['decision_log'][0]
    d = scan()
    assert d.get('reason') == 'mtf_breakout', d
    assert d['entry_strategy'] == MTF_ENTRY
    assert d['exit_strategy'] == 'risk_or_reversal'
    assert d['mtf_entry']['symbol'] == long_symbol and 'score_details' not in d
    svc._pair_leg_signal.assert_not_called()
    assert svc._pair_shadow.sample.call_args.kwargs == {
        'market': 'us', 'long_symbol': long_symbol, 'short_symbol': short_symbol,
    }
    if mode == 'shadow':
        svc._pair_create_signal.assert_not_called()
        assert d['result'] == 'shadow_only'
    else:
        args = svc._pair_create_signal.call_args.args
        assert args[:2] == ('buy',long_symbol) and args[-2:] == (mode == 'small_auto', mode=='paper')
        assert args[2]['strategy'] == MTF_ENTRY
        assert scan()['reason'] == 'mtf_already_used'
        assert svc._pair_create_signal.call_count == 1
        assert entry_claim_status(tmp_path, 'route', 'p', AT.isoformat(), mode == 'paper')['status'] == 'submission_unknown'


def test_scanner_releases_only_definitive_no_submit_claims(tmp_path, monkeypatch):
    svc = Mock(spec=worker.AutoTraderService)
    svc._positions_confirmed.return_value = True, '', {'positions': []}
    svc._simulated_positions = []
    svc._quote_last = Mock(return_value=quote(AT))
    svc._pair_position_snapshot.return_value = {}
    svc._pair_trading_controller = PairTradingController()
    svc._pair_shadow = Mock()
    svc._pair_shadow.sample.return_value = candidate()
    svc._pair_bar_store = Mock(directory=tmp_path)
    svc._pair_bar_store.source.return_value = 'route'
    svc._safe_float = worker.AutoTraderService._safe_float
    svc._lock = RLock()
    svc._last_scan_summary_by_market = {}
    svc._consecutive_no_signal_rounds = svc._daily_trade_count = 0
    svc._ml_passes_for_buy.return_value = True, {}
    svc._can_open_symbol_now_verbose.return_value = True, '', {}
    svc._check_portfolio_risk_budget.return_value = True, ''
    svc._resolve_buy_quantity.return_value = 2
    svc._signal_store_writable = False
    svc._pair_create_signal.return_value = (
        {'status': 'failed', 'submission_outcome': 'not_submitted', 'signal_id': 'failed-1'},
        {'result': 'failed', 'submission_outcome': 'not_submitted', 'error': 'risk_blocked:cash_limit'},
    )
    clock = Mock(wraps=datetime)
    clock.now.return_value = AT
    monkeypatch.setattr(worker, 'datetime', clock)
    cfg = {
        'kline': '5m',
        'pair_mode_allow_auto_execute': True,
        'pair_trading': {
            'enabled': True,
            'entry_strategy': MTF_ENTRY,
            'execution_mode': 'small_auto',
            'pairs': {'p': {'long_symbol': 'SOXL.US', 'short_symbol': 'SOXS.US'}},
        },
    }

    def scan():
        return worker.AutoTraderService._run_pair_trading_scan_once(
            svc, cfg, 0, 'us', 1, {'us': 1}, False, True, False
        )['decision_log'][0]

    first = scan()
    assert first['mtf_entry_claim'] == {'status': 'retryable_failure', 'attempt_count': 1, 'submission_outcome': 'not_submitted'}
    assert first['error'] == 'risk_blocked:cash_limit'
    assert entry_claim_status(tmp_path, 'route', 'p', AT.isoformat(), False)['status'] == 'retryable_failure'

    second = scan()
    assert second['reason'] == 'mtf_retry_backoff'
    assert svc._pair_create_signal.call_count == 1
