"""Evidence-backed manual resolution of a single ETF-pair order intent."""
import hashlib
import json
from datetime import datetime, timezone

from api.etf_pair_recovery import TERMINAL, status_name
from api.services.trade_safety import _audit_file


def _rejection_receipt(scope, row):
    owner, provider, account = json.loads(scope)
    expected_scope = f'{provider}:{owner}:{account}'.lower()
    if not _audit_file().is_file():
        raise ValueError('missing_rejection_receipt')
    with _audit_file().open(encoding='utf-8') as stream:
        events = [json.loads(line) for line in stream if line.strip()]
    attempts = [event for event in events if event.get('event') == 'order.submit_attempt'
                and event.get('client_request_id') == row['key'] and event.get('execution_scope') == expected_scope]
    if len(attempts) != 1:
        raise ValueError('missing_rejection_receipt')
    attempt = attempts[0]
    if (attempt.get('symbol'), attempt.get('side'), attempt.get('quantity')) != (row['symbol'], row['side'], row['qty']):
        raise ValueError('identity_mismatch')
    token = hashlib.sha256(f"{expected_scope}:request:{row['key']}:{attempt['order_key']}".encode()).hexdigest()[:24]
    reports = [event for event in events if event.get('order_key') == token]
    if len(reports) != 1:
        raise ValueError('missing_rejection_receipt')
    report = reports[0]
    if (report.get('event') != 'order.submit_error' or report.get('error_type') != 'OpenApiException'
            or 'kind=ErrorKind.OpenApi, code=602035,' not in str(report.get('error'))):
        raise ValueError('missing_rejection_receipt')
    return token


def review_order(journal, scope, pair_id, key, order_id=None, *, broker=None):
    row = next((r for r in journal.rows(scope) if r['key'] == key and r['pair'] == pair_id), None)
    if not row:
        raise ValueError('order_not_found')
    if row['done']:
        return {'resolved': True, 'already_done': True}
    now = datetime.now(timezone.utc).isoformat()
    if order_id:
        from api.etf_pair_recovery import verified_broker_order
        if broker is None:
            from api import main
            from api.factor_lab_live_runtime import LiveBroker
            owner, provider, account = json.loads(scope)
            if provider != 'longbridge':
                raise ValueError('unsupported_broker')
            broker = LiveBroker(main, owner, account, json.loads(row['config'])['market'])
        try:
            order = verified_broker_order(broker, row, order_id)
        except ValueError:
            raise
        except Exception as exc:
            raise RuntimeError('order_lookup_failed') from exc
        if not order or order.get('order_id') != order_id or (row['oid'] != order_id and order.get('remark') != 'mt-' + key):
            raise ValueError('identity_mismatch')
        if status_name(order) not in TERMINAL:
            raise ValueError('order_still_open')
        if status_name(order) in {'partialwithdrawal', 'partiallyfilledcanceled'} and not 0 < order['filled_quantity'] < row['qty']:
            raise ValueError('quantity_mismatch')
        journal.reconcile(scope, [], lambda _: order, only_key=key, review_evidence=order_id)
        result = next(r for r in journal.rows(scope) if r['key'] == key)
        if not result['done']:
            raise ValueError(result.get('error') or 'order_unconfirmed')
    else:
        evidence = _rejection_receipt(scope, row)
        with journal.db() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute('UPDATE intents SET done=1 WHERE scope=? AND pair=? AND key=? AND oid IS NULL AND filled=0 AND done=0',
                                 (scope, pair_id, key)).rowcount
            if not changed:
                raise ValueError('order_state_changed')
            db.execute('UPDATE stops SET state=\'not_submitted\' WHERE key=?', (key,))
            db.execute('INSERT OR REPLACE INTO order_checks VALUES(?,?,?,NULL)', (key, now, now))
            db.execute('INSERT INTO manual_reviews VALUES(?,?,?,?)', (key, now, 'broker_rejection_602035', evidence))
    return {'resolved': True}
