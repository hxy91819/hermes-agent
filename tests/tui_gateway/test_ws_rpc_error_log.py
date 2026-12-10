import asyncio
import json
import logging
import time

import pytest

from tui_gateway import ws as ws_mod


@pytest.mark.parametrize(
    ("method", "logged_method", "code"),
    [("prompt.submit", "prompt.submit", 4001), ("invalid\nprivate-method", "<unknown>", -32601)],
)
def test_ws_logs_only_rpc_error_metadata_without_changing_the_reply(
    monkeypatch, caplog, method, logged_method, code
):
    frames = []
    injected_error = {"code": code, "message": "private-error", "data": {"text": "private-data"}}
    request = {
        "jsonrpc": "2.0", "id": "private-id", "method": method, "params": {"text": "private-prompt"},
    }
    expected_reply = {"jsonrpc": "2.0", "id": request["id"], "error": injected_error}
    inbound = iter((request, {"jsonrpc": "2.0", "id": "heartbeat", "method": "gateway.ping"}))

    async def fail_dispatch(_authority, _request, _method, _transport):
        return expected_reply

    monkeypatch.setattr(ws_mod, "_dispatch_request", fail_dispatch)
    monkeypatch.setattr(ws_mod, "_start_backend_liveness", lambda: None)

    class FakeWS:
        async def accept(self):
            pass

        async def send_text(self, line):
            frames.append(json.loads(line))

        async def receive_text(self):
            frame = next(inbound, None)
            if frame is None:
                raise ws_mod._WebSocketDisconnect()
            return json.dumps(frame)

        async def close(self):
            pass

    started = time.time()
    with caplog.at_level(logging.WARNING, logger=ws_mod.__name__):
        asyncio.run(ws_mod.handle_ws(FakeWS()))

    assert next(frame for frame in frames if frame.get("id") == request["id"]) == expected_reply
    assert next(frame for frame in frames if frame.get("id") == "heartbeat")["result"] == {"ok": True}
    records = [record for record in caplog.records if record.name == ws_mod.__name__]
    assert [record.getMessage() for record in records] == [
        f"ws rpc failed method={logged_method} code={code}"
    ]
    assert started <= records[0].created <= time.time()
