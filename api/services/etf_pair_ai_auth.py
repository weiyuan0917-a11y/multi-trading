"""Bridge the same CLI device login used by ETF research; expose no token payloads."""
from __future__ import annotations

import atexit
import json
import subprocess
import threading
from dataclasses import dataclass
from urllib.parse import urlsplit

from api.services.etf_pair_ai import ResearchError, _cli


@dataclass
class _Login:
    owner: str
    process: subprocess.Popen
    url: str | None = None
    failed: bool = False


_lock = threading.RLock()
_login: _Login | None = None
_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _official_url(line: str) -> str | None:
    url = line.strip()
    if not url.startswith('https://') or len(url) > 2048 or any(c.isspace() or c in '\\<>' for c in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        if parts.username is not None or parts.password is not None or parts.port not in (None, 443):
            return None
    except ValueError:
        return None
    if any(host == domain or host.endswith('.' + domain) for domain in ('longbridge.com', 'longbridge.cn')):
        return url
    return None


def _token_state() -> str:
    try:
        p = subprocess.run([_cli(), '--format', 'json', 'auth', 'status'], stdin=subprocess.DEVNULL,
                           capture_output=True, encoding='utf-8', errors='replace', timeout=12, creationflags=_flags)
        if p.returncode == 0:
            value = json.loads(p.stdout)['token']['status']
            if value in {'valid', 'not_found', 'expired', 'refresh_pending', 'decrypt_failed'}:
                return value
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        pass
    raise ResearchError(503, '无法读取长桥登录状态，请检查本机长桥 CLI 和网络。')


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass  # Already exited.


def _watch(job: _Login) -> None:
    # Enforce a real deadline even if the CLI never prints a URL/EOF.
    timeout = threading.Timer(330, _stop, args=(job.process,))
    timeout.daemon = True
    timeout.start()
    try:
        with job.process.stdout as stream:
            for line in stream:
                url = _official_url(line)
                if url:
                    with _lock:
                        job.url = url
                    break
            # Drain without retaining/logging CLI output.
            for _ in stream:
                pass
    finally:
        rc = job.process.wait()
        timeout.cancel()
        with _lock:
            global _login
            job.url = None
            job.failed = rc != 0
            if _login is job and not job.failed:
                _login = None


def _pending(job: _Login, owner: str) -> dict:
    if job.owner != owner:
        raise ResearchError(409, '本机已有其他用户的授权流程，请稍后重试。')
    return {'state': 'pending', 'verification_url': job.url}


def status(owner: str) -> dict:
    with _lock:
        if _login is not None and not _login.failed:
            return _pending(_login, owner)
        failed = _login is not None and _login.owner == owner
    return {'state': _token_state(), 'last_login_failed': failed}


def start(owner: str) -> dict:
    global _login
    with _lock:
        if _login is not None and not _login.failed:
            return _pending(_login, owner)
        try:
            proc = subprocess.Popen([_cli(), 'auth', 'login'], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                    encoding='utf-8', errors='replace', creationflags=_flags)
        except OSError as exc:
            raise ResearchError(503, '无法启动本机长桥授权程序。') from exc
        _login = _Login(owner, proc)
        threading.Thread(target=_watch, args=(_login,), daemon=True).start()
        return _pending(_login, owner)


@atexit.register
def _cleanup() -> None:
    with _lock:
        if _login is not None:
            _stop(_login.process)
