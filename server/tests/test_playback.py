"""Playback acknowledgement: a lost ack or a lost frame must not stall a track."""

import asyncio
import struct

import pytest
import pytest_asyncio
from app.hub import IDLE, PLAY, RESENDS, STALL, Hub, Track
from app.storage import Storage, now


class Silent:
    enabled = False

    def speak_ready(self, d):
        return False


@pytest_asyncio.fixture
async def room(tmp_path):
    db = Storage(tmp_path / "audio.db")
    await db.open()
    h = Hub(db, Silent())
    users = []
    for i in range(2):
        key = await db.tx(
            db.register, "client1" if i == 0 else "client2", str(i + 1) * 32
        )
        users.append(await db.tx(h.attach, key, asyncio.Queue(64), "test", True))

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


def drain(s):
    items = []
    while not s.out.empty():
        items.append(s.out.get_nowait())
    return items


def frames(s):
    return [x for x in drain(s) if isinstance(x, bytes)]


async def start(h, s, count, msg=1):
    t = Track(bytes(count * 3200), msg=msg)
    await h.db.tx(h.play, s, t)
    return t


async def listen(h, s, t, drop=(), lose=(), seq=0):
    """Play like the firmware: every played frame is acked with a running count.
    drop: frames that never reach the device. lose: acks that never leave it."""
    got = 0
    while s.track is t and (batch := frames(s)):
        for f in batch:
            if s.track is not t:
                break
            assert f[:4] == struct.pack("<I", s.id) and len(f) == 3204
            got += 1
            if got in drop:
                continue
            seq += 1
            if got in lose:
                continue
            await h.e(s, "ack", seq=seq)
    return got, seq


@pytest.mark.asyncio
async def test_in_order(room):
    h, (a, _) = room
    t = await start(h, a, 20)
    assert await listen(h, a, t) == (20, 20)
    assert a.mode == IDLE and a.track is None and t.done.is_set()


@pytest.mark.asyncio
async def test_lost_ack_does_not_stall(room):
    h, (a, _) = room
    t = await start(h, a, 20)
    assert await listen(h, a, t, lose={9}) == (20, 20)
    assert a.mode == IDLE and t.done.is_set() and t.repeats == 0


@pytest.mark.asyncio
async def test_lost_frame_is_resent(room):
    h, (a, _) = room
    t = await start(h, a, 20)
    assert await listen(h, a, t, drop={5}) == (20, 19)
    assert a.mode == PLAY
    await h.tick(now() + STALL + 1)
    assert t.stalls == 1 and t.repeats == 1
    assert await listen(h, a, t, seq=19) == (1, 20)
    assert a.mode == IDLE and t.done.is_set()


@pytest.mark.asyncio
async def test_stale_and_bogus_acks_ignored(room):
    h, (a, _) = room
    t = await start(h, a, 6)
    for seq in (0, 1, 1, "2", 2.0, True, 9999, -1):
        await h.e(a, "ack", seq=seq)
    assert t.ack == 1 and a.mode == PLAY
    await listen(h, a, t)
    assert a.mode == IDLE and t.done.is_set() and t.repeats == 0


@pytest.mark.asyncio
async def test_gives_up_after_fruitless_resends(room):
    h, (a, _) = room
    t = await start(h, a, 20)
    drain(a)
    base = now()
    for i in range(1, RESENDS + 1):
        await h.tick(base + i * (STALL + 1))
        assert t.stalls == i
    sent = t.repeats
    await h.tick(base + (RESENDS + 1) * (STALL + 1))
    assert t.stalls == RESENDS and t.repeats == sent
    await h.tick(base + (RESENDS + 1) * (STALL + 1) + 8001)
    assert a.mode == IDLE and a.track is None


@pytest.mark.asyncio
async def test_message_played_despite_gap(room):
    h, (a, b) = room
    db = h.db
    await db.tx(db.bind, a.key, b.key)
    p = (await db.tx(db.peer, b.key))[0]
    original = b"\x12\x34" * (20 * 1600)
    n = await db.tx(db.message, b.key, p, 0, db.save(original))
    await h.tick(now() + 1000)
    assert a.mode == PLAY and a.track.msg == n
    t = a.track
    assert any(t.data[:5120])
    assert t.data[5120:9600] == bytes(4480)
    assert t.data[9600:] == original
    assert await listen(h, a, t, lose={3}, drop={11}) == (23, 22)
    assert a.mode == PLAY
    await h.tick(now() + STALL + 1)
    assert await listen(h, a, t, seq=22) == (1, 23)
    assert a.mode == IDLE
    assert (await db.tx(db.one, "select state from messages where id=?", n))[
        "state"
    ] == "played"


@pytest.mark.asyncio
async def test_v1_acks_unchanged(room):
    h, (a, _) = room
    await h.db.tx(h.detach, a)
    await h.db.tx(h.attach, a.key, asyncio.Queue(64), "test", False)
    t = await start(h, a, 3)
    for _ in range(3):
        await h.e(a, "ack")
    assert a.mode == IDLE and t.ack == 3
