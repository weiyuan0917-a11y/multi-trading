import pytest
from api.services import pair_constituents as c


def test_dated_index_table_only():
    names = ['Intel', 'Future Unmapped Name', *[f'other{i}' for i in range(8)]]
    rows = ''.join(f'<tr><td>{name}</td><td>5.20 %</td></tr>' for name in names)
    html = f'<p>Index data as of 09/30/2026.</p><h3>Index Top Ten Holdings</h3><table class="index-table"><tbody>{rows}</tbody></table>'
    day, members = c._disclosure(html)
    assert day == '2026-09-30' and members[0]['symbol'] == 'INTC.US' and members[1]['symbol'] is None
    for invalid in (html.replace('Index Top Ten Holdings', 'Daily Fund Holdings'), html.replace('09/30/2026', 'unknown')):
        with pytest.raises(ValueError): c._disclosure(invalid)


def test_performance_session_alignment_and_percentage_points():
    days = ['2026-09-24','2026-09-25','2026-09-28','2026-09-29','2026-09-30','2026-10-01']
    bars = [{'time': day, 'close': val} for day, val in zip(days, [80, 85, 90, 95, 100, 96])]
    out = c._performance(bars, days, days[-2], 8)
    assert out == pytest.approx(dict(return_1d=-4, return_5d=20, contribution_pp=-.32))
    assert c._performance(bars, days, days[0], 8)['contribution_pp'] is None
    assert c._performance(bars[:-2]+bars[-1:], days, days[-2], 8)['return_1d'] is None
    assert c._performance(bars[:-1], days, days[-2], 8)['return_5d'] is None


def test_unknown_pair_never_fetches(monkeypatch):
    monkeypatch.setattr(c.requests, 'get', lambda *args, **kw: pytest.fail('unexpected fetch'))
    r = c.fetch_constituents(c.PairResearchRequest(market='us', long_symbol='SPY', short_symbol='SOXS'))
    assert r['status'] == 'unsupported'


def test_filing_missing_and_unsafe_url():
    assert c._filing([]) is None
    f = c._filing([dict(title='8-K', publish_at='2026-11-20T20:00:00Z', file_urls=['javascript:example'])]); assert f == {'title':'8-K','date':'2026-11-20','url':None}
