import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from scripts.option_strategy_browser_fixture import OWNER, TOKEN, make_handler, seed


@pytest.fixture
def fixture_api(tmp_path):
    root = tmp_path / "disposable-data"
    handler = make_handler(root, seed(root), tmp_path / "requests.jsonl", 3021)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_fixture_uses_read_only_owner_scoped_snapshots(fixture_api):
    root, base = fixture_api
    before = {str(path): path.read_bytes() for path in root.rglob("*.json")}
    request = Request(f"{base}/agent-strategy-lab/workspace-snapshot?instance=1dte",
                      headers={"Authorization": f"Bearer {TOKEN}"})
    with urlopen(request, timeout=5) as response:
        snapshot = json.load(response)
    assert snapshot["owner_id"] == OWNER
    assert snapshot["read_only"] is True
    assert snapshot["canonical"]["deployment_status"] == "running_current"
    assert before == {str(path): path.read_bytes() for path in root.rglob("*.json")}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_fixture_rejects_every_strategy_mutation(fixture_api, method):
    root, base = fixture_api
    before = {str(path): path.read_bytes() for path in root.rglob("*.json")}
    request = Request(f"{base}/agent-strategy-lab/plan-config/draft?instance=0dte", method=method,
                      data=b"{}", headers={"Authorization": f"Bearer {TOKEN}"})
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 405
    assert before == {str(path): path.read_bytes() for path in root.rglob("*.json")}
