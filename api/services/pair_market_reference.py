"""Read-only benchmark information for the ETF pair chart. Never used by the worker."""
import os
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

import requests

from api.services.pair_major_events import event_scope

# The ETF is a labelled chart fallback, not another leg or index points.
INDEX_CHARTS = {
    'semiconductor': ('ICESEMIT', 'SOXX.US'),
    'nasdaq100': ('NDX', 'QQQ.US'),
    'sp500': ('SPX', 'SPY.US'),
    'dow30': ('DJI', 'DIA.US'),
}
PERIODS = {'1m': (1, 'minute', 7), '5m': (5, 'minute', 7),
           '15m': (15, 'minute', 15), '1d': (1, 'day', 180)}


def pair_reference(market, long_symbol, short_symbol):
    scope = event_scope(market, long_symbol.strip().upper(), short_symbol.strip().upper())
    if stock := scope.get('underlying'):
        return {'target': scope['target'], 'quote_symbol': stock, 'kind': 'stock'}
    if index := INDEX_CHARTS.get(scope['family']):
        ticker, proxy = index
        return {'target': scope['target'], 'index_symbol': ticker, 'quote_symbol': proxy,
                'kind': 'index', 'index_feed': bool(os.getenv('POLYGON_API_KEY', '').strip())}
    return {'kind': 'unmapped'}


def index_chart(symbol, period):
    if symbol not in {s for s, _ in INDEX_CHARTS.values()} or period not in PERIODS:
        raise ValueError('unsupported_pair_index_chart')
    result = {'symbol': symbol, 'period': period, 'items': []}
    token = os.getenv('POLYGON_API_KEY', '').strip()
    if not token:
        return result
    mult, span, days = PERIODS[period]
    ny = ZoneInfo('America/New_York')
    end = datetime.now(ny).date()
    url = f'https://api.polygon.io/v2/aggs/ticker/I:{symbol}/range/{mult}/{span}/{end-timedelta(days=days)}/{end}'
    try:
        response = requests.get(url, headers={'Authorization': 'Bearer ' + token},
                                params={'sort': 'desc', 'limit': 5000}, timeout=(2, 4))
        response.raise_for_status()
        payload = response.json()
        if payload.get('ticker') != f'I:{symbol}' or payload.get('status') not in ('OK', 'DELAYED'):
            return result
        for row in payload.get('results') or []:
            instant = datetime.fromtimestamp(row['t'] / 1000, timezone.utc)
            prices = {name: float(row[key]) for key, name in [('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close')]}
            if all(isfinite(v) and v > 0 for v in prices.values()) and prices['low'] <= min(prices['open'], prices['close']) <= max(prices['open'], prices['close']) <= prices['high']:
                result['items'].append({'date': instant.astimezone(ny).date().isoformat() if span == 'day' else instant.isoformat(), **prices})
            if len(result['items']) == 80:
                break
        result['items'].sort(key=lambda bar: bar['date'])
    except (requests.RequestException, ValueError, OverflowError, OSError, AttributeError, TypeError, KeyError):
        return {**result, 'items': []}
    return result
