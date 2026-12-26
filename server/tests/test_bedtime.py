import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest

from app import bedtime, interests
from app.hub import IDLE, NOTICE, PLAY
from app.storage import Storage
from migrations.versions.v1 import DDL
from tests.test_service import say, wait

pytest_plugins = ["tests.test_service"]


def record(feedback=0, explored=0):
    return {
        "metadata": json.dumps(
            {
                "title": "潮汐",
                "summary": "月亮和海水",
                "category": "自然",
                "subcategory": "海洋",
                "tags": {"主题": ["海"], "叙述风格": ["童话"], "知识密度": "低"},
            }
        ),
        "feedback": feedback,
        "explored": explored,
        "vector": "[1,0]",
        "review": "降低密度",
    }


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
    explore, context = bedtime.strategy([record(4)], True)
    assert not explore
    assert context["偏好分数"] == {
        "主题=海": 1,
        "领域=自然": 0.25,
        "分支=自然/海洋": 0.5,
    }
    assert context["近期内容"] == [
        {"title": "潮汐", "category": "自然", "subcategory": "海洋"}
    ]
    assert "创作经验" not in context
    for sign in (-1, 1):
        scores = bedtime.Interests([record(sign)] * 20 + [record(-4 * sign)]).scores()
        assert scores["主题=海"] == -0.5 * sign
        assert "降低密度" not in scores


@pytest.mark.asyncio
async def test_semantic_filter():
    cloud = AsyncMock()
    cloud.structured.return_value = {
        "candidates": [
            {"title": t, "summary": t, "category": "自然", "subcategory": "海洋"}
            for t in ("恐怖故事", "潮起潮落", "海星")
        ]
        + [
            {
                "title": "海星王国",
                "summary": "海星历险",
                "category": "虚构故事",
                "subcategory": "童话",
            }
        ]
    }
    cloud.embed.return_value = [[0.99, 0.01], [0, 1]]
    pick, _ = await bedtime.choose(
        cloud, {}, {"方向": "按用户指定主题"}, [record()], False
    )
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
@pytest.mark.parametrize(
    "request_text, client_index, starts_story, specified_topic",
    [
        ("讲一个黑洞科普", 0, True, True),
        ("可以给我讲一篇关于潮汐的科普吗？", 0, True, True),
        ("可以给我讲个科普吗？", 0, True, False),
        ("科普是什么意思？", 0, False, False),
        ("讲一个黑洞科普", 1, False, False),
    ],
)
async def test_science_request(
    room, request_text, client_index, starts_story, specified_topic
):
    h, clients = room
    client = clients[client_index]
    structured = AsyncMock(wraps=h.ai.cloud.structured)
    h.ai.cloud.structured = structured
    await say(h, client, request_text)
    await wait(client, PLAY)
    assert bool(client.story) == starts_story
    if starts_story:
        context = structured.await_args_list[0].args[2]
        assert context["用户指令"] == request_text
        assert (context["方向"] == "按用户指定主题") == specified_topic
    else:
        structured.assert_not_awaited()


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
            insert into devices(id,role,name) values ('a','client1','旧设备');
            insert into stories(device,budget) values ('a',1800000),('b',900000),('a',1800000);
            insert into parts(story,text,offset,audio) values
              (1,'旧篇',0,null),(2,'另一台',0,null),(3,'新篇',2,x'00000000');
        """)
    db = Storage(path)
    await db.open()
    try:
        assert (await db.tx(db.device, "a"))["name"] == "旧设备"
        assert await db.tx(db.story_prompts, "a") == {
            "pitch_prompt": None,
            "write_prompt": None,
        }
        assert await db.tx(
            db.rows, "select text,done,offset from parts order by id"
        ) == [
            {"text": "另一台", "done": 1, "offset": 0},
            {"text": "新篇", "done": 0, "offset": 2},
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
async def test_story_generation_uses_device_prompts(room):
    h, (first, _, other, _) = room
    cloud = h.ai.cloud
    cloud.structured = AsyncMock(wraps=cloud.structured)
    await h.db.tx(
        h.db.write,
        "update devices set pitch_prompt=?,write_prompt=? where id=?",
        "偏向自然题材。\n关注季节。",
        "你是睡前专业科普知识助手。\n按题材调整身份、视角和语气。不询问选择。",
        first.key,
    )
    await say(h, first, "讲故事")
    await wait(first, PLAY)
    pitch, writing = (call.args[1] for call in cloud.structured.await_args_list)
    assert "偏向自然题材。\n关注季节。" in pitch and "candidates" in pitch
    assert writing.startswith(
        "你是睡前专业科普知识助手。\n按题材调整身份、视角和语气。不询问选择。"
    )
    assert "tags" in writing
    assert all(
        phrase not in writing
        for phrase in (
            "直接以有趣具体的画面开讲",
            "不报标题",
            "后半逐渐降低信息密度",
            "自然口语适合朗读",
            "允许文学加工",
        )
    )
    assert bedtime.RULES in pitch and bedtime.RULES in writing

    cloud.structured.reset_mock()
    await say(h, other, "讲故事")
    await wait(other, PLAY)
    pitch, writing = (call.args[1] for call in cloud.structured.await_args_list)
    assert bedtime.DEFAULT_PITCH in pitch and bedtime.DEFAULT_WRITE in writing
    assert "大学教师面向大众的科普讲解风格" in pitch
    assert "全篇保持信息密度" in writing
    assert "核心结论" in writing and "原理和证据" in writing


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "levels, expected",
    [
        ({}, ("未评估", "未评估", "未评估")),
        ({"知识密度": "高", "情节强度": "  ", "理解难度": 3}, ("高", "未评估", "未评估")),
    ],
)
async def test_story_plays_with_incomplete_levels(room, levels, expected):
    h, (a, *_) = room
    cloud = h.ai.cloud
    generate = cloud.structured

    async def structured(d, task, context, tokens):
        result = await generate(d, task, context, tokens)
        if "选题" in context:
            for key in bedtime.LEVELS:
                result["tags"].pop(key)
            result["tags"].update(levels)
        return result

    cloud.structured = structured
    await say(h, a, "讲个关于潮汐的科普")
    await wait(a, PLAY)
    assert a.track.part and a.track.data
    row = await h.db.tx(h.db.one, "select metadata from stories where id=?", a.story)
    tags = json.loads(row["metadata"])["tags"]
    assert tuple(tags[key] for key in bedtime.LEVELS) == expected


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


def test_topic_evidence(monkeypatch):
    timestamp = 200 * interests.DAY
    monkeypatch.setattr(interests, "now", lambda: timestamp)
    old = record(4)
    meta = json.loads(old["metadata"])
    meta["tags"]["主题"] = [
        " 潮汐现象 ",
        "潮汐",
        "月球引力",
        "海洋",
        "地球自转",
        "海岸",
    ]
    old.update(metadata=json.dumps(meta), created=timestamp - 90 * interests.DAY)
    scores = interests.Interests([old]).scores()
    assert scores == {
        "领域=自然": 0.125,
        "分支=自然/海洋": 0.25,
        "主题=潮汐": 0.5,
        "主题=月球引力": 0.075,
        "主题=海洋": 0.075,
        "主题=地球自转": 0.075,
    }
    old.update(feedback_at=timestamp - 30 * interests.DAY, feedback=-1)
    assert interests.Interests([old]).scores()["主题=潮汐"] == -0.1
    assert interests.topics({"tags": {"主题": "宇宙黑洞"}}) == ["黑洞"]
    assert interests.topics({}) == []
    repeated = interests.Interests([old] * 30).scores()
    assert repeated["主题=月球引力"] == -0.075
    assert repeated["主题=潮汐"] == -0.5


def test_sampling_keeps_negative_domains(monkeypatch):
    calls = []

    def sample(a, b):
        calls.append((a, b))
        return 0.9 if b > 1 else 0.1

    monkeypatch.setattr(bedtime.random, "betavariate", sample)
    recent = record()
    meta = json.loads(recent["metadata"])
    meta["category"] = "科学"
    recent["metadata"] = json.dumps(meta)
    explore, ctx = bedtime.strategy([recent] * 12 + [record(-1)], True)
    assert explore and ctx["方向"] == "自然"
    assert (1, 1.05) in calls


@pytest.mark.asyncio
async def test_rank_candidates_without_embeddings(monkeypatch):
    cloud = AsyncMock()
    cloud.embed.side_effect = ValueError
    cloud.structured.return_value = {
        "candidates": [
            {
                "title": t,
                "summary": t,
                "category": "自然",
                "subcategory": "海洋",
                "primary_topic": t,
            }
            for t in ("洋流", "海")
        ]
    }
    monkeypatch.setattr(bedtime.random, "betavariate", lambda a, b: a / (a + b))
    pick, vec = await bedtime.choose(cloud, {}, {"方向": "自然"}, [record(4)], False)
    assert pick["title"] == "海" and vec is None
    pick, _ = await bedtime.choose(
        cloud, {}, {"方向": "按用户指定主题"}, [record(4)], False
    )
    assert pick["title"] == "洋流"


@pytest.mark.asyncio
async def test_style_replay_and_similar(room):
    h, (a, _, other, _) = room
    cloud = h.ai.cloud
    cloud.structured = AsyncMock(wraps=cloud.structured)
    await say(h, a, "讲故事")
    await wait(a, PLAY)
    first = a.story

    async def feedback():
        row = await h.db.tx(h.db.one, "select * from stories where id=?", first)
        return row["feedback"], row["feedback_at"]

    await say(h, a, "我不喜欢这种讲法")
    await wait(a, PLAY)
    assert a.story == first and await feedback() == (0, None)
    assert "讲法" not in (await h.db.tx(h.db.device, a.key))["memory"]
    await say(h, a, "重听")
    await wait(a, PLAY)
    code, at = await feedback()
    assert code == 2 and at
    await say(h, a, "再讲一个同类的")
    await wait(a, PLAY)
    assert a.story != first and (await feedback())[0] == 3
    ctx = cloud.structured.await_args_list[-2].args[2]
    assert "围绕海" in ctx["用户指令"] and not ctx["续写前文"]
    assert ctx["偏好分数"]["主题=海"] == 0.5
    await say(h, other, "讲故事")
    await wait(other, PLAY)
    assert not cloud.structured.await_args_list[-2].args[2]["已有主题"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "confirmation, expected", [("海", "海"), ("", "大海"), ("河流", "大海")]
)
async def test_topic_confirmation(confirmation, expected):
    cloud = AsyncMock()
    pitch = {
        "title": "海水为什么是咸的",
        "summary": "盐分的积累",
        "category": "自然",
        "subcategory": "海洋",
        "primary_topic": "大海",
        "related_topics": ["盐度"],
    }
    cloud.structured.side_effect = [
        {"candidates": [pitch]},
        dict(
            **pitch,
            canonical_topic=confirmation,
            content="海水含盐。",
            tags={
                **{key: ["大海"] for key in bedtime.LIST_TAGS},
                **{key: "中" for key in bedtime.LEVELS},
            },
        ),
    ]
    cloud.embed.return_value = [[0.6, 0.8]]
    meta, *_ = await bedtime.compose(
        cloud,
        {"memory": "", "rate": 1},
        {"topic": "讲海洋的故事", "explored": None, "budget": 60000},
        [record()],
        "",
    )
    assert cloud.structured.await_args.args[2]["相近主题"] == ["海"]
    assert meta["primary_topic"] == expected
    assert meta["tags"]["主题"] == [expected, "盐度"]


@pytest.mark.asyncio
async def test_novelty_breaks_tie():
    cloud = AsyncMock()
    cloud.structured.return_value = {
        "candidates": [
            {
                "title": t,
                "summary": t,
                "category": "自然",
                "subcategory": "海洋",
                "primary_topic": "海",
            }
            for t in ("海面高度", "海水颜色")
        ]
    }
    cloud.embed.return_value = [[0.8, 0.6], [0, 1]]
    pick, _ = await bedtime.choose(cloud, {}, {"方向": "自然"}, [record()], False)
    assert pick["title"] == "海水颜色"
