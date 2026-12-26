import asyncio
import json
import re

from . import bedtime, interests
from .storage import now, require

STYLE = re.compile(
    r"讲法|讲得|讲的[很好不]|讲述方式|好听|表达方式|"
    r"(?:喜欢|讨厌|不想听).{0,6}(?:语速|声音|音色|口音)"
)
SIMILAR_REQUEST = re.compile(
    r"(?:讲|来|听|换).{0,8}(?:同类|类似|同样主题|同一主题|这种类型)"
)
SCIENCE_REQUEST = re.compile(
    r"^(?:(?:请|可以|能不能|能|帮我|给我|再|我想)\s*)*"
    r"(?:讲讲?|说说|来|听)(?P<topic>[^。！？!?，,]*?)科普"
    r"(?:长文|短文|内容|知识)?(?=\s*(?:$|[。！？!?，,]|吧|吗))"
)

NUM = r"([零一二两三四五六七八九十0-9]+)"


def number(v):
    if v.isdigit():
        return int(v)
    if "十" in v:
        a, _, b = v.partition("十")
        return number(a or "1") * 10 + number(b or "0")
    return int(
        "".join(str("零一二三四五六七八九".index(x)) for x in v.replace("两", "二"))
    )


def budget(text):
    m = re.search(NUM + r"\s*分钟", text)
    return 60000 * (
        max(1, min(25, number(m[1]))) if m else 25 if "小时" in text else 15
    )


def due_time(text, t=None):
    t = now() if t is None else t
    if m := re.search(NUM + "(分钟|小时)后", text):
        return t + number(m[1]) * (60000 if m[2] == "分钟" else 3600000)
    m = re.search(NUM + "[点:：](" + NUM + "|半)?", text)
    if not m:
        require(not re.search("定时|明天|今晚|稍后|后天", text), "请指定时间")
        return t
    h = number(m[1])
    minute = 30 if m[2] == "半" else number(m[2] or "0")
    if re.search("下午|晚上|今晚", text) and h < 12:
        h += 12
    require(h < 24 and minute < 60, "时间无效")
    day = 86400000
    due = t - (t + 28800000) % day + (h * 60 + minute) * 60000
    return due + day * (2 if "后天" in text else int("明天" in text or due <= t))


# Spoken commands are often embedded in a sentence ("帮我暂停", "把故事停一下").
# Keep the stop phrase itself, but not negations or questions about why playback stopped.
STOP_SIGNAL = re.compile(
    r"暂停|停一下|停一停|停下来|停播|停止|停下|先停|停吧|结束|"
    r"(?:^|[，。！!？?,\s])停(?=$|[，。！!？?,\s])|"
    r"(?:不|别|不要)(?:再)?(?:讲|说|播|放|听)了"
)
STOP_GOODBYE = re.compile(r"^(?:请|先)?(?:晚安|再见)")
STOP_NEGATED = re.compile(
    r"(?:不要|不用|不必|不需要|无需|不想|先别|别再|别|没有|没|还没|尚未|未|"
    r"不可以|(?<!能)不能)(?:再)?(?:暂停|停止|停下|停下来|停播|停|结束)"
)
STOP_QUESTION = re.compile(
    r"(?:为什么|为啥|怎么|怎么会|什么时候|哪里|谁|什么)[^。！？?!]{0,12}"
    r"(?:暂停|停止|停下|停了|不讲了|别讲了|结束)"
)


def stop_requested(text):
    if STOP_NEGATED.search(text) or STOP_QUESTION.search(text):
        return False
    return bool(STOP_SIGNAL.search(text) or STOP_GOODBYE.match(text))


class Assistant:
    def __init__(self, h, cloud):
        self.h = h
        self.db = h.db
        self.cloud = cloud

    async def prompt(self, s, text):
        d = await self.db.tx(self.db.device, s.key)
        if not self.cloud.speak_ready(d):
            return
        async for block in self.cloud.speak(d, text):
            await self.h.output(s, block)
        await self.db.tx(self.h.state, s, 0)

    def route(self, s, text):
        db = self.db
        k = s.key
        h = self.h
        if s.story:
            db.write("update stories set interacted=1 where id=?", s.story)
        try:
            if re.fullmatch(
                r"(请|帮我|我要|我想)?(打电话|拨打电话|呼叫)[。！!，\s]*", text
            ):
                return h.dial(s)
            if stop_requested(text):
                s.story = None
                return h.state(s, 0)
            if re.search("取消.*留言", text):
                m = db.one(
                    "select id from messages where sender=? and state='pending' order by id desc limit 1",
                    k,
                )
                require(m, "没有待发留言")
                db.cancel(k, m["id"])
                return h.notice(s, "留言已取消")
            if re.search("(录|发|留|定时).*留言|^留言", text):
                return h.record(s, due_time(text))
        except ValueError as exc:
            return h.notice(s, str(exc))
        d = db.device(k)
        story_style = (
            d["role"] == "client1"
            and (s.story or re.search("刚才|上次|上一篇|这篇|故事", text))
            and STYLE.search(text)
        )
        if (
            not story_style
            and re.search("喜欢|不想|不要|别讲|记住|偏好|慢一点|快一点", text)
            and not re.search("吗|[?？]", text)
        ):
            db.write(
                "update devices set memory=substr(memory||char(10)||?,-3000) where id=?",
                text,
                k,
            )
            d = db.device(k)
        if d["role"] == "client1":
            result = self.story_command(s, text)
            if result:
                return result
        history = db.rows(
            "select question,answer from turns where device=? order by id desc limit 10",
            k,
        )[::-1]
        if s.story:
            heard = db.rows(
                "select text from parts where story=? and (done=1 or offset>0) order by id desc limit 5",
                s.story,
            )
            d["persona"] += "。简短回答插问，不续讲。刚才讲到：" + "".join(
                p["text"] for p in reversed(heard)
            )
        return d, history

    def feedback(self, story, code):
        # 同一篇只保留最强证据。明确喜恶可相互纠正，主动请求优先于换篇。
        self.db.write(
            "update stories set feedback=?,feedback_at=? where id=? "
            "and (abs(feedback) < abs(?) or abs(?)=4 or (feedback=1 and ?=-1))",
            code,
            now(),
            story,
            code,
            code,
            code,
        )

    def story_command(self, s, text):
        db = self.db
        replay = re.search("重讲|重听|再听一遍|再讲一遍|从头讲|重播|重新播放", text)
        sequel = re.search("续写|续集|下一章|后续故事", text)
        resume = re.search("续讲|继续讲|接着讲|继续播放|接着播|^继续[。！!]*$", text)
        replace = re.search("换一?个|换一?篇|换一?种|换个主题|重新生成|不想听", text)
        style = STYLE.search(text)
        negative = not style and re.search("不喜欢|讨厌", text)
        positive = not style and re.search("喜欢", text)
        similar = SIMILAR_REQUEST.search(text) and not re.search(
            "不要|别讲|不想|不喜欢", text
        )
        science = SCIENCE_REQUEST.match(text)
        start = science or re.search("睡前|故事|哄我睡|陪我睡|哄我入睡", text)
        retrospective = re.search(
            "刚才|上次|上一[篇段个]|这[篇段个](故事|内容)", text
        ) and (positive or negative or style)
        if not (
            similar or s.story or replay or sequel or resume or start or retrospective
        ):
            return
        latest = db.one(
            "select * from stories where device=? and exists(select 1 from parts where story=stories.id) order by id desc limit 1",
            s.key,
        )
        if similar and not (replay or resume or sequel):
            if not latest:
                return "没有可参考的故事"
            meta = json.loads(latest["metadata"] or "{}")
            names = interests.topics(meta)
            subject = names[0] if names else latest["topic"]
            self.feedback(latest["id"], 4 if positive else interests.SIMILAR)
            text = f"{text}。围绕{subject}选择新的独立问题"
            replace = False
        elif (
            not s.story
            and retrospective
            and latest
            and not (replay or sequel or resume or replace)
        ):
            if style:
                return "收到"
            self.feedback(latest["id"], -4 if negative else 4)
            return "记住了"
        if s.story and not similar:
            if not (science or replace or replay or sequel or resume) and re.search(
                "为什么|什么|怎么|哪里|谁|吗|[?？]", text
            ):
                return
            if negative or replace or positive:
                score = -4 if negative else -1 if replace else 4
                self.feedback(s.story, score)
            if not (replace or negative or replay or sequel or resume):
                slow = re.search("慢一点|慢点|慢些", text)
                fast = re.search("快一点|快点|快些", text)
                if slow or fast:
                    db.write(
                        "update devices set rate=max(0.5,min(2,rate+?)) where id=?",
                        -0.1 if slow else 0.1,
                        s.key,
                    )
                    # 已预取的下一段按旧语速合成，清掉；当前段保留以便续播。
                    current = db.one(
                        "select id from parts where story=? and done=0 order by id limit 1",
                        s.story,
                    )
                    db.write(
                        "update parts set pcm=null,audio=null where story=? and done=0 and id>?",
                        s.story,
                        current["id"] if current else 0,
                    )
                    return "story"
                if positive or (style and not re.search("讲讲|我想听|改成", text)):
                    return "story"
                if not (start or re.search("讲讲|讲一?[个段篇]|我想听|改成", text)):
                    return
        if (resume or replay or sequel) and not (replace or negative):
            if not latest:
                return "没有可继续的内容"
            if replay and not sequel:
                self.feedback(latest["id"], interests.REPLAY)
                db.write(
                    "update parts set done=0,offset=0,pcm=null,audio=null where story=?",
                    latest["id"],
                )
                db.write("update stories set elapsed=0 where id=?", latest["id"])
            if not sequel:
                if not replay and (
                    latest["elapsed"] >= latest["budget"]
                    or not db.one(
                        "select id from parts where story=? and done=0", latest["id"]
                    )
                ):
                    return "这篇已经结束了"
                s.story = latest["id"]
                return "story"
        specific = re.sub(
            r"再(?=讲|来|听)|换个主题|不想听|我不喜欢|我讨厌|这篇|这个|请|帮我|给我|我要|我想听|开启|进入|打开|模式|来|讲|说|听|一?个|一?篇|换|睡前|故事|哄我入睡|哄我睡|陪我睡|不喜欢|分钟|小时|半|的|吧|[零一二两三四五六七八九十0-9\W]",
            "",
            science.group("topic") if science and not similar else text,
        )
        db.write(
            "delete from stories where device=? and metadata is null and not exists(select 1 from parts where story=stories.id) and elapsed=0",
            s.key,
        )
        s.story = db.write(
            "insert into stories(device,created,topic,elapsed,budget,explored) values(?,?,?,0,?,?)",
            s.key,
            now(),
            text,
            budget(text),
            None if specific or sequel else 0,
        )
        return "story"

    def unheard(self, s, duration, peak):
        self.db.log(s.key, f"语音识别为空，时长 {duration} ms，峰值 {peak}")
        # 再次聆听会取消生成或播放。只恢复当前会话，不能从历史中重启已停止的故事。
        if s.story:
            return "story"
        return "没听清，请重新唤醒我再说一遍。"

    async def answer(self, s, asr, pcm):
        text = (await asr).strip()
        if text:
            result = await self.db.tx(self.route, s, text)
        else:
            peak = max(map(abs, memoryview(pcm).cast("h")), default=0)
            result = await self.db.tx(self.unheard, s, len(pcm) // 32, peak)
        del pcm
        if not result:
            return
        if result == "story":
            return await self.narrate(s)
        if isinstance(result, str):
            s.story = None
            return await self.prompt(s, result)
        d, history = result
        reply = ""
        async for sentence in self.cloud.chat(d, text, history):
            reply += sentence
            async for block in self.cloud.speak(d, sentence):
                await self.h.output(s, block)
        if s.story:
            return await self.narrate(s)

        def done():
            self.db.write(
                "insert into turns(device,question,answer) values(?,?,?)",
                s.key,
                text,
                reply,
            )
            self.h.state(s, 1)

        await self.db.tx(done)

    def context(self, s):
        db = self.db
        story = db.one("select * from stories where device=? and id=?", s.key, s.story)
        part = db.one(
            "select * from parts where story=? and done=0 order by id limit 1", s.story
        )
        left = int((story["budget"] - story["elapsed"]) * 32)
        if left <= 0 or (
            not part
            and (
                story["metadata"]
                or db.one("select id from parts where story=?", s.story)
            )
        ):
            db.write("update parts set pcm=null,audio=null where story=?", s.story)
            s.story = None
            self.h.state(s, 0)
            return
        d = db.device(s.key)
        if not part:
            d.update(db.story_prompts(s.key) or {})
        return story, part, d, left

    def history(self, story):
        rows = self.db.rows(
            "select metadata,vector,explored,feedback,created,feedback_at from stories where device=? and metadata is not null order by id desc",
            story["device"],
        )
        previous = ""
        if re.search("续写|续集|下一章|后续故事", story["topic"]):
            parts = self.db.rows(
                "select p.text from parts p join stories s on s.id=p.story where s.device=? order by p.id desc limit 10",
                story["device"],
            )
            previous = "".join(p["text"] for p in reversed(parts))
        return rows, previous

    def publish(self, story, draft):
        meta, vector, explored, review, text = draft
        db = self.db
        db.write(
            "delete from parts where story in (select id from stories where device=?)",
            story["device"],
        )
        db.write(
            "update stories set topic=?,metadata=?,vector=?,explored=?,review=? where id=?",
            meta["title"],
            json.dumps(meta, ensure_ascii=False),
            json.dumps(vector),
            explored,
            review,
            story["id"],
        )
        db.run(
            "insert into parts(story,text,offset) values(?,?,0)",
            [
                (story["id"], chunk)
                for chunk in bedtime.split_text(text)
                if chunk.strip()
            ],
        )

    async def voice(self, d, part):
        audio = part["pcm"]
        if part["audio"]:
            audio = await asyncio.to_thread(self.db.load, part["audio"])
        if not audio:
            audio = b"".join(
                [chunk async for chunk in self.cloud.speak(d, part["text"])]
            )
            require(audio and len(audio) <= 6400000 and not len(audio) % 2)

            def store():
                current = self.db.one(
                    "select d.voice,d.rate from devices d join stories s on s.device=d.id where s.id=?",
                    part["story"],
                )
                if (
                    current
                    and current["voice"] == d["voice"]
                    and current["rate"] == d["rate"]
                ):
                    self.db.write(
                        "update parts set pcm=? where id=?", audio, part["id"]
                    )

            await self.db.tx(store)
        return audio

    def next_part(self, story, part):
        return self.db.one(
            "select * from parts where story=? and id>? and done=0 order by id limit 1",
            story,
            part,
        )

    async def narrate(self, s):
        prefetched = None
        try:
            while ctx := await self.db.tx(self.context, s):
                story, part, d, left = ctx
                if not part:
                    rows, previous = await self.db.tx(self.history, story)
                    try:
                        draft = await bedtime.compose(
                            self.cloud, d, story, rows, previous
                        )
                    except ValueError:
                        s.story = None
                        return await self.db.tx(
                            self.h.notice, s, "未生成合适的睡前内容"
                        )
                    await self.db.tx(self.publish, story, draft)
                    continue
                upcoming, prefetched = prefetched, None
                audio = None
                if upcoming and upcoming[0] == part["id"]:
                    if upcoming[2] == (d["voice"], d["rate"]):
                        audio = await upcoming[1]
                    else:
                        await self.voice_cancel(upcoming[1])
                        await self.db.tx(
                            self.db.write,
                            "update parts set pcm=null,audio=null where id=?",
                            part["id"],
                        )
                        part["pcm"] = part["audio"] = None
                elif upcoming:
                    await self.voice_cancel(upcoming[1])
                if audio is None:
                    audio = await self.voice(d, part)
                offset = part["offset"] or 0
                if offset >= len(audio):
                    await self.db.tx(self.complete, story["id"], part["id"])
                    continue
                following = await self.db.tx(self.next_part, story["id"], part["id"])
                if (
                    following
                    and not (following["pcm"] or following["audio"])
                    and left > len(audio) - offset
                ):
                    prefetched = (
                        following["id"],
                        asyncio.create_task(self.voice(d, following)),
                        (d["voice"], d["rate"]),
                    )
                await self.h.output(
                    s,
                    audio[offset : offset + left],
                    part["id"],
                    offset + left >= len(audio),
                )
        finally:
            if prefetched:
                await self.voice_cancel(prefetched[1])

    @staticmethod
    async def voice_cancel(task):
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    def complete(self, story, part):
        self.db.write("update parts set done=1,pcm=null,audio=null where id=?", part)
        self.db.write(
            "update stories set feedback=1,feedback_at=? where id=? and feedback=0 and interacted=0 and not exists(select 1 from parts where story=? and done=0)",
            now(),
            story,
            story,
        )
