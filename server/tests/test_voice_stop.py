import pytest

from app.hub import IDLE, PLAY
from tests.test_service import say, wait

pytest_plugins = ["tests.test_service"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "暂停",
        "暂停一下",
        "先停下",
        "别播了",
        "可以暂停吗",
        "帮我暂停",
        "我在暂停",
        "把故事暂停一下",
        "停",
        "结束",
        "晚安",
    ],
)
async def test_voice_stop_during_story(room, text):
    h, (a, *_) = room
    await say(h, a, "开启睡前模式")
    await wait(a, PLAY)
    await say(h, a, text)
    await wait(a, IDLE)
    assert a.story is None


@pytest.mark.asyncio
async def test_goodnight_story_request_does_not_stop(room):
    h, (a, *_) = room
    await say(h, a, "讲一个晚安故事")
    await wait(a, PLAY)
    assert a.story


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["不要暂停", "为什么暂停了", "先别停"])
async def test_voice_question_or_negation_does_not_stop(room, text):
    h, (a, *_) = room
    await say(h, a, "开启睡前模式")
    await wait(a, PLAY)
    first = a.story
    await say(h, a, text)
    await wait(a, PLAY)
    assert a.story == first
