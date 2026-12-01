from unittest.mock import Mock

import pytest

from api.services import pair_market_reference as ref


@pytest.mark.parametrize('long,short,target,proxy', [
    ('SOXL', 'SOXS', 'ICESEMIT', 'SOXX.US'), ('SQQQ', 'TQQQ', 'NDX', 'QQQ.US'),
    ('UPRO', 'SPXU', 'SPX', 'SPY.US'), ('DIA', 'DOG', 'DJI', 'DIA.US'),
])
def test_benchmark_and_proxy_are_distinct(long, short, target, proxy, monkeypatch):
    monkeypatch.delenv('POLYGON_API_KEY', raising=False)
    data = ref.pair_reference('us', f'{long}.US', f'{short}.US')
    assert (data['kind'], data['index_symbol'], data['quote_symbol'], data['index_feed']) == ('index', target, proxy, False)


def test_stock_and_unknown_pairs():
    assert ref.pair_reference('us', ' tslq.us ', 'tsll.us')['quote_symbol'] == 'TSLA.US'
    for m, a, b in [('us', 'TSLL.US', 'SOXS.US'), ('hk', '7200.HK', '7500.HK'), ('us','SOXL.US','')]:
        assert ref.pair_reference(m,a,b) == {'kind':'unmapped'}


def test_index_candles(monkeypatch):
    monkeypatch.setenv('POLYGON_API_KEY', 'test-only')
    response = Mock()
    rows = [dict(t=1795528800000+d, o=10, h=12, l=9, c=11) for d in (900000,0)]
    response.json.return_value = {'ticker':'I:ICESEMIT','status':'DELAYED','results':rows}
    get = Mock(return_value=response)
    monkeypatch.setattr(ref.requests, 'get', get)
    bars = ref.index_chart('ICESEMIT','15m')['items']
    assert len(bars) == 2 and bars[0]['date'] < bars[1]['date'] and bars[1]['close'] == 11
    assert '/I:ICESEMIT/range/15/minute/' in get.call_args.args[0]
    response.json.return_value['ticker'] = 'I:SOX'
    assert not ref.index_chart('ICESEMIT','15m')['items']
    monkeypatch.delenv('POLYGON_API_KEY')
    get.reset_mock()
    assert not ref.index_chart('ICESEMIT','15m')['items']
    get.assert_not_called()
