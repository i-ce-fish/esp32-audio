"""No external connection or audio generation: replay protocol events with zero buffers."""

import json
from array import array

import httpx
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
    urls = []

    def connect(url, **kw):
        urls.append(url)
        return ws

    monkeypatch.setattr(cloud.websockets, "connect", connect)
    provider = cloud.Cloud()

    async def frames():
        yield bytes(640)

    assert await provider.recognize(frames()) == "打电话"
    assert urls[-1] == cloud.ASR_URL
    assert ws.sent[1] == bytes(640)
    assert ws.sent[-1]["header"]["action"] == "finish-task"
    ws.sent.clear()
    assert [
        len(b)
        async for b in provider.speak({"voice": "authorized-test", "rate": 0.8}, "test")
    ] == [16000, 4000]
    assert urls[-1] == cloud.TTS_URL
    assert ws.sent[0]["payload"]["model"] == cloud.TTS_MODEL
    assert ws.sent[0]["payload"]["parameters"]["voice"] == "authorized-test"
    assert ws.sent[0]["payload"]["parameters"]["volume"] == 100
    assert ws.sent[1]["payload"]["input"]["text"] == "test"
    ws.sent.clear()
    with pytest.raises(ValueError):
        async for _ in provider.speak({"voice": "", "rate": 1}, "test"):
            pytest.fail("No voice fallback allowed")
    assert not ws.sent


@pytest.mark.asyncio
async def test_free_edge_voice(monkeypatch):
    seen = {}

    class Communicate:
        def __init__(self, text, voice, **kw):
            seen.update(text=text, voice=voice, **kw)

        async def stream(self):
            yield {"type": "audio", "data": b"mp3"}
            yield {"type": "WordBoundary"}

    class Decoded:
        samples = array("h", [1] * 12000)

    monkeypatch.setattr(cloud.edge_tts, "Communicate", Communicate)
    monkeypatch.setattr(cloud.miniaudio, "decode", lambda *a, **kw: Decoded())
    provider = cloud.Cloud()
    assert provider.speak_ready({"voice": "edge:test"})

    async def frames():
        return [b async for b in provider.speak({"voice": "edge:test", "rate": 0.8}, "你好")]

    assert [len(b) for b in await frames()] == [16000, 8000]
    assert seen == dict(
        text="你好", voice="test", rate="-20%", volume="+0%"
    )


@pytest.mark.asyncio
async def test_free_local_voice(monkeypatch, tmp_path):
    seen = {}

    class Voice:
        def synthesize(self, text, syn_config=None):
            seen.update(text=text, config=syn_config)
            yield type(
                "Chunk",
                (),
                dict(audio_int16_bytes=bytes(16000), sample_rate=16000),
            )

    monkeypatch.setattr(cloud.PiperVoice, "load", lambda path: Voice())
    (tmp_path / "fake.onnx").write_bytes(b"model")
    provider = cloud.Cloud()
    provider.piper_dir = tmp_path
    assert provider.speak_ready({"voice": "piper:fake"})

    async def frames():
        return [
            b
            async for b in provider.speak(
                {"voice": "piper:fake", "rate": 2.0}, "你好"
            )
        ]

    result = await frames()
    assert result == [bytes(16000)]
    assert seen["text"] == "你好"
    assert seen["config"].length_scale == 0.5


@pytest.mark.asyncio
async def test_chat_gateway(monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "unit-test")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        lines = "".join(
            "data: "
            + json.dumps({"choices": [{"delta": {"content": text}}]})
            + "\n\n"
            for text in ("晚安，", "好梦。", "明天见")
        )
        return httpx.Response(200, text=lines + "data: [DONE]\n\n")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        cloud.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    provider = cloud.Cloud()
    assert provider.chat_ready
    d = dict(model="deepseek-v4.1-flash", persona="测试", memory="")
    assert [v async for v in provider.chat(d, "晚安", [])] == ["晚安，好梦。", "明天见"]
    assert seen["url"] == cloud.MODEL_URL
    assert seen["auth"] == "Bearer unit-test"
    assert seen["body"]["model"] == "deepseek-v4.1-flash"
    assert seen["body"]["stream"] is True
    assert seen["body"]["thinking"] == {"type": "disabled"}
    assert "enable_thinking" not in seen["body"]

    monkeypatch.delenv("MODEL_KEY")
    provider = cloud.Cloud()
    assert not provider.chat_ready
    with pytest.raises(ValueError):
        async for _ in provider.chat(d, "晚安", []):
            pytest.fail("Chat without a model key must fail")


@pytest.mark.asyncio
async def test_bedtime_model_and_embeddings(monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "writer")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "vectors")
    monkeypatch.setenv("EMBEDDING_URL", "https://example.org/embeddings")

    def handler(request):
        body = json.loads(request.content)
        if request.url.path.endswith("embeddings"):
            assert request.headers["authorization"] == "Bearer vectors"
            assert body["input"] == ["晨光", "溪流"]
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 1, "embedding": [1, 0]},
                        {"index": 0, "embedding": [0, 1]},
                    ]
                },
            )
        assert request.headers["authorization"] == "Bearer writer"
        assert body["max_tokens"] == 7000 and body["response_format"] == {
            "type": "json_object"
        }
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"content":"小溪"}'}}]}
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        cloud.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    provider = cloud.Cloud()
    assert await provider.embed(["晨光", "溪流"]) == [[0, 1], [1, 0]]
    assert await provider.structured(
        {"model": "deepseek-v4.1-flash"}, "写一篇", {}, 7000
    ) == {"content": "小溪"}


@pytest.mark.asyncio
async def test_recognition_without_final_text(monkeypatch):
    class SilentSocket(Socket):
        async def __aiter__(self):
            yield json.dumps({"header": {"event": "task-started"}})
            yield json.dumps({"header": {"event": "task-finished"}})

    async def frames():
        yield bytes(3200)

    monkeypatch.setenv("DASHSCOPE_API_KEY", "unit-test")
    monkeypatch.setattr(cloud.websockets, "connect", lambda *a, **kw: SilentSocket())
    assert await cloud.Cloud().recognize(frames()) == ""
