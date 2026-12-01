"""Read-only, issuer-sourced benchmark constituents. Never used by the order worker."""
import json
import math
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Literal

import pandas as pd
import requests
from bs4 import BeautifulSoup

from api.factor_lab_sessions import calendar_for, completed_session
from api.services.etf_pair_ai import PairResearchRequest, ResearchError, _cli, _symbol

SOURCE = 'https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs'
INDEX = 'NYSE Semiconductor Index'
PAIR = {'SOXL.US', 'SOXS.US'}
# Exact issuer display names only. Never guess a ticker for a new name.
TICKERS = {'intel': 'INTC', 'advanced micro devices': 'AMD', 'micron technology': 'MU', 'nvidia': 'NVDA',
           'broadcom limited': 'AVGO', 'broadcom': 'AVGO', 'marvell technology': 'MRVL',
           'applied material': 'AMAT', 'applied materials': 'AMAT', 'kla corporation': 'KLAC',
           'analog devices': 'ADI', 'lam research': 'LRCX'}
_CACHE = {}
_LOCKS = {k: threading.Lock() for k in ('latest', 'matched')}


def _disclosure(html):
    soup = BeautifulSoup(html, 'html.parser')
    texts = soup.find_all(string=re.compile(r'^Index data as of\s+', re.I))
    dates = {m[1] for t in texts if (m := re.search(r'Index data as of\s+(\d{2}/\d{2}/\d{4})\b', t, re.I))}
    headings = soup.find_all(['h2', 'h3', 'h4', 'h5'], string=re.compile(r'^Index Top Ten Holdings$', re.I))
    if len(dates) != 1 or not headings:
        raise ValueError('missing index disclosure')
    date = datetime.strptime(dates.pop(), '%m/%d/%Y').date().isoformat()
    table = headings[0].find_next('table')
    if table is None or 'index-table' not in table.get('class', []):
        raise ValueError('missing index table')
    members = []
    for row in table.select('tbody tr'):
        cells = row.find_all('td', recursive=False)
        if len(cells) != 2:
            raise ValueError('unexpected index row')
        name = cells[0].get_text(' ', strip=True)
        weight = re.fullmatch(r'(\d+(?:\.\d+)?)\s*%', cells[1].get_text(' ', strip=True))
        if not name or not weight or not 0 < float(weight[1]) <= 100:
            raise ValueError('invalid weight')
        ticker = TICKERS.get(name.casefold())
        members.append(dict(name=name, symbol=ticker+'.US' if ticker else None, weight_pct=float(weight[1])))
    if len(members) != 10 or len({m['name'] for m in members}) != 10 or sum(m['weight_pct'] for m in members) > 100.05:
        raise ValueError('unexpected top ten')
    return date, members


def _read(cli, *args):
    try:
        p = subprocess.run([cli, '--format', 'json', *args], stdin=subprocess.DEVNULL, capture_output=True,
                           encoding='utf-8', timeout=6, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        data = json.loads(p.stdout) if p.returncode == 0 else []
        return data if isinstance(data, list) else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def _performance(bars, sessions, weight_date, weight):
    close = {}
    for b in bars:
        if not isinstance(b, dict):
            continue
        try:
            value = float(b['close'])
            if value > 0 and math.isfinite(value):
                close[str(b['time'])[:10]] = value
        except (ValueError, TypeError, KeyError):
            continue
    def change(n):
        end, start = close.get(sessions[-1]), close.get(sessions[-1-n])
        return 100 * (end / start - 1) if end and start else None
    daily = change(1)
    return dict(return_1d=daily, return_5d=change(5), contribution_pp=(weight*daily/100
                if daily is not None and weight_date == sessions[-2] else None))


def _filing(items):
    for x in items:
        if not isinstance(x, dict) or not isinstance(x.get('title'), str) or not x['title'].strip():
            continue
        try:
            day = datetime.fromisoformat(x['publish_at'].replace('Z', '+00:00')).date().isoformat()
        except (KeyError, ValueError, AttributeError):
            continue
        urls = x.get('file_urls')
        url = next((u for u in urls if isinstance(u, str) and u.startswith('https://www.sec.gov/Archives/')), None) if isinstance(urls, list) else None
        return dict(title=x['title'], date=day, url=url)
    return None


def fetch_index_disclosure():
    try:
        resp = requests.get(SOURCE, timeout=(3, 7)); resp.raise_for_status()
        return _disclosure(resp.content)
    except (ValueError, requests.RequestException) as exc:
        raise ResearchError(502, '未能核实发行商披露的指数权重和日期，请稍后重试。') from exc


def fetch_constituents(body: PairResearchRequest, view: Literal['latest', 'matched'] = 'latest'):
    symbols = {_symbol(s, body.market) for s in (body.long_symbol, body.short_symbol)}
    if body.market != 'us' or symbols != PAIR:
        return dict(status='unsupported', message='此配对尚未核实共同跟踪指数，不展示其他指数的成分股。')
    # Same public data for either leg order. One fetch per view at a time.
    with _LOCKS[view]:
        cached = _CACHE.get(view)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        weight_date, members = fetch_index_disclosure()
        cal = calendar_for('us')
        latest = completed_session('us', datetime.now(timezone.utc))
        target = latest
        if view == 'matched':
            d = pd.Timestamp(weight_date)
            if not cal.is_session(d) or d >= latest:
                raise ResearchError(422, '该权重日期暂没有可匹配的下一完整交易日。')
            target = cal.next_session(d)
        if pd.Timestamp(weight_date) > target:
            raise ResearchError(422, '披露日期晚于可用行情日期，暂不展示。')
        end = cal.sessions.get_loc(target)
        sessions = [d.date().isoformat() for d in cal.sessions[end-5:end+1]]
        cli = _cli()
        def enrich(member):
            symbol = member['symbol']
            bars = _read(cli, 'kline', 'history', symbol, '--start', sessions[0], '--end', sessions[-1], '--period', 'day', '--adjust', 'forward') if symbol else []
            filing = _filing(_read(cli, 'filing', symbol, '--count', '1')) if symbol and view == 'latest' else None
            return dict(member, **_performance(bars, sessions, weight_date, member['weight_pct']), filing=filing)
        with ThreadPoolExecutor(max_workers=5) as pool:
            rows = list(pool.map(enrich, members))
        payload = dict(status='ready', index=INDEX, source=SOURCE, weight_date=weight_date, trade_date=sessions[-1],
                       previous_date=sessions[-2], weight_coverage=sum(m['weight_pct'] for m in members), rows=rows)
        _CACHE[view] = (time.monotonic() + (900 if all(r['return_1d'] is not None for r in rows) else 30), payload)
        return payload
