import asyncio
import re

from .storage import now, require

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
        max(1, min(30, number(m[1]))) if m else 30 if "小时" in text else 15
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


class Assistant:
    def __init__(self, h, cloud):
        self.h = h
        self.db = h.db
        self.cloud = cloud

    async def prompt(self, s, text):
        d = await self.db.tx(self.db.device, s.key)
        if not d["voice"] or not self.cloud.enabled:
            return
        async for block in self.cloud.speak(d, text):
            await self.h.output(s, block)
        await self.db.tx(self.h.state, s, 0)

    def route(self, s, text):
        db = self.db
        k = s.key
        h = self.h
        try:
            if re.fullmatch(
                r"(请|帮我|我要|我想)?(打电话|拨打电话|呼叫)[。！!，\s]*", text
            ):
                return h.dial(s)
            if re.match("停止|停下|不讲了|晚安|再见|结束|别讲了", text):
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
        if re.search(
            "喜欢|不想|不要|别讲|记住|偏好|慢一点|快一点|换个|续讲|继续讲|接着讲", text
        ):
            db.write(
                "update devices set memory=substr(memory||char(10)||?,-3000) where id=?",
                text,
                k,
            )
        d = db.device(k)
        if d["role"] == "client1" and (
            s.story or re.search("睡前|故事|哄我睡|续讲|接着讲|继续讲|陪我睡", text)
        ):
            resume = re.search("续讲|继续|接着|上次", text)
            if not s.story:
                latest = resume and db.one(
                    "select * from stories where device=? order by id desc limit 1", k
                )
                if latest:
                    s.story = latest["id"]
                    db.write(
                        "update stories set budget=elapsed+? where id=?",
                        budget(text),
                        s.story,
                    )
                else:
                    s.story = db.write(
                        "insert into stories(device,created,topic,elapsed,budget) values(?,?,?,0,?)",
                        k,
                        now(),
                        text,
                        budget(text),
                    )
            if not resume:
                db.write("update parts set audio=null where story=?", s.story)
                db.write("update stories set topic=? where id=?", text, s.story)
            delta = (
                -0.1
                if re.search("慢一点|慢点|慢些", text)
                else 0.1
                if re.search("快一点|快点|快些", text)
                else 0
            )
            if delta:
                db.write(
                    "update devices set rate=max(0.5,min(2,rate+?)) where id=?",
                    delta,
                    k,
                )
            return "story"
        return d, db.rows(
            "select question,answer from turns where device=? order by id desc limit 10",
            k,
        )[::-1]

    async def answer(self, s, audio):
        text = await audio
        result = await self.db.tx(self.route, s, text.strip())
        if not result:
            return
        if result == "story":
            return await self.narrate(s)
        d, history = result
        reply = ""
        async for sentence in self.cloud.chat(d, text, history):
            reply += sentence
            async for block in self.cloud.speak(d, sentence):
                await self.h.output(s, block)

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
        left = int((story["budget"] - story["elapsed"]) * 32)
        if left <= 0:
            s.story = None
            self.h.state(s, 0)
            return
        part = db.one(
            "select * from parts where story=? and audio is not null order by id limit 1",
            s.story,
        )
        history = "".join(
            p["text"]
            for p in db.rows(
                "select text from parts where story=? order by id desc limit 5", s.story
            )[::-1]
        )
        recent = "、".join(
            p["topic"]
            for p in db.rows(
                "select topic from stories where device=? and id<>? order by id desc limit 5",
                s.key,
                s.story,
            )
        )
        return (
            left,
            part,
            db.device(s.key),
            story["topic"] + "。近期主题避免重复：" + recent,
            history,
        )

    async def narrate(self, s):
        while ctx := await self.db.tx(self.context, s):
            left, p, d, topic, history = ctx
            if p:
                b = await asyncio.to_thread(self.db.load, p["audio"])
                n = p["id"]
                offset = p["offset"]
            else:
                text = "".join(
                    [
                        v
                        async for v in self.cloud.chat(
                            d, topic, [], (history, left / 32)
                        )
                    ]
                )
                b = b"".join([v async for v in self.cloud.speak(d, text)])
                ref = await asyncio.to_thread(self.db.save, b)
                offset = 0
                n = await self.db.tx(
                    self.db.write,
                    "insert into parts(story,text,offset,audio) values(?,?,0,?)",
                    s.story,
                    text,
                    ref,
                )
            if offset < len(b):
                await self.h.output(s, b[offset : offset + left], n)
            if offset + left >= len(b):
                await self.db.tx(
                    self.db.write, "update parts set audio=null where id=?", n
                )
