import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest
from app import bedtime
from app.hub import IDLE, NOTICE, PLAY
from app.storage import Storage
from migrations.versions.v1 import DDL
from tests.test_service import say, wait

pytest_plugins = ["tests.test_service"]


def record(feedback=0, explored=0):
    return dict(
        metadata=json.dumps(
            dict(
                title="潮汐",
                summary="月亮和海水",
                category="自然",
                subcategory="海洋",
                tags={"主题": ["海"]},
            )
        ),
        feedback=feedback,
        explored=explored,
        vector="[1,0]",
        review="降低密度",
    )


def test_strategy(monkeypatch):
    monkeypatch.setattr(bedtime.random, "random", lambda: 0.99)
    assert bedtime.strategy([], True)[0]
    explore, ctx = bedtime.strategy(
        [record(), record(explored=None), record(), record()], True
    )
    assert explore and ctx["方向"] != "自然"
    assert not bedtime.strategy([record(explored=1)] * 3, True)[0]
    assert not bedtime.strategy([], False)[0]
    monkeypatch.setattr(bedtime.random, "random", lambda: 0.5)
    assert bedtime.strategy([record()], True)[0]
    assert not bedtime.strategy([record(4)], True)[0]
    for sign in (-1, 1):
        scores = bedtime.preferences([record(sign)] * 20 + [record(-4 * sign)])
        assert scores["主题=海"] == -2 * sign
        assert "降低密度" not in scores


@pytest.mark.asyncio
async def test_semantic_filter():
    cloud = AsyncMock()
    cloud.structured.return_value = dict(
        candidates=[
            dict(title=t, summary=t, category="自然", subcategory="海洋")
            for t in ("恐怖故事", "潮起潮落", "海星")
        ]
    )
    cloud.embed.return_value = [[0.99, 0.01], [0, 1]]
    pick, _ = await bedtime.choose(cloud, {}, {"方向": "自然"}, [record()], False)
    assert pick["title"] == "海星"
    cloud.embed.assert_awaited_once_with(["潮起潮落。潮起潮落", "海星。海星"])


def test_chunks():
    text = "甲" * 60 + "。" + "乙" * 200 + "。"
    chunks = list(bedtime.split_text(text))
    assert chunks[0].endswith("。") and max(map(len, chunks)) <= 96
    assert "".join(chunks) == text


async def finish_track(h, s):
    track = s.track
    while track is s.track:
        await h.e(s, "ack")


async def settle(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_prefetch_question_resume_stop_and_replay(room):
    h, (a, *_) = room
    spoken = []

    async def speak(d, text):
        spoken.append(text)
        yield bytes(9600)

    h.ai.cloud.speak = speak
    await say(h, a, "开启睡前模式")
    await wait(a, PLAY)
    await settle(lambda: len(spoken) == 2)
    assert spoken == ["海浪轻轻拍岸。" * 13] * 2
    first = a.story
    await h.e(a, "ack")
    await say(h, a, "为什么有海浪？")
    await wait(a, PLAY)
    assert spoken[-1] == "海浪轻轻拍岸。"
    await finish_track(h, a)
    await wait(a, PLAY)
    assert len(a.track.data) == 6400 and len(spoken) == 3
    await say(h, a, "停止")
    await wait(a, IDLE)
    assert len(spoken) == 3
    await say(h, a, "接着讲")
    await wait(a, PLAY)
    assert len(a.track.data) == 6400 and len(spoken) == 3
    await finish_track(h, a)
    await wait(a, PLAY)
    await settle(lambda: len(spoken) == 4)
    assert spoken[3] == "海浪轻轻拍岸。" * 4
    await finish_track(h, a)
    await wait(a, PLAY)
    assert len(spoken) == 4
    await finish_track(h, a)
    await wait(a, IDLE)
    row = await h.db.tx(h.db.one, "select * from stories where id=?", first)
    assert (
        row["feedback"] == 0 and row["elapsed"] == 900 and row["review"] == "放慢结尾"
    )
    assert not await h.db.tx(h.db.one, "select id from parts where pcm is not null")
    before = len(spoken)
    await say(h, a, "重讲")
    await wait(a, PLAY)
    assert a.story == first and spoken[before] == "海浪轻轻拍岸。" * 13
    await say(h, a, "我不喜欢，换一个两分钟的")
    await wait(a, PLAY)
    assert a.story != first
    assert (await h.db.tx(h.db.one, "select feedback from stories where id=?", first))[
        "feedback"
    ] == -4
    assert (await h.db.tx(h.db.one, "select budget from stories where id=?", a.story))[
        "budget"
    ] == 120000


@pytest.mark.asyncio
async def test_interrupt_synthesis(room):
    h, (a, *_) = room
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def speak(d, text):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        yield bytes(3200)

    h.ai.cloud.speak = speak
    await say(h, a, "睡前故事")
    await asyncio.wait_for(started.wait(), 2)
    await say(h, a, "停止")
    await wait(a, IDLE)
    assert cancelled.is_set()
    assert not await h.db.tx(h.db.one, "select id from parts where pcm is not null")


@pytest.mark.asyncio
async def test_invalid_replacement_preserves_latest(room):
    h, (a, *_) = room
    await say(h, a, "讲睡前故事")
    await wait(a, PLAY)
    first = a.story
    h.ai.cloud.structured = AsyncMock(return_value={"candidates": []})
    await say(h, a, "换一个")
    await wait(a, NOTICE)
    await say(h, a, "接着讲")
    await wait(a, PLAY)
    assert a.story == first
    assert (await h.db.tx(h.db.one, "select feedback from stories where id=?", first))[
        "feedback"
    ] == -1


@pytest.mark.asyncio
async def test_upgrade(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(DDL)
        conn.executescript("""
            insert into stories(device,budget) values ('a',1800000),('b',900000),('a',1800000);
            insert into parts(story,text,offset,audio) values
              (1,'旧篇',0,null),(2,'另一台',0,null),(3,'新篇',2,x'00000000');
        """)
    db = Storage(path)
    await db.open()
    try:
        assert await db.tx(
            db.rows, "select text,done,offset from parts order by id"
        ) == [
            dict(text="另一台", done=1, offset=0),
            dict(text="新篇", done=0, offset=2),
        ]
        assert (await db.tx(db.one, "select budget from stories where id=3"))[
            "budget"
        ] == 1500000
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_natural_end_feedback_and_sequel(room):
    h, (a, *_) = room
    cloud = h.ai.cloud
    cloud.structured = AsyncMock(wraps=cloud.structured)
    await say(h, a, "讲三分钟睡前故事")
    await wait(a, PLAY)
    first = a.story
    assert cloud.structured.await_args.args[2]["目标字数"] == 540
    for i in range(3):
        await finish_track(h, a)
        await wait(a, PLAY if i < 2 else IDLE)
    assert (await h.db.tx(h.db.one, "select feedback from stories"))["feedback"] == 1
    await say(h, a, "我喜欢刚才的故事")
    await wait(a, PLAY)
    await finish_track(h, a)
    await wait(a, IDLE)
    assert (await h.db.tx(h.db.one, "select feedback from stories"))["feedback"] == 4
    await say(h, a, "续写上一篇")
    await wait(a, PLAY)
    assert a.story != first
    brief = cloud.structured.await_args.args[2]
    assert brief["续写前文"] and "共享记忆" not in brief and "用户指令" not in brief
    assert not await h.db.tx(h.db.one, "select id from parts where story=?", first)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_long_draft_request_count(room, invalid):
    h, (a, *_) = room
    cloud = h.ai.cloud
    generate = cloud.structured
    spoken = []
    manuscript = "雨水落在屋檐下。" * 562 + "夜深了。"
    assert len(manuscript) == 4500

    async def structured(d, task, context, tokens):
        result = await generate(d, task, context, tokens)
        if "选题" in context:
            assert context["目标字数"] == len(manuscript)
            result["content"] = manuscript
            if invalid:
                del result["tags"]["场景"]
        return result

    async def speak(d, text):
        spoken.append(text)
        yield bytes(9600)

    cloud.structured, cloud.speak = structured, speak
    await say(h, a, "讲半小时睡前故事")
    if invalid:
        await wait(a, NOTICE)
        assert not spoken
        return
    await wait(a, PLAY)
    await settle(lambda: len(spoken) == 2)
    parts = await h.db.tx(h.db.rows, "select text,pcm from parts order by id")
    assert "".join(p["text"] for p in parts) == manuscript
    assert len(parts) == 47 and sum(p["pcm"] is not None for p in parts) == 2
    assert spoken == [manuscript[:96]] * 2
    await h.e(a, "ack")
    await h.e(a, "ack")
    assert len(spoken) == 2
    await finish_track(h, a)
    await wait(a, PLAY)
    await settle(lambda: len(spoken) == 3)
    await say(h, a, "停止")
    await wait(a, IDLE)
    assert len(spoken) == 3


@pytest.mark.asyncio
async def test_empty_interruption_restarts_unpublished_story(room):
    h, (a, *_) = room
    started = asyncio.Event()
    generate = h.ai.cloud.structured

    async def blocked(*args):
        started.set()
        await asyncio.Future()

    h.ai.cloud.structured = blocked
    await say(h, a, "给我讲个故事。一分钟的故事。")
    await asyncio.wait_for(started.wait(), 2)
    story = a.story
    h.ai.cloud.structured = generate
    await say(h, a, "")
    await wait(a, PLAY)
    assert a.story == story and a.track.part
    assert await h.db.tx(h.db.rows, "select id,budget from stories") == [
        {"id": story, "budget": 60000}
    ]
    await say(h, a, "停止")
    await wait(a, IDLE)
    assert a.story is None


@pytest.mark.asyncio
async def test_stop_during_generation_never_restarts_on_empty_input(room):
    h, (a, *_) = room
    started = asyncio.Event()

    async def blocked(*args):
        started.set()
        await asyncio.Future()

    h.ai.cloud.structured = AsyncMock(side_effect=blocked)
    await say(h, a, "讲个故事")
    await asyncio.wait_for(started.wait(), 2)
    await say(h, a, "停止")
    await wait(a, IDLE)
    await say(h, a, "")
    await wait(a, PLAY)
    assert not a.track.part and a.story is None
    assert h.ai.cloud.structured.await_count == 1


@pytest.mark.asyncio
async def test_empty_interruption_resumes_unplayed_audio(room):
    h, (a, *_) = room
    await say(h, a, "讲故事")
    await wait(a, PLAY)
    story, part = a.story, a.track.part
    await h.e(a, "ack")
    h.ai.cloud.speak = AsyncMock()
    await say(h, a, "")
    await wait(a, PLAY)
    assert a.story == story and a.track.part == part
    assert len(a.track.data) == 6400
    h.ai.cloud.speak.assert_not_called()
