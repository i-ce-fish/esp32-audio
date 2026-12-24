"""No external connection or audio generation: replay protocol events with zero buffers."""

import json

import pytest

from app import cloud


class Socket:
    def __init__(self):
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def send(self, data):
        self.sent.append(json.loads(data) if isinstance(data, str) else data)

    async def __aiter__(self):
        yield json.dumps({"header": {"event": "task-started"}})
        if self.sent[0]["payload"]["task"] == "asr":
            for final in (False, True):
                yield json.dumps(
                    {
                        "header": {"event": "result-generated"},
                        "payload": {
                            "output": {
                                "sentence": {"text": "打电话", "sentence_end": final}
                            }
                        },
                    }
                )
        else:
            yield bytes(20000)
        yield json.dumps({"header": {"event": "task-finished"}})


@pytest.mark.asyncio
async def test_streaming_provider(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "unit-test")
    ws = Socket()
    monkeypatch.setattr(cloud.websockets, "connect", lambda *a, **kw: ws)
    provider = cloud.Cloud()

    async def frames():
        yield bytes(640)

    assert await provider.recognize(frames()) == "打电话"
    assert ws.sent[1] == bytes(640)
    assert ws.sent[-1]["header"]["action"] == "finish-task"
    ws.sent.clear()
    assert [
        len(b)
        async for b in provider.speak({"voice": "authorized-test", "rate": 0.8}, "test")
    ] == [16000, 4000]
    assert ws.sent[0]["payload"]["parameters"]["voice"] == "authorized-test"
    assert ws.sent[1]["payload"]["input"]["text"] == "test"
    ws.sent.clear()
    with pytest.raises(ValueError):
        async for _ in provider.speak({"voice": "", "rate": 1}, "test"):
            pytest.fail("No voice fallback allowed")
    assert not ws.sent
