"""Durable ETF worker order ownership and restart intent (local to this installation)."""
import hashlib
import json
import math
import os
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path
from decimal import Decimal
from datetime import datetime, timezone
from contextvars import ContextVar

worker_session = ContextVar("pair_worker_session", default=None)


def scope_key(context):
    keys = [str((context or {}).get(k) or '').strip() for k in ('owner_id', 'broker_provider', 'account_id')]
    if not all(keys):
        raise ValueError('pair_account_scope_missing')
    return json.dumps(keys, separators=(',', ':'))


def status_name(order):
    return str(order.get('status') or '').split('.')[-1].lower().replace('_', '')


TERMINAL = {'filled', 'canceled', 'cancelled', 'rejected', 'expired', 'partialwithdrawal', 'partiallyfilledcanceled'}


class BrokerInventoryUnavailable(RuntimeError):
    def __init__(self, last_ok, stage='account_context', error_code='unknown'):
        super().__init__('broker_inventory_unavailable')
        self.recovery = {'inventory_error': '券商账户持仓或活动委托查询失败',
                         'inventory_stage': stage, 'inventory_error_code': error_code,
                         'last_inventory_ok': last_ok}


class PairJournal:
    def __init__(self, path=None):
        self.path = Path(path or os.getenv('MULTITRADING_PAIR_RECOVERY_DB') or Path(__file__).resolve().parents[1] / 'data/trade/etf_pair_recovery.sqlite3')

    @contextmanager
    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.executescript('''CREATE TABLE IF NOT EXISTS intents(scope TEXT, pair TEXT, key TEXT PRIMARY KEY, config TEXT, symbol TEXT, side TEXT, qty INTEGER, created_at TEXT, oid TEXT, filled INTEGER DEFAULT 0, price REAL, stamp TEXT, done INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS receipts(scope TEXT, oid TEXT, trade_id TEXT, quantity INTEGER, price TEXT, executed_at TEXT, PRIMARY KEY(scope,oid,trade_id));
                CREATE TABLE IF NOT EXISTS account_checks(scope TEXT, market TEXT, last_ok TEXT NOT NULL, PRIMARY KEY(scope,market));
                CREATE TABLE IF NOT EXISTS order_checks(key TEXT PRIMARY KEY, attempted TEXT, last_ok TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS stops(key TEXT PRIMARY KEY, trigger TEXT NOT NULL, state TEXT NOT NULL, cancelling INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS manual_reviews(key TEXT PRIMARY KEY, checked_at TEXT NOT NULL, outcome TEXT NOT NULL, evidence TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workers(scope TEXT PRIMARY KEY, desired INTEGER);''')
            yield db

    def claim(self, scope):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(scope.encode()).hexdigest()
        db = sqlite3.connect(str(self.path) + '.' + name + '.lock', timeout=0, check_same_thread=False)
        try:
            db.execute('BEGIN EXCLUSIVE')
        except Exception:
            db.close()
            raise RuntimeError('pair_worker_already_owned')
        return db

    def desired(self, scope, on):
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO workers VALUES (?,?)', (scope, int(on)))

    def restart_scopes(self):
        with self.db() as db:
            return [r[0] for r in db.execute('SELECT scope FROM workers WHERE desired=1')]

    def reserve(self, scope, pair, config, key, symbol, side, qty, *, stop_trigger=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            session = worker_session.get()
            if session is not None:
                active = db.execute('SELECT desired FROM workers WHERE scope=?', (scope,)).fetchone()
                if session[0] != scope or session[1].is_set() or not active or not active[0]:
                    raise ValueError('pair_worker_account_changed_or_stopped')
            legs = (config['long_symbol'], config['short_symbol'])
            if symbol not in legs or side not in ('buy', 'sell') or qty <= 0 or int(qty) != qty or not key:
                raise ValueError('invalid_pair_intent')
            relevant = db.execute('SELECT pair, symbol, side, filled, done FROM intents WHERE scope=? AND (pair=? OR symbol IN (?,?))', (scope, pair, *legs))
            net = {}
            for row in relevant:
                if side == "sell" and row["pair"] != pair and row["symbol"] != symbol:
                    continue
                if not row['done']:
                    raise ValueError('pair_order_unconfirmed')
                lot = (row['pair'], row['symbol'])
                net[lot] = net.get(lot, 0) + (row['filled'] if row['side'] == 'buy' else -row['filled'])
            if any(value and owner != pair for (owner, _), value in net.items()):
                raise ValueError('pair_position_mismatch')
            if (side == 'buy' and any(net.values())) or (side == 'sell' and qty > net.get((pair, symbol), 0)):
                raise ValueError('pair_position_mismatch')
            db.execute('INSERT INTO intents(scope,pair,key,config,symbol,side,qty,created_at) VALUES(?,?,?,?,?,?,?,?)', (scope, pair, key, json.dumps(config), symbol, side, qty, datetime.now(timezone.utc).isoformat()))

            if stop_trigger is not None:
                if side != 'sell' or not Decimal(str(stop_trigger)).is_finite() or Decimal(str(stop_trigger)) <= 0:
                    raise ValueError('invalid_stop_trigger')
                db.execute('INSERT INTO stops(key,trigger,state) VALUES(?,?,?)', (key,str(stop_trigger),'unconfirmed'))

    def claim_cancel(self, key):
        with self.db() as db:
            return db.execute("UPDATE stops SET cancelling=1 WHERE key=? AND state='working' AND cancelling=0 AND EXISTS (SELECT 1 FROM intents i JOIN order_checks c ON c.key=i.key WHERE i.key=stops.key AND i.done=0 AND c.error IS NULL)", (key,)).rowcount == 1

    def seed_legacy(self, scope, configs, signals, legacy):
        """Seed order identities only. Broker receipts still determine all owned shares."""
        for symbol, position in legacy['positions'].items():
            records = [f for f in legacy['fills'].values() if f.get('symbol') == symbol]
            if not records or position.get('source') != 'worker':
                continue
            rows = []
            net = 0
            for fill in records:
                signal = signals.get(fill.get('signal_id'), {})
                pair_id = (signal.get('pair_trading') or {}).get('pair_id')
                cfg = configs.get(pair_id)
                oid = fill.get('order_id')
                if not cfg or symbol not in (cfg['long_symbol'], cfg['short_symbol']) or not oid:
                    break
                if any(signal.get(k) != fill.get(k) or not signal.get(k) for k in ('owner_id', 'account_id', 'broker_provider')):
                    break
                if scope_key(signal) != scope or oid != signal.get('order_id') or signal.get('symbol') != symbol:
                    break
                side = fill['action']
                if side not in ('buy', 'sell') or side != signal.get('action') or not signal.get('created_at'):
                    break
                qty = signal.get('quantity') or 0
                if not 0 < fill['filled_quantity'] <= qty or qty != int(qty):
                    break
                net += fill['filled_quantity'] * (1 if side == 'buy' else -1)
                rows.append((scope, pair_id, signal['signal_id'], json.dumps(cfg), symbol, side, qty, signal['created_at'], oid))
            else:
                if net <= 0 or net != position.get('quantity') or len({r[-1] for r in rows}) != len(rows) or len({r[1] for r in rows}) != 1:
                    continue
                with self.db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if not db.execute('SELECT 1 FROM intents WHERE scope=? AND symbol=?', (scope, symbol)).fetchone():
                        db.executemany('INSERT INTO intents(scope,pair,key,config,symbol,side,qty,created_at,oid) VALUES(?,?,?,?,?,?,?,?,?)', sorted(rows, key=lambda r: r[-2]))

    def acknowledge(self, key, oid=None, unsent=False):
        with self.db() as db:
            db.execute('UPDATE intents SET oid=coalesce(oid,?), done=max(done,?) WHERE key=?', (oid or None, int(unsent), key))

            if unsent:
                db.execute("UPDATE stops SET state='not_submitted' WHERE key=?", (key,))

    def rows(self, scope):
        with self.db() as db:
            return [dict(row) for row in db.execute('SELECT i.*,c.last_ok,c.error,s.trigger,s.state AS stop_state,s.cancelling FROM intents i LEFT JOIN order_checks c ON c.key=i.key LEFT JOIN stops s ON s.key=i.key WHERE i.scope=? ORDER BY i.rowid', (scope,))]

    def reconcile(self, scope, orders, detail, *, only_key=None, review_evidence=None):
        for row in self.rows(scope):
            if row['done'] or (only_key is not None and row['key'] != only_key):
                continue
            now = datetime.now(timezone.utc).isoformat()
            try:
                matches = [o for o in orders if (row['oid'] and str(o.get('order_id')) == row['oid']) or o.get('remark') == 'mt-' + row['key']]
                if not matches:
                    item = detail(row)
                    matches = [item] if item else []
                if len(matches) != 1:
                    raise ValueError('lookup_inconclusive')
                order = matches[0]
                oid = str(order.get('order_id') or '')
                if not oid or row['oid'] not in (None, oid) or not (oid == row['oid'] or order.get('remark') == 'mt-' + row['key']):
                    raise ValueError('identity_mismatch')
                if str(order.get('symbol')).upper() != row['symbol'] or str(order.get('side')).split('.')[-1].lower() != row['side']:
                    raise ValueError('identity_mismatch')
                qty, filled = (Decimal(str(order[k])) for k in ('quantity','filled_quantity'))
                status = status_name(order)
                if qty != row['qty'] or not row['filled'] <= filled <= qty or filled != int(filled) or (status == 'filled' and filled != qty):
                    raise ValueError('quantity_mismatch')
                price = float(order.get('avg_fill_price') or 0)
                stamp = order.get('filled_at')
                if filled and (not math.isfinite(price) or price <= 0 or not stamp):
                    raise ValueError('fill_unverified')
                stop_state = None
                if row['trigger']:
                    stop_state = status if status in TERMINAL else 'unconfirmed'
                    if status not in TERMINAL:
                        if (status in ('new','varietiesnotreported') and order.get('order_type') == 'mit'
                                and order.get('tif') in ('goodtilcanceled','gtc') and order.get('outside_rth') == 'rthonly'
                                and Decimal(str(order.get('trigger_price') or 0)) == Decimal(row['trigger'])):
                            stop_state = 'working' if not filled and order.get('trigger_status') == 'active' else 'unconfirmed'
            except Exception as exc:
                # Remote lookup/receipt failures are local to this identity; database failures below are account-wide.
                error = str(exc) if type(exc) is ValueError and str(exc) in {'lookup_inconclusive','identity_mismatch','quantity_mismatch','fill_unverified'} else 'order_lookup_failed'
                with self.db() as db:
                    db.execute('INSERT INTO order_checks(key,attempted,error) SELECT key,?,? FROM intents WHERE key=? AND done=0 ON CONFLICT(key) DO UPDATE SET attempted=excluded.attempted,error=excluded.error', (now,error,row['key']))
                continue
            with self.db() as db:
                changed = db.execute('UPDATE intents SET oid=?,filled=?,price=?,stamp=coalesce(stamp,?),done=? WHERE key=? AND filled<=? AND done=0 AND (oid IS NULL OR oid=?)', (oid,int(filled),price,str(stamp) if filled else None,int(status in TERMINAL),row['key'],int(filled),oid)).rowcount
                if changed:
                    db.executemany('INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?)', [(scope,oid,*f) for f in order.get('receipts',[])])
                    db.execute('INSERT OR REPLACE INTO order_checks VALUES(?,?,?,NULL)', (row['key'],now,now))
                    if review_evidence:
                        db.execute('INSERT INTO manual_reviews VALUES(?,?,?,?)', (row['key'],now,status,review_evidence))
                    if stop_state:
                        db.execute('UPDATE stops SET state=? WHERE key=?', (stop_state,row['key']))

    def inventory(self, scope):
        pairs = {}
        for row in self.rows(scope):
            pair = pairs.setdefault(row['pair'], {'config': {}, 'positions': {}, 'pending': False})
            pair['config'] = json.loads(row['config'])
            if row['trigger']:
                pair['stop'] = {k:row[k] for k in ('key','symbol','oid','trigger','stop_state','cancelling','qty','filled','done','error','last_ok')}
            if not row['done']:
                pair.setdefault('open_intents', []).append({k:row[k] for k in ('key','symbol','oid','error','last_ok')})
            pair['pending'] |= not row['done']
            pos = pair['positions'].setdefault(row['symbol'], {'quantity': 0, 'cost_price': 0, 'opened_at': None})
            filled = row['filled']
            if filled and row['side'] == 'buy':
                old = pos['quantity']
                if not old:
                    pair.pop('stop', None)  # A new owned lot starts a new protection cycle.
                pos['opened_at'] = pos['opened_at'] if old else row['stamp']
                pos['quantity'] += filled
                pos['cost_price'] = (old * pos['cost_price'] + filled * row['price']) / pos['quantity']
            else:
                pos['quantity'] -= filled
        return {k:v for k,v in pairs.items() if v['pending'] or any(p['quantity'] for p in v['positions'].values())}

def verified_broker_order(broker, row, order_id=None):
    order = broker.lookup({'order_id': order_id or row['oid'], 'created_at': row['created_at'], 'remark': 'mt-' + row['key']})
    if order and order['filled_quantity']:
        start = datetime.fromisoformat(row['created_at'])
        fills = broker.tctx.history_executions(symbol=row['symbol'], start_at=start, end_at=datetime.now(timezone.utc))
        today = broker.tctx.today_executions(order_id=order['order_id'])
        exact = {str(f.trade_id): f for f in [*fills, *today] if f.trade_id and str(f.order_id) == order['order_id']}
        if (exact and all(tid and Decimal(str(f.price)) > 0 and Decimal(str(f.quantity)) == int(f.quantity) > 0
                          for tid, f in exact.items())
                and sum(Decimal(str(f.quantity)) for f in exact.values()) == order['filled_quantity']):
            order['avg_fill_price'] = float(sum(Decimal(str(f.price)) * int(f.quantity)
                                                for f in exact.values()) / order['filled_quantity'])
            order['receipts'] = [(tid, int(f.quantity), str(f.price), f.trade_done_at.astimezone(timezone.utc).isoformat()) for tid, f in exact.items()]
            order['filled_at'] = min(f.trade_done_at.astimezone(timezone.utc) for f in exact.values()).isoformat()
        else:
            raise ValueError('fill_unverified')
    return order


def broker_snapshot(journal, scope, market, *, broker=None):
    from api import main
    from api.factor_lab_live_runtime import LiveBroker
    owner, provider, account = json.loads(scope)
    if provider != 'longbridge':
        raise ValueError('pair_recovery_broker_unsupported')
    try:
        broker = broker or LiveBroker(main, owner, account, market)
        snapshot = broker.inventory()
        if not isinstance(snapshot['positions'], dict) or not isinstance(snapshot['open_orders'], list):
            from api.factor_lab_live_runtime import BrokerInventoryQueryError
            raise BrokerInventoryQueryError('inventory_shape', 'incomplete_inventory')
    except Exception as exc:
        with journal.db() as db:
            last = db.execute('SELECT last_ok FROM account_checks WHERE scope=? AND market=?', (scope,market)).fetchone()
        raise BrokerInventoryUnavailable(last[0] if last else None,
                                         getattr(exc, 'stage', 'account_context'),
                                         getattr(exc, 'code', type(exc).__name__)) from exc
    checked = datetime.now(timezone.utc).isoformat()
    with journal.db() as db:
        db.execute('INSERT OR REPLACE INTO account_checks VALUES(?,?,?)', (scope,market,checked))

    # Lookup also covers terminal orders that disappeared from the active order list.
    journal.reconcile(scope, [], lambda row: verified_broker_order(broker, row))
    snapshot['checked_at'] = checked
    return snapshot, journal.inventory(scope)


def managed_positions(pair, snapshot, ledger, *, purpose='scan', sell_symbol=None):
    record = ledger.get(pair.pair_id, {})
    legs = (pair.long_symbol, pair.short_symbol)
    owned = record.get('positions', {})
    held = {s for s in legs if owned.get(s, {}).get('quantity', 0) > 0}
    relevant = {sell_symbol} if purpose == 'sell' else held if purpose == 'scan' and len(held) == 1 else set(legs)
    if purpose == 'sell' and (sell_symbol not in legs or held != {sell_symbol}):
        raise ValueError('pair_position_mismatch')
    stop = record.get('stop', {})
    view_stop = purpose == 'scan' and not stop.get('done') and not stop.get('error') and stop.get('stop_state') == 'working'
    view_stop = view_stop and held == {stop['symbol']} and stop['qty'] - stop['filled'] == owned[stop['symbol']]['quantity']
    for pid, rec in ledger.items():
        if rec.get('pending') and not rec.get('open_intents') and pid == pair.pair_id:
            raise ValueError('pair_order_unconfirmed')
        for order in rec.get('open_intents', []):
            if pid == pair.pair_id or order['symbol'] in relevant:
                if not (pid == pair.pair_id and view_stop and order['key'] == stop['key']):
                    raise ValueError('pair_order_unconfirmed')
        if pid != pair.pair_id and any(rec.get('positions', {}).get(s, {}).get('quantity') for s in relevant):
            raise ValueError('pair_position_mismatch')
    result = []
    for sym in legs:
        pos = owned.get(sym, {'quantity': 0})
        if sym in relevant:
            active = [o for o in snapshot['open_orders'] if o['symbol'] == sym]
            if any(not (view_stop and sym == stop['symbol'] and str(o.get('order_id')) == stop['oid']) for o in active):
                raise ValueError('pair_active_order')
            acct = snapshot['positions'].get(sym, {'quantity':0,'available_quantity':0})
            reserved = stop['qty'] - stop['filled'] if view_stop and stop['symbol'] == sym else 0
            if not 0 <= pos['quantity'] <= min(acct['quantity'], acct['available_quantity'] + reserved):
                raise ValueError('pair_position_mismatch')
            if not pos['quantity'] and acct['quantity']:
                raise ValueError('pair_external_position')
        result.append(dict(pos))
    return result


def recovery_summary(pair, snapshot, ledger, retired):
    record = ledger.get(pair.pair_id, {})
    positions = {}
    for sym in (pair.long_symbol, pair.short_symbol):
        owned = record.get('positions', {}).get(sym, {'quantity': 0})
        account = snapshot['positions'].get(sym, {'quantity': 0, 'available_quantity': 0})
        sell_open = sum(o['quantity'] - o['filled_quantity'] for o in snapshot['open_orders'] if o['symbol'] == sym and str(o['side']).lower() == 'sell')
        if owned['quantity'] or account['quantity'] or sell_open:
            positions[sym] = {**owned, 'account_quantity': account['quantity'], 'available_quantity': account['available_quantity'], 'open_sell_quantity': sell_open}
    open_intents = [
        dict(order, pair_id=pid) for pid, rec in ledger.items() for order in rec.get('open_intents', [])
        if pid == pair.pair_id or order['symbol'] in (pair.long_symbol, pair.short_symbol)
    ]
    return {'positions': positions, 'issues':[o for o in open_intents if o.get('error')], 'open_intents':open_intents, 'stop':record.get('stop'), 'exit_only': retired, 'checked_at': snapshot.get('checked_at'), 'pending': record.get('pending', False)}
