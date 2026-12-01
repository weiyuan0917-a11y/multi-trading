"""Forward-only observation ledger for the shared semiconductor event score (no trading I/O)."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from api.services.qqq_daily_research_calendar import NY, session_bounds, utc_now

INDEX = 'ICESEMIT'  # Direxion names this specific NYSE Semiconductor Index benchmark.
HORIZONS = (1, 3, 5)
STATES = ('single', 'aligned', 'mixed', 'none')
UTC = timezone.utc
LIMIT = 100


@contextmanager
def database():
    root = Path(os.environ.get('MULTITRADING_RUNTIME_DIR') or Path.home() / '.multi-trading') / 'pair-research'
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / 'event-review.sqlite3', timeout=4)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS samples (owner TEXT, fingerprint TEXT, generated TEXT NOT NULL, panel TEXT NOT NULL, PRIMARY KEY(owner,fingerprint))')
        db.execute('CREATE TABLE IF NOT EXISTS batches (owner TEXT, batch TEXT, PRIMARY KEY(owner,batch))')
        db.execute('CREATE INDEX IF NOT EXISTS by_owner_time ON samples(owner, generated)')
        db.execute('CREATE TABLE IF NOT EXISTS points (source TEXT, stamp TEXT, kind TEXT, value REAL NOT NULL, PRIMARY KEY(source,stamp,kind))')
        yield db


def save(owner, generated, panel):
    """The first completed assessment of a published evidence set wins, even on reclassification."""
    stamp = utc_now(datetime.fromisoformat(generated)).isoformat()
    if not panel.get('assessed'):
        return 'not_assessed'
    def fingerprint(items):
        urls = set()
        for item in items:
            u = urlsplit(item['url'])
            urls.add(urlunsplit((u.scheme, u.netloc.lower(), u.path.rstrip('/'), '', '')))
        identity = sorted(urls) or ['empty:' + stamp[:10]]
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()

    admitted = panel['events']
    batch = fingerprint(panel.get('inputs', admitted))
    key = fingerprint([e for e in admitted if e['direction'] != 'watch'] or admitted or panel.get('inputs', []))
    with database() as db:
        if not db.execute('INSERT OR IGNORE INTO batches VALUES (?,?)', (owner,batch)).rowcount:
            return 'duplicate'
        inserted = db.execute('INSERT OR IGNORE INTO samples VALUES (?,?,?,?)', (owner, key, stamp, json.dumps(panel, ensure_ascii=False))).rowcount
    return 'saved' if inserted else 'duplicate'


def window(generated):
    stamp = utc_now(datetime.fromisoformat(generated))
    minute = stamp.replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = stamp.astimezone(NY).date()
    closes = []
    for _ in range(30):
        bounds = session_bounds(day)
        if bounds and minute < bounds[1]:
            if not closes:
                entry = max(minute, bounds[0]).astimezone(UTC)
            closes.append(bounds[1].astimezone(UTC))
            if len(closes) == 5:
                return entry, {n: closes[n-1] for n in HORIZONS}
        day += timedelta(days=1)
    raise ValueError('incomplete_exchange_calendar')


def valid_point(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def polygon_point(key, token):
    stamp, kind = key
    # Require the exact minute for entry. For exit require the official daily bar for this session.
    instant = datetime.fromisoformat(stamp)
    ms = int(instant.timestamp()*1000)
    start, end, span = (str(ms), str(ms + 59999), 'minute') if kind == 'open' else (instant.date().isoformat(), instant.date().isoformat(), 'day')
    ticker = 'I:' + INDEX
    url = f'https://api.polygon.io/v2/aggs/ticker/{ticker}/range/1/{span}/{start}/{end}'
    try:
        resp = requests.get(url, headers={'Authorization': 'Bearer ' + token}, params={'limit': 2}, timeout=(2, 4))
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get('ticker') != ticker or data.get('status') not in ('OK', 'DELAYED'):
            return None
        rows = data.get('results') or []
        if len(rows) != 1: return None
        row = rows[0]
        t = row['t']
        if kind == 'open' and t != ms: return None
        if kind == 'close' and datetime.fromtimestamp(t / 1000, NY).date() != instant.astimezone(NY).date(): return None
        return valid_point(row['o' if kind == 'open' else 'c'])
    except (requests.RequestException, ValueError, OSError, OverflowError, KeyError, TypeError):
        return None


def csv_points(path, needed):
    found = {}
    with open(path, encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        if not {'benchmark','timestamp','kind','value'}.issubset(reader.fieldnames or []):
            raise ValueError('invalid_csv_headers')
        for row in reader:
            if row['benchmark'] != INDEX: continue
            try:
                key = utc_now(datetime.fromisoformat(row['timestamp'])).isoformat(), row['kind']
            except (ValueError, TypeError): continue
            v = valid_point(row['value'])
            if key in needed and v is not None:
                found[key] = v if key not in found or found[key] == v else None
    return found


def prices(needed):
    path = os.environ.get('ETF_EVENT_INDEX_CSV')
    source = '本地指数 CSV' if path else 'Polygon / Massive'
    if not needed: return {}, source, None
    if path:
        try: return csv_points(path, needed), source, None
        except (OSError, ValueError, csv.Error): return {}, source, '无法读取本地指数 CSV，请检查路径和表头。'
    with database() as db:
        values = {}
        for key in needed:
            row = db.execute('SELECT value FROM points WHERE source=? AND stamp=? AND kind=?',(source,*key)).fetchone()
            if row: values[key] = row[0]
    missing = needed.difference(values)
    if not missing: return values, source, None
    token = os.environ.get('POLYGON_API_KEY', '').strip()
    if not token: return values, source, '未配置指数行情。请配置含 ICESEMIT 权限的 POLYGON_API_KEY 或 ETF_EVENT_INDEX_CSV。'
    # Bound work per request. Fetch missing timestamps only; persist confirmed observations.
    ordered = sorted(missing)
    if len(ordered) > 8:
        # Rotate batches so an unavailable old observation cannot starve the remaining history.
        offset = (int(datetime.now(UTC).timestamp()) // 30 * 8) % len(ordered)
        ordered = (ordered[offset:] + ordered[:offset])[:8]
    with ThreadPoolExecutor(max_workers=4) as pool:
        fetched = dict(zip(ordered, pool.map(lambda k: polygon_point(k, token), ordered)))
    with database() as db:
        for key, value in fetched.items():
            if value is not None:
                db.execute('INSERT OR IGNORE INTO points VALUES (?,?,?,?)', (source,*key,value))
                values[key] = db.execute('SELECT value FROM points WHERE source=? AND stamp=? AND kind=?',(source,*key)).fetchone()[0]
    return values, source, ('部分指数点位缺失或尚未同步；权限不足时可改用指数 CSV。' if missing.difference(values) else None)


def review(owner, now=None):
    now = utc_now(now)
    with database() as db:
        samples = db.execute('SELECT generated,panel FROM samples WHERE owner=? ORDER BY generated DESC, fingerprint LIMIT ?', (owner,LIMIT)).fetchall()
    rows, needed = [], set()
    for generated, raw in samples:
        panel = json.loads(raw)
        panel.pop('inputs', None)  # Stored for audit; do not retransmit the entire feed history.
        entry, ends = window(generated)
        entry_key = (entry.isoformat(), 'open')
        if entry + timedelta(minutes=1) <= now: needed.add(entry_key)
        for close in ends.values():
            if close <= now: needed.add((close.isoformat(), 'close'))
        rows.append(dict(generated_at=generated, panel=panel, entry_at=entry.isoformat(), ends={n:d.isoformat() for n,d in ends.items()}))
    points, source, warning = prices(needed)
    groups = {s: {n: dict(mature=0, directional=0, hits=0, always_up_hits=0, mean_return_pct=None) for n in HORIZONS} for s in STATES}
    for row in rows:
        panel = row['panel']
        base = points.get((row['entry_at'], 'open'))
        score = panel['score']
        row['returns'] = {}
        for n, end in row['ends'].items():
            close = points.get((end, 'close'))
            value = (close / base - 1)*100 if base and close and end <= now.isoformat() else None
            row['returns'][n] = dict(status='pending' if end > now.isoformat() else 'missing' if value is None else 'ready', pct=value)
            if value is None: continue
            g = groups[panel['evidence_state']][n]
            g['mature'] += 1
            g['mean_return_pct'] = (g['mean_return_pct'] or 0) + (value - (g['mean_return_pct'] or 0)) / g['mature']
            if score is not None and score != 50:
                g['directional'] += 1
                g['hits'] += int((score-50)*value > 0)
                g['always_up_hits'] += int(value > 0)
    return dict(benchmark=INDEX, source=source, warning=warning, groups=groups, rows=rows, limit=LIMIT, as_of=now.isoformat())
