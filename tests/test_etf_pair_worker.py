from __future__ import annotations

import threading
import time

import pytest

from api.etf_pair_worker import EtfPairWorkerManager, report_pair_progress


class FakeService:
    def __init__(self):
        self.config = {
            "pair_mode": True,
            "pair_trading": {
                "enabled": True,
                "pairs": {"semi": {"market": "us", "long_symbol": "SOXL.US", "short_symbol": "SOXS.US", "enabled": True}},
            },
        }
        self.scans: list[str] = []

    def get_config(self):
        return self.config

    def run_scan_once(self, *, market: str, pair_only: bool):
        assert pair_only is True
        self.scans.append(market)
        return {"ok": True, "market": market}


def test_worker_requires_enabled_pair_pool():
    service = FakeService()
    service.config["pair_trading"]["enabled"] = False
    worker = EtfPairWorkerManager(lambda _owner: service)
    with pytest.raises(ValueError, match="etf_pair_strategy_disabled_or_empty"):
        worker.start("alice")
    assert worker.status("alice")["running"] is False


def test_worker_runs_pair_scans_and_can_stop():
    service = FakeService()
    worker = EtfPairWorkerManager(lambda _owner: service, interval_seconds=5)
    started = worker.start("Alice")
    assert started["ok"] is True
    deadline = time.time() + 2
    while not service.scans and time.time() < deadline:
        time.sleep(0.01)
    assert service.scans == ["us"]
    stopped = worker.stop("alice")
    assert stopped["ok"] is True
    assert stopped["status"]["running"] is False


@pytest.mark.parametrize("fail", [False, True])
def test_first_scan_reports_progress_while_blocked_and_clears_it(fail):
    service = FakeService()
    entered, release = threading.Event(), threading.Event()

    def scan(**kwargs):
        report_pair_progress("history", kline="5m", symbol="SOXL.US")
        entered.set()
        assert release.wait(3)
        if fail:
            raise RuntimeError("history unavailable")
        return {"ok": True}

    service.run_scan_once = scan
    worker = EtfPairWorkerManager(lambda _: service)
    worker.start("alice")
    try:
        assert entered.wait(2)
        first = worker.status("alice")
        assert first["last_scan_summary"] is None
        assert first["scan_progress"] == dict(market="us", stage="history", kline="5m", symbol="SOXL.US",
                                              elapsed_seconds=first["scan_progress"]["elapsed_seconds"])
        assert first["scan_progress"]["elapsed_seconds"] >= 0
        assert not worker.status("bob").get("scan_progress")
    finally:
        release.set()
        end = worker.stop("alice")["status"]
    assert end["scan_progress"] is None
    assert end["last_error"] == ("history unavailable" if fail else None)
    assert end["last_scan_summary"] == (None if fail else {"ok": True})
