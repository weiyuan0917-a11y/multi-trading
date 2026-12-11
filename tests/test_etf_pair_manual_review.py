import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.etf_pair_manual_review import review_order
from api.etf_pair_recovery import PairJournal, scope_key

CONTEXT = dict(owner_id='alice', broker_provider='longbridge', account_id='a')
SCOPE = scope_key(CONTEXT)
PAIR = dict(long_symbol='SOXL.US', short_symbol='SOXS.US', market='us')


@pytest.fixture
def journal(tmp_path):
    journal = PairJournal(tmp_path / 'ledger.db')
    journal.reserve(SCOPE, 'semi', PAIR, 'intent', 'SOXL.US', 'buy', 10)
    return journal


def broker(status='Canceled', filled=0, reported=0, **changes):
    order = dict(status=status, filled_quantity=filled, quantity=10, symbol='SOXL.US', side='buy',
                 order_id='123', remark='mt-intent')
    order.update(changes)
    receipts = [SimpleNamespace(trade_id='trade', order_id='123', quantity=reported, price=15,
                                trade_done_at=datetime.now(timezone.utc))] if reported else []
    return SimpleNamespace(lookup=lambda _: order, tctx=SimpleNamespace(history_executions=lambda **_: receipts,
                                                                        today_executions=lambda **_: receipts))


@pytest.mark.parametrize('status,filled', [('Canceled', 0), ('PartialWithdrawal', 3), ('Filled', 10)])
def test_terminal_recovery_restores_exact_lot_once(journal, status, filled):
    result = review_order(journal, SCOPE, 'semi', 'intent', '123', broker=broker(status, filled, filled))
    assert result['resolved'] and not journal.rows(SCOPE)[0]['error']
    assert review_order(journal, SCOPE, 'semi', 'intent', '123')['already_done']
    ledger = journal.inventory(SCOPE)
    if filled:
        assert ledger['semi']['positions']['SOXL.US']['quantity'] == filled
        assert not ledger['semi']['pending']
    else:
        assert ledger == {}
        journal.reserve(SCOPE, 'semi', PAIR, 'next', 'SOXL.US', 'buy', 10)
    with journal.db() as db:
        assert db.execute('select outcome,evidence from manual_reviews').fetchone()[:] == (status.lower(), '123')
        assert db.execute('select count(*) from receipts').fetchone()[0] == bool(filled)


@pytest.mark.parametrize('source,error', [(broker('New'), 'order_still_open'), (broker(remark='other'), 'identity_mismatch'),
    (broker(order_id='456'), 'identity_mismatch'), (broker(symbol='SOXS.US'), 'identity_mismatch'),
    (broker('PartialWithdrawal', 5, 3), 'fill_unverified')])
def test_unverified_remains_pending(journal, source, error):
    with pytest.raises(ValueError, match=error):
        review_order(journal, SCOPE, 'semi', 'intent', '123', broker=source)
    assert journal.inventory(SCOPE)['semi']['pending']


def test_route_requires_scoped_receipt(journal, tmp_path, monkeypatch):
    from api.routers import auto_trader as routes
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.etf_pair_worker_status] = lambda: {'owner_id': 'alice'}
    monkeypatch.setattr(routes.rt, '_auto_trader_status_context', lambda _: CONTEXT)
    monkeypatch.setenv('MULTITRADING_PAIR_RECOVERY_DB', str(journal.path))
    log = tmp_path / 'audit.jsonl'
    monkeypatch.setenv('TRADE_AUDIT_LOG_FILE', str(log))
    post = lambda: TestClient(app).post('/auto-trader/pair-worker/review', json={'pair_id':'semi', 'key':'intent'})
    attempt = dict(event='order.submit_attempt', execution_scope='longbridge:alice:a', client_request_id='intent',
                   order_key='fingerprint', symbol='SOXL.US', side='buy', quantity=10)
    token = hashlib.sha256(b'longbridge:alice:a:request:intent:fingerprint').hexdigest()[:24]
    error = dict(event='order.submit_error', order_key=token, error_type='OpenApiException',
                 error='kind=ErrorKind.OpenApi, code=602035,')
    for attempts in [[], [{**attempt, 'execution_scope':'longbridge:bob:a'}, error], [attempt, {**error, 'order_key':'other'}]]:
        log.write_text('\n'.join(map(json.dumps, attempts)), 'utf8')
        assert post().status_code == 409 and journal.inventory(SCOPE)['semi']['pending']
    log.write_text('\n'.join(map(json.dumps, [attempt,error])), 'utf8')
    assert post().json() == {'resolved': True}
    assert journal.inventory(SCOPE) == {}
