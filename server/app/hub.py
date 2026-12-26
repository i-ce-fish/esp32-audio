import asyncio
import math
import secrets
import struct
from dataclasses import dataclass, field

from .assistant import Assistant
from .storage import now, require

IDLE, LISTEN, CALL, RECORD, PLAY, THINK, RING, HOLD, NOTICE, UPDATE = range(10)
LABELS = "待机 聆听 通话 录留言 播放 思考 来电 通话重连 提示 升级".split()
WINDOW = 4  # frames sent ahead of the last acknowledgement
STALL = 1500  # ms without progress before unconfirmed frames are sent again
RESENDS = 3  # fruitless resends in a row before the track is left to time out


# 与录留言单音一致，16 kHz PCM，首尾各 10 ms 淡入淡出，随后静音 140 ms。
def message_cue():
    samples = 2560
    tone = [
        int(37 * min(i, samples - 1 - i, 160) * math.sin(math.tau * 800 * i / 16000))
        for i in range(samples)
    ]
    return struct.pack(f"<{samples}h", *tone) + bytes(2240 * 2)


MESSAGE_CUE = message_cue()


@dataclass(eq=False)
class Session:
    key: str
    out: object = None
    mode: int = IDLE
    id: int = 0
    time: int = 0
    v2: bool = False
    opus: bool = False
    story: int | None = None
    call: object = None
    task: object = None
    track: object = None
    ready: bool = False
    asr: object = None
    source: object = None
    buf: bytearray = field(default_factory=bytearray)

    def send(self, data):
        if self.out is None:
            return
        if self.out.full():
            if isinstance(data, bytes) and self.mode == CALL:
                return
            self.out.get_nowait()
            self.out.put_nowait(None)
            return
        self.out.put_nowait(data)

    def media(self, b):
        self.send(struct.pack("<I", self.id) + b)


@dataclass
class Call:
    id: int
    pair: int
    members: tuple
    deadline: int = 0


@dataclass
class Track:
    data: bytes
    msg: int | None = None
    part: int | None = None
    full_part: bool = False
    sent: int = 0
    ack: int = 0
    repeats: int = 0
    stalls: int = 0
    done: asyncio.Event = field(default_factory=asyncio.Event)


class Hub:
    def __init__(self, db, cloud):
        self.db = db
        self.users = {}
        self.seq = secrets.randbelow(0xFFFFFF)
        self.ai = Assistant(self, cloud)

    def state(self, s, mode, keep=False, **extra):
        if s.asr:
            s.asr.cancel()
            s.asr = None
            s.source = None
        if not keep and s.task:
            if s.task != asyncio.current_task():
                s.task.cancel()
            s.task = None
        if s.track and s.track.msg:
            self.db.write(
                "update messages set state='interrupted',audio=null where id=? and state='playing'",
                s.track.msg,
            )
        s.track = None
        s.buf.clear()
        s.mode = mode
        s.time = now()
        self.seq = self.seq % 0xFFFFFF + 1
        s.id = self.seq * 256 + mode
        if s.out is not None:
            s.send(dict(id=s.id, **extra))

    def notice(self, s, reason):
        if s.call:
            return
        self.db.log(s.key, reason)
        self.state(s, NOTICE, reason=reason)
        if reason in (
            "请先绑定",
            "对方离线，可长按录留言",
            "请指定时间",
            "留言已取消",
            "没有待发留言",
        ):
            self.start(s, self.ai.prompt(s, reason))

    def start(self, s, coro):
        async def run():
            try:
                await coro
            except Exception as e:

                def report(error=e):
                    if s.task == asyncio.current_task():
                        self.notice(s, "服务异常：" + type(error).__name__)

                await self.db.tx(report)

        s.task = asyncio.create_task(run())

    def config(self, k):
        if (s := self.users.get(k)) and s.out is not None:
            d = self.db.device(k)
            s.send(dict(volume=d["volume"], wake=bool(d["wake"]), word=d["wake"]))

    def attach(self, k, out, version, v2):
        s = self.users.setdefault(k, Session(k))
        require(s.out is None)
        s.out = out
        s.v2 = v2
        self.db.write("update devices set version=? where id=?", version, k)
        self.db.log(k, "上线")
        self.config(k)
        if not s.call:
            self.state(s, IDLE)
        elif s.call.deadline <= now():
            self.end(s.call)
        elif all(x.out is not None for x in s.call.members):
            self.ring(s.call)
        else:
            self.state(s, HOLD)
        return s

    def detach(self, s):
        if self.users.get(s.key) is not s:
            return
        s.out = None
        self.db.log(s.key, "离线")
        if s.call:
            if not any(x.mode == HOLD for x in s.call.members):
                s.call.deadline = now() + 10000
            for x in s.call.members:
                self.state(x, HOLD)
        else:
            if s.track and s.track.msg:
                self.db.write(
                    "update messages set state='unknown',audio=null where id=?",
                    s.track.msg,
                )
            self.state(s, IDLE)
            s.story = None

    def dial(self, s):
        if s.call:
            return
        p, k = self.db.peer(s.key)
        o = self.users.get(k)
        if not o or o.out is None:
            return self.notice(s, "对方离线，可长按录留言")
        require(not o.call and o.mode != UPDATE, "暂不可用")
        n = self.db.write(
            "insert into calls(pair,caller,callee,started) values(?,?,?,?)",
            p,
            s.key,
            k,
            now(),
        )
        s.call = o.call = Call(n, p, (s, o))
        self.ring(s.call)

    def ring(self, c):
        c.deadline = now() + 10000
        for x in c.members:
            x.ready = False
            self.state(x, RING, reason="通话即将接通")

    def end(self, c):
        self.db.write("update calls set ended=? where id=?", now(), c.id)
        for x in c.members:
            x.call = None
            x.opus = False
            if x.story and x.out is not None:
                self.state(x, THINK)
                self.start(x, self.ai.narrate(x))
            else:
                x.story = None
                self.state(x, IDLE)

    def unbind(self, k):
        to = self.db.unbind(k)
        for key in (k, to):
            if s := self.users.get(key):
                if s.call:
                    self.end(s.call)
                if s.mode == RECORD or (s.track and s.track.msg):
                    self.state(s, IDLE)

    def remove(self, k):
        """Forget a deleted device: end its call, close its socket and settle its peer."""
        p = self.db.pair(k)
        to = (p["b"] if k == p["a"] else p["a"]) if p else None
        self.db.delete(k)
        s = self.users.pop(k, None)
        if s:
            if s.call:
                self.end(s.call)
            self.state(s, IDLE)
            if s.out is not None:
                s.send(None)
            s.out = None
        if to and (o := self.users.get(to)) and o.out is not None:
            if o.mode == RECORD or (o.track and o.track.msg):
                self.state(o, IDLE)

    def record(self, s, due):
        s.pair = self.db.peer(s.key)[0]
        s.due = due
        s.story = None
        self.state(s, RECORD)

    async def frames(self, q):
        while (b := await q.get()) is not None:
            yield b

    def finish(self, s):
        b = bytes(s.buf)
        record = s.mode == RECORD
        if len(b) < 3200:
            s.story = None
            return self.state(s, IDLE)
        asr = s.asr
        if asr:
            s.source.put_nowait(None)
            s.asr = None
            s.source = None
        self.state(s, THINK)
        if record:
            self.start(s, self.store_note(s, b, s.pair, s.due))
        else:
            self.start(s, self.ai.answer(s, asr, b))

    async def store_note(self, s, b, p, due):
        ref = await asyncio.to_thread(self.db.save, b)

        def commit():
            self.db.message(s.key, p, due, ref)
            self.state(s, IDLE)

        await self.db.tx(commit)

    def play(self, s, t):
        require(t.data)
        self.state(s, PLAY, keep=True)
        s.track = t
        self.pump(s)

    def pump(self, s):
        t = s.track
        while t.sent < t.ack + WINDOW and t.sent * 3200 < len(t.data):
            s.media(t.data[t.sent * 3200 : (t.sent + 1) * 3200])
            t.sent += 1

    def resend(self, s, time):
        """Send the unconfirmed frames again: a frame the device never got, or an ack it
        never sent, must not leave the track waiting until it times out."""
        t = s.track
        total = -(-len(t.data) // 3200)
        if t.stalls >= RESENDS or t.ack >= total:
            return False
        t.stalls += 1
        s.time = time
        for i in range(t.ack, min(t.ack + WINDOW, total)):
            s.media(t.data[i * 3200 : (i + 1) * 3200])
            t.repeats += 1
        return True

    def ack(self, s, seq):
        t = s.track
        if not t or t.ack * 3200 >= len(t.data):
            return
        if s.v2:
            # seq counts the frames the device has played, so a lost ack arrives as a gap
            if type(seq) is not int or seq <= t.ack or seq > t.sent + t.repeats:
                return
        elif t.ack >= t.sent:
            return
        else:
            seq = t.ack + 1
        before = min(t.ack * 3200, len(t.data))
        t.ack = seq
        t.stalls = 0
        s.time = now()
        n = min(seq * 3200, len(t.data))
        if t.part and n > before:
            self.db.write(
                "update parts set offset=offset+? where id=?", n - before, t.part
            )
            self.db.write(
                "update stories set elapsed=elapsed+? where id=?",
                (n - before) / 32,
                s.story,
            )
        if n < len(t.data):
            return self.pump(s)
        s.track = None
        if t.part and t.full_part:
            self.ai.complete(s.story, t.part)
        t.done.set()
        if t.msg:
            self.db.write(
                "update messages set state='played',audio=null where id=?", t.msg
            )
            self.state(s, IDLE)
        else:
            self.state(s, THINK, keep=True)

    async def output(self, s, b, part=None, full_part=False):
        t = Track(b, part=part, full_part=full_part)
        await self.db.tx(self.play, s, t)
        await t.done.wait()

    def event(self, s, j):
        if (
            not isinstance(j, dict)
            or j.get("id") != s.id
            or set(j) - {"event", "id", "seq"}
        ):
            return
        e = j.get("event")
        c = s.call
        if c:
            if e == "hangup" or (c.deadline and c.deadline <= now()):
                return self.end(c)
            if e == "ready" and s.mode == RING:
                s.ready = True
                if all(x.ready and x.out is not None for x in c.members):
                    if (self.db.pair(s.key) or {}).get("id") != c.pair:
                        return self.end(c)
                    c.deadline = 0
                    opus = all(x.v2 for x in c.members)
                    for x in c.members:
                        x.opus = opus
                        self.state(x, CALL, codec="opus" if opus else "pcm")
            return
        if s.mode == UPDATE:
            if e == "failed":
                self.notice(s, "升级失败")
            return
        try:
            if e == "dial":
                self.dial(s)
            elif e == "listen":
                self.state(s, LISTEN)
            elif e == "record":
                self.record(s, now())
            elif e == "finish" and s.mode in (RECORD, LISTEN):
                self.finish(s)
            elif e == "ack":
                self.ack(s, j.get("seq"))
        except ValueError as exc:
            self.notice(s, str(exc))

    async def binary(self, s, b):
        if not 4 < len(b) <= 3204 or int.from_bytes(b[:4], "little") != s.id:
            return
        if s.mode == CALL:
            if (s.opus and len(b) > 1279) or (not s.opus and len(b) % 2):
                return
            a, z = s.call.members
            o = z if a is s else a
            if o.mode == CALL and o.call is s.call:
                o.media(b[4:])
        elif s.mode in (LISTEN, RECORD) and not len(b) % 2:
            limit = 960000 if s.mode == LISTEN else 1920000
            s.buf.extend(b[4 : 4 + limit - len(s.buf)])
            if s.mode == LISTEN:
                if not s.asr:
                    s.source = asyncio.Queue(2048)
                    s.asr = asyncio.create_task(
                        self.ai.cloud.recognize(self.frames(s.source))
                    )
                    s.asr.add_done_callback(
                        lambda task: None if task.cancelled() else task.exception()
                    )
                if s.source.qsize() >= 2046:
                    return await self.db.tx(self.notice, s, "识别拥塞")
                s.source.put_nowait(b[4:])
            if len(s.buf) >= limit:
                await self.db.tx(self.event, s, dict(event="finish", id=s.id))

    def scan(self, time):
        pending = []
        for s in self.users.values():
            if s.call and s.call.deadline and s.call.deadline <= time:
                self.end(s.call)
            if s.out is None or s.call:
                continue
            age = time - s.time
            if s.mode == RECORD and age >= 60000:
                self.finish(s)
            elif s.mode == PLAY and s.track and age > STALL and self.resend(s, time):
                pass
            elif age > {
                NOTICE: 3000,
                LISTEN: 20000,
                THINK: 330000 if s.story else 155000,
                PLAY: 8000,
            }.get(s.mode, float("inf")):
                s.story = None
                self.state(s, IDLE)
            elif s.mode == IDLE and age >= 500:
                m = self.db.one(
                    "select m.id,audio from messages m join pairs p on m.pair=p.id where ended is null and recipient=? and due<=? and state='pending' order by due,m.id limit 1",
                    s.key,
                    time,
                )
                if m:
                    pending.append((s, s.id, m))
        return pending

    def deliver(self, s, token, m, b):
        if s.id != token or s.out is None:
            return
        if (
            self.db.run(
                "update messages set state=? where id=? and state='pending'",
                ("playing" if b else "failed", m["id"]),
            ).rowcount
            and b
        ):
            self.play(s, Track(MESSAGE_CUE + b, msg=m["id"]))

    async def tick(self, time=None):
        for s, token, m in await self.db.tx(self.scan, time or now()):
            try:
                b = await asyncio.to_thread(self.db.load, m["audio"])
            except (OSError, ValueError):
                b = None
            await self.db.tx(self.deliver, s, token, m, b)
