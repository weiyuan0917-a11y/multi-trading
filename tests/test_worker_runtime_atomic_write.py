import json

from api import auto_trader_worker as stock_worker
from api import qqq_0dte_live_worker as qqq_worker


def _assert_runtime_replace_is_atomic(monkeypatch, tmp_path, worker, payload, prepare=None):
    runtime_file = tmp_path / "runtime.json"
    previous = {"generation": "previous", "worker_running": True}
    runtime_file.write_text(json.dumps(previous), encoding="utf-8")
    monkeypatch.setattr(worker, "RUNTIME_FILE", str(runtime_file))

    if prepare:
        prepare(monkeypatch, worker)

    replace = worker.os.replace
    observed = {}

    def assert_previous_document_then_replace(source, destination):
        observed["before_replace"] = json.loads(runtime_file.read_text(encoding="utf-8"))
        replace(source, destination)

    monkeypatch.setattr(worker.os, "replace", assert_previous_document_then_replace)
    worker._write_runtime(payload, force=True)

    assert observed["before_replace"] == previous
    published = json.loads(runtime_file.read_text(encoding="utf-8"))
    for key, value in payload.items():
        assert published[key] == value
    assert not list(tmp_path.glob("*.tmp"))


def test_stock_runtime_write_keeps_previous_document_readable(monkeypatch, tmp_path):
    _assert_runtime_replace_is_atomic(
        monkeypatch,
        tmp_path,
        stock_worker,
        {"generation": "current", "worker_running": True},
    )


def test_qqq_runtime_write_keeps_previous_document_readable(monkeypatch, tmp_path):
    def prepare(monkeypatch, worker):
        monkeypatch.setattr(worker, "_worker_account_context", lambda: {})
        monkeypatch.setattr(worker, "_runtime_realtime_push_fields", lambda: {})

    _assert_runtime_replace_is_atomic(
        monkeypatch,
        tmp_path,
        qqq_worker,
        {"generation": "current", "worker_running": True},
        prepare,
    )
