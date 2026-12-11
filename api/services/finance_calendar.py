"""Public event calendar, shared by all workstations in this local agent (no account data)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from threading import Lock

from api.services import finance_calendar_sources as src

PROVIDERS = {
    '纽约联储': src.nyfed, 'BEA': src.bea, '美联储': src.fed,
    '长桥宏观': partial(src.longbridge, 'macrodata'), '长桥财报': partial(src.longbridge, 'report'),
    '长桥海外宏观': partial(src.longbridge, 'macrodata', international=True),
    '长桥海外财报': partial(src.longbridge, 'report', international=True),
    'Nasdaq': src.nasdaq, 'AMD IR': src.amd_ir,
}
# In each group a successful alternative supplies the same basic coverage.
COVERAGE = [('纽约联储', '长桥宏观'), ('BEA', '纽约联储', '长桥宏观'), ('美联储','长桥宏观'), ('长桥财报','Nasdaq')]
POOL = ThreadPoolExecutor(max_workers=len(PROVIDERS), thread_name_prefix='event-calendar')
LOCK = Lock()


@dataclass
class Snapshot:
    events: list = field(default_factory=list)
    success: datetime | None = None
    attempt: datetime | None = None
    status: str = 'loading'
    future: object = None
    through: object = None
    requested_end: object = None


CACHES = {hours: {name: Snapshot() for name in PROVIDERS} for hours in (48, 168)}


def project(cache, now, hours=48, include_all=False):
    end = now + timedelta(hours=hours)
    report = {}; candidates = []
    for name, entry in cache.items():
        status = entry.status
        if status == 'ok' and (not entry.success or now-entry.success > timedelta(minutes=20) or (entry.through and entry.through < end.astimezone(src.NY).date())): status = 'delayed'
        report[name] = {'state': status, 'last_success': entry.success.isoformat() if entry.success else None}
        if not entry.success or now-entry.success > timedelta(hours=12): continue
        for e in entry.events:
            # Merge before filtering, so an authoritative reschedule outside the window removes the old entry.
            if e.start < now - timedelta(days=2) or e.start > end + timedelta(days=2): continue
            priority = {'AMD IR':6,'美联储':5,'BEA':5,'纽约联储':4,'长桥财报':3,'Nasdaq':2,'长桥宏观':1,'长桥海外宏观':1,'长桥海外财报':3}[name]
            candidates.append(((status=='ok',priority,e.precision!='day'),e,name))
    chosen = {}
    for rank,e,name in sorted(candidates,key=lambda item:item[0],reverse=True):
        # One scheduled release per series / issuer in this short horizon.
        if e.key not in chosen: chosen[e.key] = (e,name)
    events = []
    for e,name in chosen.values():
        pending = e.precision == 'exact' and now-timedelta(minutes=30) <= e.start <= now
        if not pending and not (e.start < end and (e.start >= now if e.precision=='exact' else e.end > now)): continue
        row = e.wire()
        if not include_all and (not row['featured'] or e.market != 'US'): continue
        events.append({**row, 'stale':report[name]['state']!='ok', 'pending':pending})
    missing = [group for group in COVERAGE if not any(report[n]['state'] == 'ok' for n in group)]
    status = 'ok' if not missing else ('loading' if all(any(report[n]['state'] == 'loading' for n in group)
                                                       for group in missing) else 'delayed')
    market_status = {'US': status}
    international_states = [report[n]['state'] for n in ('长桥海外宏观', '长桥海外财报')]
    international_status = ('ok' if all(v == 'ok' for v in international_states) else
                            'delayed' if 'delayed' in international_states else 'loading')
    market_status.update({m: international_status for m in src.MARKET_ZONES if m != 'US'})
    if include_all:
        status = 'delayed' if 'delayed' in market_status.values() else 'loading' if 'loading' in market_status.values() else 'ok'
    return {'market_status': market_status, 'as_of':now.isoformat(), 'window_end':end.isoformat(), 'status':status, 'sources':report,
            'events':sorted(events,key=lambda e:(e['start'],e['key']))}


def _fetch(load, start, end):
    return load(start, end), datetime.now(src.UTC)


def get_calendar(hours=48, include_all=False):
    now = datetime.now(src.UTC)
    end = (now + timedelta(hours=hours)).astimezone(src.NY).date()
    cache = CACHES[hours]
    with LOCK:
        for name, load in PROVIDERS.items():
            entry = cache[name]
            if entry.future is not None and entry.future.done():
                try:
                    entry.events, entry.success = entry.future.result(); entry.through = entry.requested_end; entry.status = 'ok'
                except Exception:
                    # Never serialize provider exceptions, credentials or upstream request URLs to clients.
                    entry.status = 'delayed'
                entry.future = None
            retry = timedelta(minutes=15 if entry.status=='ok' else 5)
            if entry.future is None and (entry.attempt is None or now-entry.attempt >= retry or entry.requested_end < end):
                entry.attempt = now; entry.requested_end = end
                entry.future = POOL.submit(_fetch,load,(now-timedelta(minutes=30)).astimezone(src.NY).date(),end)
        return project(cache, now, hours, include_all)
