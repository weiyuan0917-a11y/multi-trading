"""Read-only market event calendars. All instant comparisons are UTC; date-only reports stay ranges."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import os
import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag

UTC = timezone.utc
NY = ZoneInfo('America/New_York')
DAY = timedelta(days=1)
NAMES = {'jobs': '美国就业报告：非农就业、失业率', 'cpi': '美国消费者价格指数（CPI）',
         'gdp': '美国国内生产总值（GDP）', 'pce': '美国个人收入与支出（含核心 PCE）',
         'fomc': '美联储利率决议', 'press': '美联储主席新闻发布会'}
DEFAULT_SYMBOLS = 'AAPL,MSFT,NVDA,AMZN,GOOGL,META,TSLA,AVGO,AMD,ORCL,TSM,JPM,WMT,NFLX,CRM,COST,MU,ADBE'
MONTHS = 'january february march april may june july august september october november december'.split()


MARKET_ZONES = {'US': NY, **{m: ZoneInfo(z) for m, z in {
    'HK': 'Asia/Hong_Kong', 'CN': 'Asia/Shanghai', 'SG': 'Asia/Singapore', 'JP': 'Asia/Tokyo',
    'UK': 'Europe/London', 'DE': 'Europe/Berlin', 'AU': 'Australia/Sydney',
}.items()}}
GLOBAL_FEATURED = {'700.HK', '9988.HK', '3690.HK', '1810.HK', '600519.SH', '300750.SZ', 'D05.SG', '7203.JP', 'SAP.DE'}


def symbols():
    return {s.strip().upper().removesuffix('.US') for s in os.getenv('CALENDAR_EARNINGS_SYMBOLS', DEFAULT_SYMBOLS).split(',') if s.strip()}


@dataclass(frozen=True)
class Event:
    key: str
    title: str
    day: str  # exchange date, never a UTC date used as local midnight
    start: datetime
    end: datetime
    precision: str
    source: str
    url: str
    market: str = "US"

    def wire(self):
        symbol = self.key.removeprefix('earn:') if self.key.startswith('earn:') else None
        if symbol and self.market == 'US':
            symbol += '.US'
        featured = not symbol or (self.market == 'US' and self.key[5:] in symbols()) or symbol in GLOBAL_FEATURED
        return {**asdict(self), 'symbol': symbol, 'featured': featured, 'start': self.start.isoformat(), 'end': self.end.isoformat(), 'id': f'{self.key}:{self.day}'}


def instant(key, when, source, url):
    if when.tzinfo is None:
        raise ValueError('timezone missing')
    return Event(key, NAMES[key], str(when.astimezone(NY).date()), when.astimezone(UTC), when.astimezone(UTC), 'exact', source, url)


def uncertain(key, title, day, precision, source, url, market="US"):
    zone = MARKET_ZONES[market]
    # Bounds only for window intersection; neither endpoint is a release time.
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    end = datetime.combine(day + DAY, time.min, zone).astimezone(UTC)
    if market == "US" and precision in ('before','after'):
        from api.services.qqq_daily_research_calendar import session_bounds
        bounds = session_bounds(day)
        if bounds and precision == 'before': end = bounds[0].astimezone(UTC)
        elif bounds: start = bounds[1].astimezone(UTC)
        else: precision = 'day'
    return Event(key, title, str(day), start, end, precision, source, url, market)


def get(url):
    res = requests.get(url, headers={'User-Agent': 'MultiTrading-Calendar/1.0', 'Accept': 'application/json,text/html,*/*'}, timeout=(3, 7))
    res.raise_for_status()
    return res


def months(a, b):
    return sorted({(a.year, a.month), (b.year, b.month)})


def nyfed(a, b):
    events = []
    for year, month in months(a, b):
        url = f'https://www.newyorkfed.org/research/calendars/i-{MONTHS[month-1][:3]}{year%100:02d}.html'
        soup = BeautifulSoup(get(url).content, 'html.parser')
        links = soup.select('td .ts-accordion-content a')
        if not links or not any(x in soup.get_text(' ', strip=True).lower() for x in [MONTHS[month-1]]):
            raise ValueError('unexpected NY Fed calendar')
        for link in links:
            name = link.get_text(' ', strip=True).lower()
            key = ('jobs' if name == 'employment situation' else 'cpi' if name == 'consumer price index' else
                   'gdp' if name.startswith('gross domestic product') else 'pce' if name.startswith('personal income and') else None)
            if not key:
                continue
            day = int(next(link.find_parent('td').stripped_strings))
            # Stop at the next link; never borrow the following release time.
            texts = []
            for sib in link.next_siblings:
                if isinstance(sib, Tag) and sib.name == 'a': break
                texts.append(sib.get_text() if isinstance(sib, Tag) else str(sib))
            clock = re.search(r'\((\d{2}):(\d{2})\)', ''.join(texts))
            if not clock: raise ValueError('NY Fed release has no recognized time')
            events.append(instant(key, datetime(year, month, day, *map(int, clock.groups()), tzinfo=NY), '纽约联储', url))
    return events


def bea(a, b):
    data = get('https://apps.bea.gov/API/signup/release_dates.json').json()
    events = []
    for name, key in [('Gross Domestic Product','gdp'), ('Personal Income and Outlays','pce')]:
        dates = [datetime.fromisoformat(v) for v in data[name]['release_dates']]
        if not dates or max(dates).astimezone(NY).date() < b: raise ValueError('outdated BEA schedule')
        events += [instant(key, v, '美国经济分析局（BEA）', 'https://www.bea.gov/news/schedule') for v in dates if a <= v.astimezone(NY).date() <= b]
    return events


def fed(a, b):
    events = []
    for year, month in months(a, b):
        url = f'https://www.federalreserve.gov/newsevents/{year}-{MONTHS[month-1]}.htm'
        soup = BeautifulSoup(get(url).content, 'html.parser')
        rows = soup.select('div.panel-body > div.row')
        if not rows or f'{MONTHS[month-1]} {year}' not in soup.get_text(' ', strip=True).lower(): raise ValueError('unexpected Fed calendar')
        for row in rows:
            cells = row.find_all('div', recursive=False)
            if len(cells) != 3: continue
            label = cells[1].find('p')
            key = {'FOMC Meeting':'fomc','FOMC Press Conference':'press'}.get(label.get_text(' ',strip=True) if label else '')
            if not key: continue
            day = int(cells[2].get_text(strip=True))
            clock = cells[0].get_text(strip=True).replace('.','').upper()
            d = date(year, month, day)
            if re.fullmatch(r'\d{1,2}:\d{2}\s*[AP]M',clock):
                t = datetime.strptime(clock.replace(' ',''),'%I:%M%p').time()
                events.append(instant(key, datetime.combine(d, t, NY), '美联储', url))
            else: events.append(uncertain(key, NAMES[key], d, 'day', '美联储', url))
    return events


def nasdaq(a, b):
    events = []
    while a <= b:
        data = get(f'https://api.nasdaq.com/api/calendar/earnings?date={a}').json()
        if data['status']['rCode'] != 200 or 'rows' not in data['data']: raise ValueError('invalid Nasdaq calendar')
        # Nasdaq explicitly uses null rows on no-report days.
        for item in data['data']['rows'] or []:
            sym = item['symbol'].upper()
            if not sym: continue
            session = {'time-after-hours':'after', 'time-pre-market':'before'}.get(item.get('time'),'day')
            events.append(uncertain('earn:'+sym, f'{item.get("name") or sym}（{sym}）财报', a, session, 'Nasdaq', 'https://www.nasdaq.com/market-activity/earnings'))
        a += DAY
    return events


def lb_rows(category, a, b, markets=("US",), language="en"):
    from longbridge.openapi import HttpClient
    from config.live_settings import live_settings
    from api.brokers.longbridge_endpoints import LONGBRIDGE_HTTP_URL
    creds = live_settings.get_longbridge_credentials()
    if not all(creds): raise RuntimeError('Longbridge credentials missing')
    client = HttpClient.from_apikey(*creds, http_url=LONGBRIDGE_HTTP_URL)
    def page(start, end, offset):
        params = {'types[]': category, 'markets[]':markets, 'date':str(start), 'date_end':str(end), 'count':100, 'offset':offset}
        data = client.request('GET', '/v1/quote/finance_calendar?'+urlencode(params, doseq=True), {'Accept-Language':language})
        return data.get('data',data)['list']
    # Single-day queries also avoid skipping date groups at the top-level cursor.
    while a <= b:
        offset = 0
        while True:
            groups = [g for g in page(a, a, offset) if g['date'].replace('.','-') == str(a)]
            if not groups and not offset: break
            if not groups: raise ValueError('incomplete calendar page')
            group = groups[0]; rows = group['infos']
            for row in rows:
                yield {**row, '_group_day': str(a)}
            offset += len(rows)
            total = int(group.get('count') or 0)
            if (total and offset >= total) or (not total and len(rows) < 100): break
            if not rows or offset >= 1500: raise ValueError('incomplete calendar page')
        a += DAY


def longbridge(category, a, b, *, international=False):
    markets = tuple(m for m in MARKET_ZONES if m != 'US') if international else ('US',)
    events = []
    # The upstream groups by display date (UTC+8); the worker supplies New York dates.
    for r in lb_rows(category, a - DAY, b + DAY, markets, 'zh-CN' if international else 'en'):
        market = str(r.get('market') or ('US' if not international else '')).upper()
        if market not in markets: continue
        zone = MARKET_ZONES[market]
        stamp = r.get('datetime')
        when = datetime.fromtimestamp(int(stamp), UTC) if str(stamp).isdigit() and int(stamp) > 0 else None
        ext = r.get('ext') or {}
        raw_day = str(ext.get('local_date') or r.get('date') or '').replace('.', '-')
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_day):
            day = date.fromisoformat(raw_day)
        elif when:
            day = when.astimezone(zone).date()
        else:
            day = date.fromisoformat(r['_group_day'])
        title = str(r.get('content') or '').strip()
        text = title.lower()
        session = str(r.get('date_type') or '')+' '+str(r.get('financial_market_time') or '')
        url = 'https://longbridge.com/calendar/'+category
        if category == 'report':
            symbol = str(r.get('symbol') or '').upper()
            if not symbol or re.search('conference call|earnings call|电话会|業績會|业绩会',text): continue
            if symbol.endswith('.HK') and symbol[:-3].isdigit():
                symbol = str(int(symbol[:-3])) + '.HK'
            sym = symbol.removesuffix('.US')
            precision = 'before' if re.search('盘前|盤前|pre.market|before',session,re.I) else 'after' if re.search('盘后|盤後|after',session,re.I) else 'day'
            events.append(uncertain('earn:'+sym, f'{r.get("counter_name") or sym}（{sym}）财报', day, precision, '长桥', url, market))
        elif international:
            if int(r.get('star') or 0) < 3 or not title: continue
            key = f"macro:{market}:{r.get('chart_uid') or title}:{day}"
            if when and re.fullmatch(r'\d{1,2}:\d{2}', str(r.get('date') or '')):
                events.append(Event(key, title, str(day), when, when, 'exact', '长桥', url, market))
            else:
                events.append(uncertain(key, title, day, 'day', '长桥', url, market))
        else:
            key = next((k for k, pat in [('cpi',r'consumer price index|\bcpi\b|消费者价格'),('jobs',r'non.?farm payroll|unemployment rate|非农|失业率'),('pce',r'pce price|pce deflator|核心pce'),('gdp',r'gross domestic product|\bgdp\b'),('fomc',r'fed interest rate decision|fomc rate decision|联邦基金利率决议'),('press',r'fomc press conference')] if re.search(pat,text,re.I)),None)
            if not key or re.search('forecast model|gdpnow|estimate by|预测模型|adp',text,re.I): continue
            # An aggregator alone cannot confirm an exact release minute.
            events.append(uncertain(key,NAMES[key],day,'day','长桥',url))
    return events


def amd_ir(a, b):
    """Issuer confirmation: extract the release sentence, never the subsequent call time."""
    from xml.etree import ElementTree
    from email.utils import parsedate_to_datetime
    from urllib.parse import urlsplit
    if 'AMD' not in symbols(): return []
    root = ElementTree.fromstring(get('https://ir.amd.com/news-events/press-releases/rss').content)
    if root.find('channel') is None: raise ValueError('unexpected issuer feed')
    for item in root.findall('channel/item'):
        if not re.search(r'^AMD to Report .*Financial Results', item.findtext('title',''), re.I): continue
        if parsedate_to_datetime(item.findtext('pubDate')).date() < a-timedelta(days=90): continue
        url = item.findtext('link',''); dest = urlsplit(url)
        if dest.scheme != 'https' or dest.netloc != 'ir.amd.com': continue
        page = BeautifulSoup(get(url).content,'html.parser').get_text(' ',strip=True)
        match = re.search(r'will report [^.]{0,130}?financial results on (?:\w+day,?\s+)?([A-Za-z]+)\.?\s+(\d{1,2}),\s+(\d{4}),?\s*(after (?:the )?market close|before (?:the )?market open)?', page, re.I)
        if not match: raise ValueError('issuer release wording changed')
        month = next(i for i,n in enumerate(MONTHS,1) if n.startswith(match[1].lower()))
        day = date(int(match[3]), month, int(match[2])); session = (match[4] or '').lower()
        if a <= day <= b:
            return [uncertain('earn:AMD','AMD 财报',day,'after' if session.startswith('after') else 'before' if session.startswith('before') else 'day','AMD 投资者关系',url)]
        return []
    return []
