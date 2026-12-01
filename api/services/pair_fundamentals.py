"""SOXL/SOXS shared benchmark research. Public fundamentals only; no Agent or order API."""
import json
import math
import re
import sqlite3
import subprocess
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from api.services import pair_constituents as index
from api.services.etf_pair_ai import PairResearchRequest, ResearchError, _cli, _symbol

DIMENSIONS = (
    ('guidance', '盈利预期与公司指引', 30, '比较同一未来财季 GAAP EPS 一致预期的修订，不以已实现增长代替上修。'),
    ('demand', '终端需求与订单', 25, '用季度业务分部收入同比衡量已兑现需求，不当作新增订单。'),
    ('supply', '库存、价格与供给', 20, '比较同季库存相对销售成本的周转天数，不把存储价格套给所有公司。'),
    ('quality', '盈利质量与现金流', 15, '比较同季已实现毛利率与经营现金流率，两项必须齐全。'),
    ('valuation', '估值与预期匹配', 10, '未来四季 GAAP P/E 与自身历史中位数比较，并结合同期盈利预期修订。'),
)
MIN_SAMPLE_COVERAGE = 0.5
REVISION_DAYS = 30
MIN_PE_OBSERVATIONS = 20
MIN_PE_AGE_DAYS = 60

DB = Path(__file__).resolve().parents[2] / 'data/research_cache/semiconductor_fundamentals_v1.sqlite3'
_LOCK = threading.Lock()
_cache = None


_pace_lock = threading.Lock()
_next_call = 0.0


def _pace():
    # All research requests share the account's short-window market-data limit.
    global _next_call
    with _pace_lock:
        wait = max(0, _next_call - time.monotonic())
        _next_call = time.monotonic() + wait + 0.55
    if wait:
        time.sleep(wait)


def _json(cli, *args):
    for attempt in range(2):
        _pace()
        try:
            p = subprocess.run([cli, '--format', 'json', *args], stdin=subprocess.DEVNULL, capture_output=True,
                               encoding='utf8', errors='replace', timeout=7, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if p.returncode == 0:
                return json.loads(p.stdout)
            if attempt == 0 and ('429002' in p.stderr or 'rate limit' in p.stderr.lower()):
                time.sleep(1)
                continue
        except (ValueError, OSError, subprocess.TimeoutExpired):
            pass
        break
    return None


def _num(v):
    try:
        n = float(v)
        return n if not isinstance(v, bool) and math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _q(v):
    m = re.fullmatch(r'Q([1-4]) (20\d\d)', str(v))
    return int(m[2])*4 + int(m[1])-1 if m else None


def _step(x, small, large):
    return (100 if x >= large else 75 if x >= small else 0 if x <= -large else 25 if x <= -small else 50)


def _signal(score, reason, source, period):
    return dict(score=score, reason=reason, source=source, period=period)


def _quarterly(report, today):
    if not isinstance(report, dict) or report.get('report') != 'qf':
        return {}
    sections = report.get('list') or {}
    if not isinstance(sections, dict):
        return {}
    out = {}
    for section, allowed in [('IS', {'OperatingRevenue', 'GrossMgn'}), ('BS', {'Inventory'}), ('CF', {'NetOperateCashFlow'})]:
        for group in (sections.get(section) or {}).get('indicators', []):
            for acc in group.get('accounts', []):
                field = acc.get('field')
                if field not in allowed or (field != 'GrossMgn' and '(USD)' not in acc.get('name', '')):
                    continue
                for row in acc.get('values', []):
                    key, value = _q(row.get('period')), _num(row.get('value'))
                    try:
                        end = datetime.fromtimestamp(int(row['fp_end']), timezone.utc).date()
                    except (KeyError, ValueError, TypeError, OSError, OverflowError):
                        continue
                    if key is not None and value is not None and end <= today:
                        out.setdefault(key, {})[field] = (value, end, row['period'])
    return out


def _reported(report, segments, today):
    found = {}
    quarters = _quarterly(report, today)
    if quarters:
        k = max(quarters)
        a, b = quarters[k], quarters.get(k-4, {})
        def comparable(fields):
            if not all(x in a and x in b for x in fields):
                return False
            ends = [{row[x][1] for x in fields} for row in (a, b)]
            ea, eb = a[fields[0]][1], b[fields[0]][1]
            return all(len(d) == 1 for d in ends) and 0 <= (today-ea).days <= 150 and 350 <= (ea-eb).days <= 378
        base = ['OperatingRevenue', 'GrossMgn']
        def vals(row): return row['OperatingRevenue'][0], row['GrossMgn'][0]
        if comparable(base) and all(vals(r)[0] > 0 and 0 <= vals(r)[1] < 100 for r in (a,b)):
            period = b[base[0]][2] + ' → ' + a[base[0]][2] + '（截至 '+str(a[base[0]][1])+'）'
            if comparable(base + ['NetOperateCashFlow']):
                margins = [100*r['NetOperateCashFlow'][0]/vals(r)[0] for r in (b,a)]
                gm = [vals(r)[1] for r in (b,a)]
                # Conflicting margins give a neutral signal, never a one-sided upgrade.
                scores = [_step(x[1]-x[0], 1, 4) for x in (margins, gm)]
                score = min(scores) if min(scores)>=50 else max(scores) if max(scores)<=50 else 50
                found['quality'] = _signal(score, f'毛利率 {gm[0]:.1f}% → {gm[1]:.1f}%；经营现金流率 {margins[0]:.1f}% → {margins[1]:.1f}%。', '长桥 · 季度损益表和现金流量表', period)
            if comparable(base+['Inventory']) and all(r['Inventory'][0]>0 for r in (a,b)):
                days = [91*r['Inventory'][0]/(vals(r)[0]*(1-vals(r)[1]/100)) for r in (b,a)]
                found['supply'] = _signal(_step((1-days[1]/days[0])*100, 5, 15), f'期末库存 ÷ 单季销售成本 × 91 天：{days[0]:.1f} → {days[1]:.1f} 天（近似）。', '长桥 · 季度资产负债表和损益表', period)
    if isinstance(segments,dict) and segments.get('report') == 'qf':
        try: end = datetime.strptime(segments['date'], '%Y%m%d').date()
        except (ValueError, TypeError, KeyError): return found
        rows = [(x.get('name'), _num(x.get('percent')), _num(x.get('yoy'))) for x in segments.get('business',[]) if isinstance(x,dict)]
        rows = [(n,w,y) for n,w,y in rows if n and w is not None and 0<w<=100 and y is not None and y>=-100]
        wsum = sum(w for _,w,_ in rows)
        if 0 <= (today-end).days <= 150 and 80 <= wsum <= 101 and len({n for n,_,_ in rows})==len(rows):
            growth = sum(w*y for _,w,y in rows)/wsum
            found['demand'] = _signal(_step(growth, 3, 15), '按已覆盖分部当期收入占比加权的同比信号：'+'；'.join(f'{n} {y:+.1f}%（占 {w:.1f}%）' for n,w,y in rows), '长桥 · 季度分部收入', str(end))
    return found


def _estimates(consensus):
    if not isinstance(consensus,dict) or consensus.get('currency')!='USD' or consensus.get('current_period')!='qf': return {}
    out = {}
    for row in consensus.get('list', []):
        if _q(row.get('period_text')) is None: continue
        for m in row.get('details', []):
            if m.get('key')=='eps' and m.get('is_released') is False and (v:=_num(m.get('estimate'))) is not None:
                out[row['period_text']] = v
    return out


def _forward_pe(eps, close, gaps=None):
    def unavailable(reason):
        if gaps is not None:
            gaps['valuation'] = reason
        return None

    seq = sorted((_q(k), v) for k,v in eps.items())[:4]
    if len(seq) < 4:
        return unavailable(f'未来四季 EPS 预测只取得 {len(seq)}/4 季。')
    if seq[-1][0] - seq[0][0] != 3:
        return unavailable('未来四个财季的 EPS 预测不连续。')
    earnings = sum(v for _, v in seq)
    if earnings <= 0:
        return unavailable('未来四季 EPS 合计不为正，不适用市盈率。')
    if close is None or close <= 0:
        return unavailable('未取得对应交易日的有效收盘价。')
    return close / earnings


def _history(db, symbol, today, eps, pe, gaps=None):
    gaps = {} if gaps is None else gaps
    day = today.isoformat()
    past = list(db.execute('select day,eps,pe from observations where symbol=? and day<? and day>=? order by day',
                           (symbol, day, (today-timedelta(days=365)).isoformat())))
    found = {}
    target = min(eps, key=_q) if eps else None
    if target:
        # Use oldest matching observation in the past month; same-day reloads are not new evidence.
        for prev_day, data, _ in past:
            prior = json.loads(data).get(target)
            if prev_day < (today-timedelta(days=REVISION_DAYS)).isoformat() or prior is None or abs(prior)<0.01: continue
            rev = (eps[target]-prior)/abs(prior)*100
            score = _step(rev, 1, 5)
            found['guidance'] = _signal(score, f'同财季 GAAP EPS 预测 {prior:.3f} → {eps[target]:.3f} USD（{rev:+.1f}%）；非管理层指引。', '长桥 · 季度一致预期；本地观测', f'{target} · {prev_day} → {day}')
            hist = [(d,v) for d,_,v in past if v is not None and v>0]
            if pe and len(hist)>=MIN_PE_OBSERVATIONS and hist[0][0]<=(today-timedelta(days=MIN_PE_AGE_DAYS)).isoformat():
                med = statistics.median(v for _,v in hist)
                vs = _step((1-pe/med)*100, 10, 25)
                # Cheapness alone cannot override declining earnings expectations (or vice versa).
                joint = min(vs,score) if min(vs,score)>=50 else max(vs,score) if max(vs,score)<=50 else 50
                found['valuation'] = _signal(joint, f'未来四季 P/E {pe:.1f}×，自身历史中位数 {med:.1f}×（{len(hist)} 次观测），同季 EPS 修订 {rev:+.1f}%。', '长桥 · 收盘价及季度 GAAP EPS 预期', f'{hist[0][0]} → {day}')
            elif pe:
                age = (today - date.fromisoformat(hist[0][0])).days if hist else 0
                gaps['valuation'] = (f'过去一年有效 P/E 记录 {len(hist)} 次（至少 {MIN_PE_OBSERVATIONS} 次），'
                                     f'首条记录须距今至少 {MIN_PE_AGE_DAYS} 天' + (f'（当前 {age} 天）。' if hist else '。'))
            break
    if 'guidance' not in found:
        gaps.setdefault('guidance', (f'近 {REVISION_DAYS} 天无另一日期的同财季（{target}）可比 EPS 预测。'
                                     if target else '未取得未披露财季的有效美元 EPS 预测。'))
        gaps.setdefault('valuation', '缺少同财季 EPS 修订依据，暂不能与估值交叉验证。')
    if eps:
        db.execute('insert into observations values(?,?,?,?) on conflict(symbol,day) do update set eps=excluded.eps, pe=excluded.pe',(symbol,day,json.dumps(eps),pe))
    return found


def _filing_for_period(items, period_end, today):
    # Never link the most recent announcement just because it belongs to the ticker.
    # Match the statement end date embedded in the primary annual/quarterly filing filename.
    if not isinstance(items, list):
        return None
    stamp = period_end.strftime('%Y%m%d')
    for item in items:
        if not isinstance(item, dict) or not re.search(r'\b10-(?:Q|K)\s+-', str(item.get('title', '')), re.I):
            continue
        try:
            published = date.fromisoformat(item['publish_at'][:10])
        except (KeyError, ValueError, TypeError):
            continue
        if not period_end <= published <= today or not isinstance(item.get('file_urls'), list):
            continue
        for url in item['file_urls']:
            if isinstance(url, str) and re.fullmatch(r'https://www\.sec\.gov/Archives/edgar/data/\d+/\d+/[a-zA-Z0-9_-]+-' + stamp + r'\.htm[l]?', url):
                return dict(url=url, date=str(published), title=item['title'])
    return None


def _read_member(cli, member, today, session):
    symbol = member['symbol']
    if not symbol:
        return {}, {}, None, {key: '披露名称未匹配到行情代码。' for key, *_ in DIMENSIONS}
    def read(*args): return _json(cli, *args)
    report = read('financial-report', symbol, '--report','qf','--kind','ALL')
    segments = read('business-segments', symbol)
    def safe(fn, default):
        try: return fn()
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError): return default
    signals = safe(lambda: _reported(report, {}, today), {}) | safe(lambda: _reported({}, segments, today), {})
    gaps = {}
    if 'demand' not in signals:
        gaps['demand'] = ('未取得分部收入数据。' if segments is None else '未取得符合时效、覆盖要求的季度分部收入同比。')
    for key, metrics in [('supply', '库存与销售成本'), ('quality', '毛利率与经营现金流率')]:
        if key not in signals:
            gaps[key] = ('未取得季度财报数据。' if report is None else f'未取得当季及上年同季可比的{metrics}数据。')
    if signals:
        filings = read('filing',symbol,'--count','80')
        for ev in signals.values():
            match = re.search(r'\d{4}-\d{2}-\d{2}', ev['period'])
            if match:
                filing = _filing_for_period(filings, date.fromisoformat(match[0]), today)
                if filing:
                    ev['filing'] = filing
    consensus = read('consensus', symbol)
    eps = safe(lambda: _estimates(consensus), {})
    close = None
    if len(eps)>=4:
        bars = read('kline','history',symbol,'--start',session,'--end',session,'--period','day','--adjust','none')
        close = next((_num(b.get('close')) for b in bars if isinstance(b,dict) and str(b.get('time',''))[:10]==session), None) if isinstance(bars,list) else None
    pe = _forward_pe(eps, close, gaps)
    if consensus is None:
        gaps['guidance'] = gaps['valuation'] = '本次未取得一致预期数据，请稍后再查。'
    return signals, eps, pe, gaps


def summarize(members, weight_date, today):
    total = sum(m['weight_pct'] for m in members)
    dims = []
    for key,title,weight,basis in DIMENSIONS:
        hits = [dict(symbol=m['symbol'], weight_pct=m['weight_pct'], **m['signals'][key]) for m in members if key in m['signals']]
        coverage = sum(r['weight_pct'] for r in hits)
        value = sum(r['weight_pct']*r['score'] for r in hits)/coverage if coverage and coverage>=total*MIN_SAMPLE_COVERAGE else None
        missing = {}
        for member in members:
            if key not in member['signals']:
                reason = member.get('gaps', {}).get(key, '暂无可比资料。')
                missing.setdefault(reason, []).append(member['symbol'] or member['name'])
        dims.append(dict(key=key, title=title, weight=weight, basis=basis, coverage=round(coverage, 2),
                         sample_coverage_pct=100*coverage/total if total else None,
                         score=round(value, 2) if value is not None else None, evidence=hits,
                         gaps=[dict(reason=r, members=names) for r, names in missing.items()]))
    score = round(sum(d['score']*d['weight']/100 for d in dims),1) if all(d['score'] is not None for d in dims) else None
    direction = 'unknown' if score is None else 'bullish' if score>=60 else 'bearish' if score<=40 else 'neutral'
    return dict(status='ready',index=index.INDEX,source=index.SOURCE,weight_date=weight_date,as_of=today.isoformat(),sample_weight=round(total,2),min_sample_coverage_pct=100*MIN_SAMPLE_COVERAGE,dimensions=dims,score=score,direction=direction)


def fetch_fundamentals(body: PairResearchRequest):
    global _cache
    if body.market!='us' or {_symbol(s,body.market) for s in (body.long_symbol,body.short_symbol)}!=index.PAIR:
        return dict(status='unsupported',message='此配对未配置共同基本面评分。')
    with _LOCK:
        if _cache and _cache[0]>time.monotonic(): return _cache[1]
        now = datetime.now(timezone.utc)
        today = now.date()
        wd,members = index.fetch_index_disclosure()
        if not 0 <= (today-date.fromisoformat(wd)).days <= 180:
            raise ResearchError(422, '指数权重日期过期或在未来，暂不计算基本面。')
        cli = _cli()
        session = index.completed_session('us',now).date().isoformat()
        with ThreadPoolExecutor(max_workers=5) as pool:
            data = list(pool.map(lambda m:_read_member(cli,m,today,session),members))
        try:
            DB.parent.mkdir(parents=True,exist_ok=True)
            with closing(sqlite3.connect(DB)) as db, db:
                db.execute('create table if not exists observations(symbol text,day text,eps text,pe real,primary key(symbol,day))')
                db.execute('create table if not exists last_signal(symbol text, factor text, score integer, period text, previous integer, primary key(symbol,factor))')
                rows = []
                for m,(signals,eps,pe,gaps) in zip(members,data):
                    symbol = m['symbol']
                    if symbol:
                        signals.update(_history(db,symbol,today,eps,pe,gaps))
                    for factor,ev in signals.items():
                        old = db.execute('select score,period,previous from last_signal where symbol=? and factor=?',(symbol,factor)).fetchone()
                        previous = None if not old else old[2] if old[:2]==(ev['score'],ev['period']) else old[0]
                        ev['previous'] = previous
                        db.execute('insert or replace into last_signal values(?,?,?,?,?)',(symbol,factor,ev['score'],ev['period'],previous))
                    rows.append(dict(m,signals=signals,gaps=gaps))
        except (sqlite3.Error,OSError) as exc:
            raise ResearchError(503,'无法读写本地研究观测记录，请检查缓存目录。') from exc
        result = summarize(rows,wd,today)
        _cache = (time.monotonic()+(1800 if any(d['evidence'] for d in result['dimensions']) else 30), result)
        return result
