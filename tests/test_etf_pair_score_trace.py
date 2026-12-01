from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from api import auto_trader as module


@pytest.mark.parametrize('signal,raw_return', [(False, 4), (True, 4), (True, 100)])
def test_strategy_components_and_leg_score_agree(monkeypatch, signal, raw_return):
    service = object.__new__(module.AutoTraderService)
    service._lock = RLock()
    service._config = {}
    service._fetch_bars_for_scan = Mock(return_value=[object()])
    service._estimate_cost_pct = Mock(return_value=1.5)
    monkeypatch.setattr(module, 'get_strategy', lambda *a: lambda: None)
    result = SimpleNamespace(strategy_name='test', total_return_pct=raw_return, max_drawdown_pct=8, sharpe_ratio=1,
                             total_trades=4, win_rate_pct=50)
    monkeypatch.setattr(module, 'BacktestEngine', lambda **kw: SimpleNamespace(run=lambda: result))
    entry = SimpleNamespace(should_enter=signal, metadata={})
    service._entry_pipeline_for_symbol = lambda *args: (SimpleNamespace(evaluate_entry=lambda ctx: entry), {})
    cfg = dict(strategies=['test'], backtest_days=90, signal_bars_days=20, kline='1d')
    row, score, _, error = service._pair_leg_signal('TEST.US', cfg)
    assert error is None
    trace = row['pair_score_detail']
    assert trace['score_components'] == dict(net_return=raw_return-1.5, drawdown=-4, sharpe=5)
    raw = sum(trace['score_components'].values())
    assert raw == trace['composite_score']
    base = 1/(1+pow(2.718281828, -raw/10))
    assert trace['base_score'] == base
    assert trace['entry_signal'] is signal
    assert trace['final_score'] == score == (max(base, .75) if signal else base)


@pytest.mark.parametrize('setting,expected', [(None, '1h'), ('5m', '5m'), ('1m', '1m'), ('unknown', '1h')])
def test_pair_scan_uses_selected_period_on_both_legs_and_in_trace(setting, expected):
    service = Mock(spec=module.AutoTraderService)
    service._positions_confirmed.return_value = (True, '', {})
    service._quote_last = Mock(return_value={})
    service._pair_position_snapshot.return_value = {}
    service._pair_leg_signal.return_value = ({}, .6, None, None)
    service._pair_trading_controller = Mock()
    service._pair_trading_controller.evaluate.return_value = SimpleNamespace(
        to_dict=lambda: {'pair_id': 'p'}, action='hold')
    service._lock = RLock()
    service._consecutive_no_signal_rounds = 0
    service._daily_trade_count = 0
    service._last_scan_summary_by_market = {}
    pair_cfg = {'enabled': True, 'pairs': {'p': {'long_symbol': 'SOXL.US', 'short_symbol': 'SOXS.US'}}}
    if setting is not None:
        pair_cfg['strategy_kline'] = setting
    cfg = {'kline': '1h', 'pair_trading': pair_cfg}
    summary = module.AutoTraderService._run_pair_trading_scan_once(service, cfg, 0, 'us', 1, {'us': 1}, True, False, True)
    assert [(args[0], args[1]['kline']) for args, _ in service._pair_leg_signal.call_args_list] == [
        ('SOXL.US', expected), ('SOXS.US', expected)]
    assert 'score_details' in summary['decision_log'][0], summary['decision_log']
    assert summary['decision_log'][0]['score_details']['kline'] == expected
    assert cfg['kline'] == '1h'
