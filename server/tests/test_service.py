import asyncio
import os
import sqlite3
import struct
from unittest import mock

import httpx
import pytest
import pytest_asyncio
from app.assistant import budget, due_time
from app.auth import Auth
from app.hub import CALL, HOLD, IDLE, LISTEN, NOTICE, PLAY, RING, Hub
from app.main import create
from app.storage import FREE_VOICE, Storage, now
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.fake_casdoor import finish, make_auth, sign_in, start


class Fake:
    enabled = True
    chat_ready = True
    text = "睡前故事"
    inputs = 0

    def speak_ready(self, d):
        return True

    async def recognize(self, frames):
        self.inputs += 1
        async for _ in frames:
            pass
        return self.text

    async def embed(self, texts):
        return [None] * len(texts)

    async def structured(self, d, task, context, tokens):
        if "选题" not in context:
            title = "新月" if context["近期内容"] else "潮汐"
            return dict(
                candidates=[
                    dict(
                        title=title,
                        summary=title,
                        category="自然" if context["方向"] == "按用户指定主题" else context["方向"],
                        subcategory="夜晚",
                    )
                ]
            )
        return dict(
            **context["选题"],
            content="海浪轻轻拍岸。" * 30,
            review="放慢结尾",
            tags=dict(
                主题=["海"],
                氛围=["宁静"],
                场景=["沙滩"],
                叙述风格=["散文"],
                知识密度="低",
                情节强度="低",
                理解难度="低",
            ),
        )

    async def chat(self, d, text, history):
        yield "海浪轻轻拍岸。"

    async def speak(self, d, text):
        yield bytes(9600)


@pytest_asyncio.fixture
async def room(tmp_path):
    db = Storage(tmp_path / "audio.db")
    await db.open()
    h = Hub(db, Fake())
    users = []
    for i in range(4):
        key = await db.tx(
            db.register, "client1" if i % 2 == 0 else "client2", str(i) * 32
        )
        users.append(await db.tx(h.attach, key, asyncio.Queue(128), "test", i >= 2))

    async def event(s, e, **kw):
        await db.tx(h.event, s, {"id": s.id, "event": e, **kw})

    h.e = event
    try:
        yield h, users
    finally:
        tasks = [t for s in users for t in (s.task, s.asr) if t]
        [t.cancel() for t in tasks]
        await asyncio.gather(*tasks, return_exceptions=True)
        await db.close()


async def bind(h, a, b):
    await h.db.tx(h.db.bind, a.key, b.key)


async def call(h, a, b):
    await h.e(a, "dial")
    assert a.mode == b.mode == RING
    await h.e(b, "dial")
    await h.e(a, "ready")
    await h.e(b, "ready")
    assert a.mode == b.mode == CALL


async def wait(s, mode):
    async with asyncio.timeout(2):
        while s.mode != mode or (mode == PLAY and not s.track):
            await asyncio.sleep(0.001)


async def say(h, s, text):
    h.ai.cloud.text = text
    await h.e(s, "listen")
    await h.binary(s, struct.pack("<I", s.id) + bytes(3200))
    await h.e(s, "finish")


def drain(s):
    items = []
    while not s.out.empty():
        items.append(s.out.get_nowait())
    return items


@pytest.mark.asyncio
async def test_four_endpoints(room):
    h, (a, b, c, d) = room
    db = h.db
    await h.e(a, "dial")
    assert a.mode == NOTICE
    for x, y in [(a, a), (c, c)]:
        with pytest.raises(ValueError):
            await bind(h, x, y)
    await bind(h, a, b)
    await bind(h, c, d)
    with pytest.raises(ValueError):
        await bind(h, a, c)
    await h.e(b, "dial", to=d.key)
    assert not b.call
    await call(h, a, b)
    await call(h, d, c)
    assert c.opus and not a.opus
    for s in (a, b, c, d):
        drain(s)
    for x, y, data in [(a, b, b"00"), (b, a, b"11"), (c, d, b"222"), (d, c, b"333")]:
        await h.binary(x, struct.pack("<I", x.id) + data)
        assert drain(y) == [struct.pack("<I", y.id) + data]
        assert all(not drain(z) for z in (a, b, c, d))
    assert (
        not h.ai.cloud.inputs and len(await db.tx(db.rows, "select * from calls")) == 2
    )
    await db.tx(h.unbind, a.key)
    assert a.mode == b.mode == IDLE and c.mode == CALL


@pytest.mark.asyncio
async def test_reconnect_mixed(room):
    h, (a, _, b, _) = room
    db = h.db
    await bind(h, a, b)
    await call(h, a, b)
    assert not a.opus and not b.opus
    await db.tx(h.detach, a)
    assert b.mode == HOLD
    await db.tx(h.attach, a.key, asyncio.Queue(20), "v1", False)
    assert b.mode == RING
    await h.e(a, "ready")
    await h.e(b, "ready")
    assert a.mode == CALL
    await db.tx(h.detach, b)
    await h.tick(a.call.deadline + 1)
    assert not a.call


@pytest.mark.asyncio
async def test_notes(room):
    h, (a, b, c, d) = room
    db = h.db
    await bind(h, a, b)
    p = (await db.tx(db.peer, a.key))[0]
    ref = db.save(bytes(6400))
    with pytest.raises(ValueError):
        await db.tx(db.message, a.key, p + 1, 0, ref)
    n = await db.tx(db.message, a.key, p, 0, ref)
    await db.tx(db.cancel, a.key, n)
    await db.tx(h.detach, b)
    await db.tx(db.message, a.key, p, now() + 5000, ref)
    await h.tick(now() + 6000)
    await db.tx(h.attach, b.key, asyncio.Queue(16), "v2", True)
    await h.tick(now() + 1000)
    assert b.mode == IDLE
    await h.e(b, "listen")
    await h.tick(now() + 6000)
    assert b.mode == LISTEN
    await h.e(b, "finish")
    await h.tick(now() + 6000)
    assert b.mode == PLAY
    await h.e(b, "ack", seq=1)
    await h.e(b, "ack", seq=1)
    assert b.mode == PLAY
    await h.e(b, "ack", seq=3)
    assert b.mode == PLAY
    await h.e(b, "ack", seq=5)
    await h.tick(now() + 6000)
    assert b.mode == IDLE
    await db.tx(db.message, b.key, p, 0, ref)
    await db.tx(h.unbind, a.key)
    await bind(h, a, c)
    assert [
        r["state"]
        for r in await db.tx(db.rows, "select state from messages order by id")
    ] == ["cancelled", "played", "revoked"]


@pytest.mark.asyncio
async def test_device_record_no_ai(room):
    h, (a, b, *_) = room
    await bind(h, a, b)
    await h.e(a, "record")
    await h.binary(a, struct.pack("<I", a.id) + bytes(3200))
    await h.e(a, "finish")
    await wait(a, IDLE)
    await h.tick(now() + 1000)
    assert b.mode == PLAY and not h.ai.cloud.inputs
    await h.e(b, "listen")
    assert (await h.db.tx(h.db.one, "select state from messages"))[
        "state"
    ] == "interrupted"


@pytest.mark.asyncio
async def test_story(room):
    h, (a, b, *_) = room
    db = h.db
    await bind(h, a, b)
    await say(h, a, "讲三分钟睡前故事")
    await wait(a, PLAY)
    await h.e(a, "ack")
    await call(h, b, a)
    story = await db.tx(db.one, "select * from stories")
    assert story["elapsed"] == 100 and story["budget"] == 180000
    await h.e(a, "hangup")
    await wait(a, PLAY)
    assert len(a.track.data) == 6400
    await say(h, a, "换个故事，我喜欢海边")
    await wait(a, PLAY)
    replacement = await db.tx(db.one, "select * from stories order by id desc limit 1")
    assert replacement["budget"] == 900000 and replacement["id"] != story["id"]
    assert not await db.tx(db.one, "select * from parts where story=?", story["id"])
    assert (
        "海边" in (await db.tx(db.device, a.key))["memory"]
        and not (await db.tx(db.device, b.key))["memory"]
    )
    await say(h, a, "停止")
    await wait(a, IDLE)
    await say(h, a, "接着讲")
    await wait(a, PLAY)
    assert a.story == replacement["id"]
    await say(h, b, "讲睡前故事")
    await wait(b, PLAY)
    assert not b.story


@pytest.mark.asyncio
async def test_budget_stop(room):
    h, (a, *_) = room
    db = h.db
    await say(h, a, "睡前故事")
    await wait(a, PLAY)
    await db.tx(db.write, "update stories set budget=350")
    for _ in range(3):
        await h.e(a, "ack")
    await wait(a, PLAY)
    assert len(a.track.data) == 1600
    await h.e(a, "ack")
    await wait(a, IDLE)
    assert (await db.tx(db.one, "select elapsed from stories"))["elapsed"] == 350


@pytest.mark.asyncio
async def test_interrupt(room):
    h, (a, b, *_) = room
    await bind(h, a, b)
    await h.e(a, "listen")
    old = a.id
    await h.binary(a, struct.pack("<I", old) + bytes(3200))
    task = a.asr
    await call(h, b, a)
    await h.binary(a, struct.pack("<I", old) + bytes(3200))
    assert task.cancelled() and not a.buf and a.mode == CALL


@pytest.mark.asyncio
async def test_remove(room):
    h, (a, b, *_) = room
    db = h.db
    await bind(h, a, b)
    await call(h, a, b)
    p = (await db.tx(db.peer, a.key))[0]
    await db.tx(db.message, b.key, p, now() + 60000, db.save(bytes(3200)))
    await db.tx(
        db.write, "insert into stories(device,topic) values(?,?)", a.key, "海边"
    )
    await db.tx(db.write, "insert into parts(story,text) values(1,?)", "海浪")
    await db.tx(
        db.write, "insert into turns(device,question,answer) values(?,?,?)", a.key, "q", "a"
    )
    await db.tx(h.remove, a.key)
    assert a.key not in h.users and b.key in h.users
    assert b.mode == IDLE and not b.call and not a.call
    for q in (
        "select * from devices where id=?",
        "select * from stories where device=?",
        "select * from parts where story in (select id from stories where device=?)",
        "select * from turns where device=?",
        "select * from calls where caller=? or callee=?",
        "select * from pairs where a=? or b=?",
        "select * from messages where sender=? or recipient=?",
        "select * from logs where device=?",
    ):
        assert await db.tx(db.rows, q, *([a.key] * q.count("?"))) == []
    assert await db.tx(db.one, "select * from logs where device is null and event like '删除设备%'")
    await db.tx(h.detach, a)
    assert a.key not in h.users
    with pytest.raises(ValueError):
        await db.tx(h.remove, a.key)


def test_timers():
    assert (
        budget("讲故事") == 900000
        and budget("六十分钟") == 1500000
        and budget("十二分钟") == 720000
    )
    assert (
        due_time("明天晚上八点半", 0) == 131400000 and due_time("十分钟后", 0) == 600000
    )
    with pytest.raises(ValueError):
        due_time("定时留言")


@pytest.fixture
def api(tmp_path):
    ui, gw = create(tmp_path / "test.db", make_auth(), Fake())
    ui.mount("/ws", gw)
    with TestClient(ui) as c:
        assert sign_in(c).status_code == 303
        yield c


def register(c, role="client1"):
    p = c.post("/register", json={"role": role}).json()
    return p["id"], {
        "Authorization": "Bearer " + p["token"],
        "X-Role": role,
        "X-Version": "1",
    }


def test_auth(api):
    k, h = register(api)
    assert TestClient(api.app).get("/state", headers=h).status_code == 401
    for override in [
        {"Origin": "x"},
        {"X-Role": "client2"},
        {"X-Protocol": "3"},
        {"X-Protocol": "2"},
        {"Authorization": "Bearer bad"},
    ]:
        with (
            pytest.raises(WebSocketDisconnect),
            api.websocket_connect("/ws/device", headers=h | override),
        ):
            pass
    with api.websocket_connect("/ws/device", headers=h) as w:
        assert w.receive_json()["volume"] == 45 and w.receive_json()["id"] % 256 == 0


def test_casdoor_login(tmp_path):
    ui, _ = create(tmp_path / "test.db", make_auth())
    with TestClient(ui) as c:
        assert c.get("/", follow_redirects=False).status_code == 302
        assert c.get("/state").status_code == 401
        assert c.post("/register", json={"role": "client1"}).status_code == 401
        state = start(c)
        assert finish(c, "wrong", "ok").status_code == 403
        assert (
            c.get(
                "/auth/callback",
                params={"code": "ok", "state": state, "iss": "https://evil.example"},
            ).status_code
            == 403
        )
        r = finish(c, state, "other")
        assert r.status_code == 403 and "libinyu" in r.text and "someone" not in r.text
        assert c.get("/state").status_code == 401
        state = start(c)
        r = finish(c, state)
        cookie = r.headers["set-cookie"].lower()
        assert r.status_code == 303 and "httponly" in cookie and "samesite=lax" in cookie
        assert c.get("/state").json()["user"] == "libinyu"
        assert c.get("/", follow_redirects=False).status_code == 200
        assert finish(c, state).status_code == 403
        assert (
            c.post(
                "/register",
                json={"role": "client1"},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )
        assert (
            c.post(
                "/register",
                json={"role": "client1"},
                headers={"Origin": "http://testserver"},
            ).status_code
            == 201
        )
        assert c.post("/auth/logout").status_code == 200
        assert c.get("/state").status_code == 401


def test_casdoor_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("CASDOOR_ALLOWED_USER", "libinyu, nana, ")
    auth = make_auth()
    ui, _ = create(tmp_path / "test.db", auth)
    with TestClient(ui) as c:
        assert sign_in(c, "other").status_code == 403
        assert c.get("/state").status_code == 401
        for code, user in (("ok", "libinyu"), ("nana", "nana")):
            assert sign_in(c, code).status_code == 303
            assert c.get("/state").json()["user"] == user
            assert c.post("/auth/logout").status_code == 200
    with pytest.raises(ValueError):
        auth.identify({"name": "nana"})

    monkeypatch.setenv("CASDOOR_ALLOWED_USER", " , ")
    with pytest.raises(ValueError):
        make_auth().identify({"preferred_username": "nana"})


def test_casdoor_unavailable(tmp_path):
    def down(request):
        raise httpx.ConnectError("offline")

    auth = make_auth(transport=httpx.MockTransport(down))
    ui, _ = create(tmp_path / "test.db", auth)
    with TestClient(ui) as c:
        assert c.get("/auth/login", follow_redirects=False).status_code == 502


def test_casdoor_unconfigured(tmp_path):
    with mock.patch.dict(os.environ, {}, clear=True):
        ui, _ = create(tmp_path / "test.db", Auth())
    with TestClient(ui) as c:
        for r in (
            c.get("/", follow_redirects=False),
            c.get("/auth/login", follow_redirects=False),
            c.get("/state"),
            c.post("/register", json={"role": "client1"}),
        ):
            assert r.status_code == 503


def test_config(api):
    k, h = register(api)
    register(api)
    p = next(x for x in api.get("/state").json()["devices"] if x["id"] == k)
    p.update(model="test", voice="voice", wake=4)
    p.pop("pair")
    assert api.post("/config", json=p).status_code == 200
    devices = api.get("/state").json()["devices"]
    assert sum(x["model"] == "test" for x in devices) == 1
    assert next(x for x in devices if x["id"] == k)["wake"] == 4


def test_story_prompt_config(api):
    first, _ = register(api)
    other, _ = register(api)
    client2, _ = register(api, "client2")
    path = f"/story-prompts/{first}"
    initial = api.get(path).json()
    assert initial["values"] == dict(pitch_prompt=None, write_prompt=None)
    assert all(initial["defaults"].values())
    assert TestClient(api.app).get(path).status_code == 401
    assert api.get(f"/story-prompts/{client2}").status_code == 404

    pitch = "第一段\n\n" + "🌙" * 4000 + "\n  最后一段  "
    prompts = dict(id=first, pitch_prompt=pitch, write_prompt="用自然口语。")
    assert TestClient(api.app).post("/story-prompts", json=prompts).status_code == 401
    assert api.post("/story-prompts", json=prompts).status_code == 200
    saved = api.get(path).json()["values"]
    assert saved == dict(pitch_prompt=pitch, write_prompt="用自然口语。")
    assert api.get(f"/story-prompts/{other}").json()["values"] == initial["values"]
    for bad in (dict(id=client2), dict(write_prompt=42), dict(write_prompt="甲" * 12001)):
        assert api.post("/story-prompts", json=prompts | bad).status_code == 400
    assert api.get(path).json()["values"] == saved
    reset = prompts | dict(
        pitch_prompt=" \n", write_prompt=initial["defaults"]["write_prompt"]
    )
    assert api.post("/story-prompts", json=reset).status_code == 200
    assert api.get(path).json() == initial


def test_wake_defaults(api):
    first, _ = register(api)
    second, _ = register(api, "client2")
    devices = {x["id"]: x for x in api.get("/state").json()["devices"]}
    assert devices[first]["wake"] == 3
    assert devices[second]["wake"] == 4
    assert devices[second]["voice"] == FREE_VOICE
    assert devices[second]["voice"] != devices[first]["voice"]


def test_delete(api):
    k, h = register(api)
    other, _ = register(api)
    with api.websocket_connect("/ws/device", headers=h) as w:
        w.receive_json()
        w.receive_json()
        assert api.post("/delete", json={"id": k}).status_code == 200
        with pytest.raises(WebSocketDisconnect):
            while True:
                w.receive_json()
    devices = api.get("/state").json()["devices"]
    assert [d["id"] for d in devices] == [other] and devices[0]["manual"]
    with (
        pytest.raises(WebSocketDisconnect),
        api.websocket_connect("/ws/device", headers=h),
    ):
        pass
    assert api.post("/delete", json={"id": k}).status_code == 400


def test_delete_provisioned(tmp_path):
    with mock.patch.dict(os.environ, {"CLIENT1_TOKEN": "e" * 32}):
        ui, _ = create(tmp_path / "test.db", make_auth())
        with TestClient(ui) as c:
            assert sign_in(c).status_code == 303
            d = c.get("/state").json()["devices"]
            assert len(d) == 1 and not d[0]["manual"]
            r = c.post("/delete", json={"id": d[0]["id"]})
            assert r.status_code == 400 and "手动" in r.json()["error"]
            assert len(c.get("/state").json()["devices"]) == 1


def test_ota(api):
    k, h = register(api)
    h.update({"X-Protocol": "2", "X-Audio": "pcm,opus;16000;20"})
    p = dict(id=k, role="client1", sha="0" * 64, url="https://example.com/fw")
    with api.websocket_connect("/ws/device", headers=h) as w:
        w.receive_json()
        w.receive_json()
        for bad in [
            dict(role="client2"),
            dict(sha="abc"),
            dict(url="http://example.org"),
        ]:
            assert api.post("/ota", json=p | bad).status_code == 400
        assert (
            api.post("/ota", json=p).status_code == 200
            and w.receive_json()["id"] % 256 == 9
            and api.post("/ota", json=p).status_code == 400
        )


@pytest.mark.asyncio
async def test_migration_restore(tmp_path):
    db = Storage(tmp_path / "test.db")
    await db.open()
    raw = bytes(6400)
    for state in ("pending", "playing"):
        await db.tx(
            db.write, "insert into messages(state,audio) values(?,?)", state, raw
        )
    await db.tx(db.write, "insert into parts(offset,audio) values(?,?)", 3200, raw)
    await db.close()
    await db.open()
    await db.convert()
    assert (await db.tx(db.one, "select state from messages where id=2"))[
        "state"
    ] == "unknown"
    assert isinstance((await db.tx(db.one, "select audio from parts"))["audio"], str)
    await db.convert(True)
    await db.close()
    with sqlite3.connect(db.path) as c:
        assert (
            c.execute("select offset,audio from parts").fetchone() == (3200, raw)
            and c.execute("select audio from messages where id=1").fetchone()[0] == raw
        )


@pytest.mark.asyncio
async def test_voice_dial_and_record(room):
    h, (a, b, *_) = room
    await bind(h, a, b)
    await say(h, a, "打电话。")
    await wait(a, RING)
    assert b.mode == RING
    await h.e(b, "hangup")
    await say(h, b, "明天晚上八点发留言")
    await wait(b, 3)
    assert b.due > now()
    await h.binary(b, b.id.to_bytes(4, "little") + bytes(3200))
    await h.e(b, "finish")
    await wait(b, IDLE)
    await say(h, b, "取消留言")
    await wait(b, PLAY)
    assert (await h.db.tx(h.db.one, "select state from messages"))[
        "state"
    ] == "cancelled"


@pytest.mark.asyncio
async def test_export(tmp_path):
    from app.backup import export

    db = Storage(tmp_path / "test.db")
    await db.open()
    raw = bytes(3200)
    ref = db.save(raw)
    extra = db.save(bytes(2100))
    await db.tx(db.write, "insert into parts(audio,offset) values(?,320)", ref)
    await db.collect_unused()
    assert not (db.audio / extra).exists() and db.load(ref) == raw
    dest = tmp_path / "export.db"
    with pytest.raises(BlockingIOError):
        export(db.path, dest)
    await db.close()
    export(db.path, dest)
    with sqlite3.connect(dest) as c:
        assert c.execute("select audio,offset from parts").fetchone() == (raw, 320)
    with pytest.raises(FileExistsError):
        export(db.path, dest)


def test_ota_legacy_blocked(api):
    k, h = register(api)
    with api.websocket_connect("/ws/device", headers=h) as w:
        w.receive_json()
        w.receive_json()
        assert (
            api.post(
                "/ota",
                json=dict(
                    id=k, role="client1", url="https://example.org/fw", sha="0" * 64
                ),
            ).status_code
            == 400
        )


@pytest.mark.asyncio
async def test_empty_recognition_prompts_then_accepts_story(room):
    h, (a, *_) = room
    spoken = []

    async def speak(d, text):
        spoken.append(text)
        yield bytes(3200)

    h.ai.cloud.speak = speak
    await say(h, a, "  ")
    await wait(a, PLAY)
    assert spoken == ["没听清，请重新唤醒我再说一遍。"]
    assert not await h.db.tx(h.db.one, "select id from stories")
    log = await h.db.tx(h.db.one, "select event from logs order by id desc limit 1")
    assert log["event"] == "语音识别为空，时长 100 ms，峰值 0"
    await h.e(a, "ack")
    await wait(a, IDLE)
    await say(h, a, "给我讲个故事")
    await wait(a, PLAY)
    assert a.track.part and spoken[-1].startswith("海浪")
