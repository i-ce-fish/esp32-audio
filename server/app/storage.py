import asyncio
import fcntl
import hashlib
import os
import secrets
import time
import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
# 与 esp32-photo 共用的百炼定制音色，Client1 默认使用
VOICE = "cosyvoice-v3.5-flash-bailian-2ef3c8cc28094612a475b21028b762f7"
# 本地离线合成、不需要令牌的 Piper 音色，Client2 默认使用
FREE_VOICE = "piper:zh_CN-huayan-medium"


def now():
    return time.time_ns() // 1000000


def digest(b):
    return hashlib.sha256(b).hexdigest()


def require(ok, msg="请求无效"):
    if not ok:
        raise ValueError(msg)


class Storage:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.audio = self.path.parent / "audio"
        self.lock = asyncio.Lock()
        self.engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(self.path))
        )

    async def open(self):
        self.audio.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.guard = open(str(self.path) + ".lock", "a")
        fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        async with self.engine.begin() as c:

            def migrate(conn):
                cfg = Config()
                cfg.set_main_option("script_location", str(ROOT / "migrations"))
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")

            await c.run_sync(migrate)
        await self.tx(self.reconcile)

    async def close(self):
        await self.engine.dispose()
        self.guard.close()

    async def tx(self, fn, *args):
        async with self.lock, self.engine.begin() as c:

            def invoke(conn):
                self.run = conn.exec_driver_sql
                try:
                    return fn(*args)
                finally:
                    self.run = None

            return await c.run_sync(invoke)

    def rows(self, q, *args):
        return [dict(r) for r in self.run(q, args).mappings()]

    def one(self, q, *args):
        return next(iter(self.rows(q, *args)), None)

    def write(self, q, *args):
        return self.run(q, args).lastrowid

    def log(self, k, msg):
        n = self.write("insert into logs(device,at,event) values(?,?,?)", k, now(), msg)
        self.write("delete from logs where id<=?", n - 2000)

    def reconcile(self):
        self.write("update calls set ended=? where ended is null", now())
        self.write(
            "update messages set state='unknown',audio=null where state='playing'"
        )
        for role in ["client1", "client2"]:
            if t := os.getenv(role.upper() + "_TOKEN"):
                self.register(role, t)

    def register(self, role, t):
        require(role in ("client1", "client2") and len(t) >= 24)
        k = str(uuid.uuid4())
        comp = role == "client1"
        h = digest(t.encode())
        r = self.one("select id,role from devices where credential=?", h)
        if r:
            require(r["role"] == role)
            return r["id"]
        self.write(
            "insert into devices(id,credential,role,name,version,persona,model,voice,memory,volume,wake,rate) values(?,?,?,?,?,?,?,?,?,?,?,?)",
            k,
            h,
            role,
            role + "-" + k[:4],
            "",
            "你是温柔放松的陪伴助手" if comp else "你是简洁可靠的个人助手",
            os.getenv("MODEL") or "deepseek-v4.1-flash",
            VOICE if comp else FREE_VOICE,
            "",
            45,
            3 if comp else 4,
            1.0,
        )
        return k

    def device(self, k):
        return self.one(
            "select id,role,name,version,persona,model,voice,memory,volume,wake,rate from devices where id=?",
            k,
        )

    def story_prompts(self, k):
        return self.one(
            "select pitch_prompt,write_prompt from devices where id=? and role='client1'",
            k,
        )

    def pair(self, k):
        return self.one(
            "select * from pairs where ended is null and (a=? or b=?)", k, k
        )

    def peer(self, k):
        p = self.pair(k)
        require(p, "请先绑定")
        return p["id"], p["b"] if k == p["a"] else p["a"]

    def bind(self, a, b):
        require(
            a != b
            and all(
                (self.device(k) or {}).get("version") and not self.pair(k)
                for k in (a, b)
            ),
            "请选择已注册且未绑定的两台设备",
        )
        self.write("insert into pairs(a,b,created) values(?,?,?)", a, b, now())

    def unbind(self, k):
        p, to = self.peer(k)
        self.write("update pairs set ended=? where id=?", now(), p)
        self.write(
            "update messages set state='revoked',audio=null where pair=? and state in ('pending','playing')",
            p,
        )
        return to

    def message(self, k, p, due, ref):
        pair, to = self.peer(k)
        require(
            pair == p and type(due) == int and 0 <= due <= 8640000000000000,
            "留言参数或绑定已变更",
        )
        return self.write(
            "insert into messages(pair,sender,recipient,due,state,audio) values(?,?,?,?,'pending',?)",
            p,
            k,
            to,
            due,
            ref,
        )

    def cancel(self, k, n):
        require(
            self.run(
                "update messages set state='cancelled',audio=null where sender=? and id=? and state='pending'",
                (k, n),
            ).rowcount,
            "无法取消",
        )

    def provisioned(self):
        """Credential digests that the environment re-registers on every start."""
        return {
            digest(t.encode())
            for role in ("CLIENT1", "CLIENT2")
            if (t := os.getenv(role + "_TOKEN"))
        }

    def delete(self, k):
        """Remove a manually added device together with everything that references it."""
        d = self.one("select id,name,credential from devices where id=?", k)
        require(
            d and d["credential"] not in self.provisioned(),
            "只能删除手动新增的设备",
        )
        self.write(
            "delete from parts where story in (select id from stories where device=?)",
            k,
        )
        self.write("delete from stories where device=?", k)
        self.write("delete from turns where device=?", k)
        self.write(
            "delete from messages where sender=? or recipient=? or pair in (select id from pairs where a=? or b=?)",
            k,
            k,
            k,
            k,
        )
        self.write("delete from calls where caller=? or callee=?", k, k)
        self.write("delete from pairs where a=? or b=?", k, k)
        self.write("delete from logs where device=?", k)
        self.write("delete from devices where id=?", k)
        self.log(None, "删除设备 " + d["name"])

    def save(self, data):
        require(0 < len(data) <= 6400000 and not len(data) % 2, "音频长度无效")
        name = digest(data)
        tmp = self.audio / secrets.token_hex(16)
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        require(tmp.stat().st_size == len(data) and digest(tmp.read_bytes()) == name)
        os.replace(tmp, self.audio / name)
        return name

    def load(self, ref):
        if isinstance(ref, bytes):
            return ref
        require(len(ref) == 64 and all(c in "0123456789abcdef" for c in ref))
        data = (self.audio / ref).read_bytes()
        require(digest(data) == ref)
        return data

    async def collect_unused(self):
        """Run exclusively at startup, before accepting uploads. Only manage hashed PCM files."""
        refs = await self.tx(
            self.rows,
            "select audio from parts where audio is not null union select audio from messages where audio is not null",
        )
        live = {row["audio"] for row in refs}

        def collect():
            root = self.audio.resolve(strict=True)
            for path in root.iterdir():
                name = path.name
                if (
                    name in live
                    or len(name) != 64
                    or any(c not in "0123456789abcdef" for c in name)
                ):
                    continue
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and path.resolve() == root / name
                    and digest(path.read_bytes()) == name
                ):
                    path.unlink()

        await asyncio.to_thread(collect)

    async def convert(self, restore=False):
        for table in ("messages", "parts"):
            kind = "text" if restore else "blob"
            while row := await self.tx(
                self.one,
                f"select id,audio from {table} where typeof(audio)=? limit 1",
                kind,
            ):
                value = await asyncio.to_thread(
                    self.load if restore else self.save, row["audio"]
                )
                await self.tx(
                    self.write,
                    f"update {table} set audio=? where id=?",
                    value,
                    row["id"],
                )
