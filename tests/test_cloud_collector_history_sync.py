from __future__ import annotations

from pathlib import Path

from api.services import cloud_collector_status_service as service


def test_sync_option_history_writes_local_manifest(tmp_path: Path, monkeypatch) -> None:
    def fake_get(base_url: str, path: str, *, params=None, timeout=None):
        params = params or {}
        if path == "/cache/status":
            return {
                "option_files": [
                    {"underlying": "QQQ.US", "expiry": "2026-07-01"},
                    {"underlying": "QQQ.US", "expiry": "2026-07-02"},
                ]
            }, None, 1
        if path == "/collector/options/history-file":
            expiry = str(params["expiry"])
            return {
                "data": {
                    "meta": {"underlying": "QQQ.US", "expiry": expiry, "kline": "1m"},
                    "symbols": {
                        f"QQQ{expiry.replace('-', '')[2:]}C700000.US": [
                            {"date": f"{expiry}T09:30:00-04:00", "close": 1.2}
                        ]
                    },
                }
            }, None, 1
        if path == "/internal/longport/history-bars":
            return {
                "symbol": "QQQ.US",
                "kline": "1m",
                "days": 180,
                "source": "qqq_cloud_collector",
                "items": [
                    {"date": "2026-07-01T13:30:00+00:00", "open": 700.0},
                    {"date": "2026-07-02T13:30:00+00:00", "open": 701.0},
                ],
            }, None, 1
        raise AssertionError(path)

    monkeypatch.setattr(service, "_configured_base_url", lambda: ("http://collector.test", "QQQ_CLOUD_COLLECTOR_BASE_URL"))
    monkeypatch.setattr(service, "_json_get", fake_get)

    result = service.sync_option_history_to_local(root=tmp_path, max_days=60)

    assert result["ok"] is True
    assert result["downloaded_days"] == 2
    summary = service.get_local_option_history_summary(tmp_path)
    assert summary["days"] == 2
    assert summary["option_symbol_count"] == 2
    assert summary["bar_count"] == 2
    assert (tmp_path / "data" / "qqq_0dte" / "real_option_history" / "manifest.json").is_file()
    assert result["underlying_sync"]["date_range"] == ["2026-07-01", "2026-07-02"]
    assert (tmp_path / "data" / "klines" / "QQQ_US__1m__d180.json").is_file()

    repeated = service.sync_option_history_to_local(root=tmp_path, max_days=60)
    assert repeated["downloaded_days"] == 0
    assert repeated["already_present_days"] == 2
    assert service.get_local_option_history_summary(tmp_path)["days"] == 2
