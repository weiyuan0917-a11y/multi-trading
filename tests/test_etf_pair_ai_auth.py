from io import StringIO
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Response

from api.services import etf_pair_ai_auth as auth
from api.routers import auto_trader as routes


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(auth, '_login', None)
    monkeypatch.setattr(auth, '_cli', lambda: 'pair-ai-cli')


@pytest.mark.parametrize('host', ['longbridge.com','open.longbridge.cn'])
def test_recognizes_official_link(host):
    uri = f'https://{host}/verify?user_code=TEST'
    assert auth._official_url(uri+'\n') == uri


@pytest.mark.parametrize('url', ['https://notlongbridge.com/test', 'https://longbridge.com.evil.invalid/', 'http://longbridge.com/', 'https://evil.invalid\\@longbridge.com', 'https://name@longbridge.com', 'https://longbridge.cn:444/path', 'more: https://longbridge.cn/test'])
def test_rejects_untrusted_link(url):
    assert auth._official_url(url) is None


@pytest.mark.parametrize('state',['valid','not_found','expired','refresh_pending','decrypt_failed'])
def test_never_returns_token_or_account(monkeypatch,state):
    result={'token':{'status':state,'path':'private'}, 'account':{'secret':'private'}}
    monkeypatch.setattr(auth.subprocess,'run', Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(result))))
    assert auth.status('alice') == {'state':state, 'last_login_failed':False}


def test_pending_is_idempotent_and_owner_only(monkeypatch):
    cli=Mock(); monkeypatch.setattr(auth.subprocess, 'Popen', cli)
    monkeypatch.setattr(auth.threading, 'Thread', Mock())
    assert auth.start('alice')['state']=='pending'
    uri='https://longbridge.cn/verify?user_code=TEST'; auth._login.url=uri
    assert auth.status('alice')==auth.start('alice')=={'state':'pending','verification_url':uri}
    for op in (auth.start, auth.status):
        with pytest.raises(auth.ResearchError) as err: op('bob')
        assert err.value.status==409 and uri not in str(err.value)
    cli.assert_called_once(); assert cli.call_args.args[0] == ['pair-ai-cli','auth','login']


@pytest.mark.parametrize('rc',[0,1])
def test_cli_exit_drops_url_and_checks_token(monkeypatch,rc):
    proc=Mock(stdout=StringIO('https://open.longbridge.com/verify?user_code=TEST\n'))
    proc.wait.return_value=rc
    auth._login=job=auth._Login('alice',proc); auth._watch(job)
    monkeypatch.setattr(auth,'_token_state',lambda:'valid' if rc==0 else 'not_found')
    assert job.url is None and auth.status('alice')['last_login_failed']==bool(rc)
    assert auth.status('alice')['state']==('valid' if rc==0 else 'not_found')


def test_broker_auth_routes_use_fixed_local_context(monkeypatch):
    status = Mock(return_value={'state': 'valid', 'last_login_failed': False})
    start = Mock(return_value={'state': 'pending'})
    monkeypatch.setattr(routes.etf_pair_ai_auth, 'status', status)
    monkeypatch.setattr(routes.etf_pair_ai_auth, 'start', start)

    assert routes.etf_pair_ai_auth_status(Response(), 'Bearer ignored', 'other-owner', 'ignored-key') == {
        'state': 'valid', 'last_login_failed': False,
    }
    assert routes.etf_pair_ai_auth_start(Response(), 'Bearer ignored', 'other-owner', 'ignored-key') == {
        'state': 'pending',
    }
    status.assert_called_once_with('local')
    start.assert_called_once_with('local')
