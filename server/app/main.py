import asyncio
import base64
import json
import os
import re
import secrets
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

import anyio
import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import bedtime
from .auth import COOKIE, SESSION_TTL, Auth, page
from .cloud import Cloud
from .hub import IDLE, LABELS, UPDATE, Hub
from .storage import FREE_VOICE, ROOT, VOICE, Storage, digest, now, require


def create(path, auth=None, cloud=None):
    auth = auth or Auth()
    db = Storage(path)
    hub = Hub(db, cloud or Cloud())

    async def scheduler():
        while True:
            await asyncio.sleep(0.25)
            await hub.tick()

    @asynccontextmanager
    async def lifespan(app):
        await db.open()
        await db.convert()
        await db.collect_unused()
        task = asyncio.create_task(scheduler())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            for s in hub.users.values():
                for t in (s.task, s.asr):
                    if t:
                        t.cancel()
            await db.close()

    opts = dict(openapi_url=None, docs_url=None, redoc_url=None)
    ui = FastAPI(**opts, lifespan=lifespan)
    gateway = FastAPI(**opts)
    ui.state.hub = hub

    @gateway.websocket("/device")
    async def device(ws: WebSocket):
        h = ws.headers
        auth = h.get("authorization", "")
        v = h.get("x-version", "")
        proto = h.get("x-protocol", "1")
        v2 = proto == "2"
        d = await db.tx(
            db.one,
            "select id,role from devices where credential=?",
            digest(auth[7:].encode()),
        )
        if not (
            auth.startswith("Bearer ")
            and "origin" not in h
            and not ws.url.query
            and d
            and d["role"] == h.get("x-role")
            and 0 < len(v) <= 32
            and proto in ("1", "2")
            and (not v2 or h.get("x-audio") == "pcm,opus;16000;20")
        ):
            return await ws.close(1008)
        out = asyncio.Queue(16)
        await ws.accept()
        try:
            s = await db.tx(hub.attach, d["id"], out, v, v2)
        except ValueError:
            return await ws.close(1008)

        async def writer():
            while True:
                data = await out.get()
                if data is None:
                    return await ws.close(1013)
                if isinstance(data, bytes):
                    if int.from_bytes(data[:4], "little") == s.id:
                        await ws.send_bytes(data)
                else:
                    await ws.send_json(data)

        async def reader():
            while True:
                m = await ws.receive()
                if m["type"] == "websocket.disconnect":
                    return
                if hub.users.get(s.key) is not s:
                    return
                if (b := m.get("bytes")) is not None:
                    await hub.binary(s, b)
                else:
                    try:
                        j = json.loads(m["text"])
                    except (ValueError, RecursionError):
                        return
                    await db.tx(hub.event, s, j)

        tasks = [asyncio.create_task(fn()) for fn in (reader, writer)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            pass
        finally:
            with anyio.CancelScope(shield=True):
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await db.tx(hub.detach, s)

    @ui.middleware("http")
    async def protect(request: Request, call_next):
        path = request.url.path
        if not auth.ready:
            # Keep the device entry alive when the console is not configured yet.
            if path in ("/", "/auth/login", "/auth/callback"):
                return HTMLResponse(
                    page(
                        "请先配置 ADMIN_DOMAIN（或 CASDOOR_REDIRECT_URI）、"
                        "CASDOOR_CLIENT_ID 和 CASDOOR_CLIENT_SECRET"
                    ),
                    503,
                )
            return JSONResponse({"error": "管理台尚未配置 Casdoor 登录"}, 503)
        if path not in ("/auth/login", "/auth/callback"):
            if not auth.session(request.cookies.get(COOKIE, "")):
                if path == "/":
                    return RedirectResponse("/auth/login", 302)
                return JSONResponse({"error": "请先登录"}, 401)
            origin = request.headers.get("origin")
            if (
                request.method not in ("GET", "HEAD")
                and origin
                and urlsplit(origin).netloc != request.headers.get("host")
            ):
                return JSONResponse({"error": "跨站请求被拒绝"}, 403)
        r = await call_next(request)
        r.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
        )
        return r

    @ui.get("/")
    def home():
        return FileResponse(ROOT / "web/index.html")

    @ui.get("/auth/login")
    async def login():
        try:
            await auth.discover()
            return RedirectResponse(auth.begin(), 302)
        except ValueError as e:
            return HTMLResponse(page(str(e)), 503)
        except httpx.HTTPError:
            return HTMLResponse(page("无法连接 Casdoor"), 502)

    @ui.get("/auth/callback")
    async def callback(request: Request):
        q = request.query_params
        try:
            require(not q.get("error"), "Casdoor 拒绝了登录请求")
            await auth.discover()
            require(
                q.get("iss", auth.meta["issuer"]) == auth.meta["issuer"],
                "登录来源不匹配",
            )
            user = await auth.exchange(q.get("state", ""), q.get("code", ""))
        except ValueError as e:
            return HTMLResponse(page(str(e)), 403)
        except httpx.HTTPError:
            return HTMLResponse(page("无法连接 Casdoor"), 502)
        await db.tx(db.log, None, "管理员登录")
        r = RedirectResponse("/", 303)
        r.set_cookie(
            COOKIE,
            auth.open_session(user),
            max_age=SESSION_TTL,
            httponly=True,
            secure=auth.secure,
            samesite="lax",
            path="/",
        )
        return r

    @ui.post("/auth/logout")
    async def logout(request: Request):
        auth.close_session(request.cookies.get(COOKIE, ""))
        r = JSONResponse({"ok": True})
        r.delete_cookie(
            COOKIE, path="/", secure=auth.secure, httponly=True, samesite="lax"
        )
        return r

    def snapshot():
        devices = []
        provisioned = db.provisioned()
        for r in db.rows("select id,credential from devices"):
            k = r["id"]
            s = hub.users.get(k)
            devices.append(
                dict(
                    **db.device(k),
                    manual=r["credential"] not in provisioned,
                    protocol=(2 if s.v2 else 1) if s and s.out is not None else None,
                    pair=db.pair(k),
                    status=LABELS[s.mode] if s and s.out is not None else "离线",
                )
            )
        return dict(
            ai=hub.ai.cloud.enabled,
            llm=hub.ai.cloud.chat_ready,
            voices=sorted(
                {
                    x
                    for x in [
                        VOICE,
                        FREE_VOICE,
                        *os.getenv("EXTRA_VOICES", "").split(","),
                        *(d["voice"] for d in devices),
                    ]
                    if x
                }
            ),
            devices=devices,
            calls=db.rows("select * from calls order by id desc limit 100"),
            messages=db.rows(
                "select id,sender,recipient,due,state from messages order by id desc limit 100"
            ),
            stories=db.rows(
                "select id,device,created,topic,elapsed,budget, (select group_concat(text,'') from (select text from parts where story=stories.id order by id)) body from stories order by id desc limit 30"
            ),
            logs=db.rows("select * from logs order by id desc limit 100"),
        )

    @ui.get("/state")
    async def state(request: Request):
        data = await db.tx(snapshot)
        data["user"] = auth.session(request.cookies.get(COOKIE, ""))
        return data

    @ui.get("/story-prompts/{device_id}")
    async def story_prompts(device_id: str):
        values = await db.tx(db.story_prompts, device_id)
        if values is None:
            return JSONResponse({"error": "请选择一台 Client1 设备"}, 404)
        return dict(
            values=values,
            defaults=dict(
                pitch_prompt=bedtime.DEFAULT_PITCH, write_prompt=bedtime.DEFAULT_WRITE
            ),
            limit=bedtime.PROMPT_LIMIT,
        )

    def operation(action, p):
        k = p.get("id")
        if action == "register":
            token = secrets.token_hex(24)
            return JSONResponse(
                dict(token=token, id=db.register(p["role"], token)), 201
            )
        if action == "bind":
            db.bind(p["a"], p["b"])
        elif action == "unbind":
            hub.unbind(k)
        elif action == "delete":
            hub.remove(k)
        elif action == "message":
            db.message(k, p["pair"], p.get("due", now()), p["audio"])
        elif action == "cancel":
            db.cancel(p["sender"], k)
        elif action == "config":
            fields = [p[n] for n in ("name", "persona", "model", "voice", "memory")]
            v, w, r = p["volume"], p["wake"], p["rate"]
            require(
                db.device(k)
                and all(isinstance(x, str) and len(x) <= 3000 for x in fields)
                and fields[0].strip()
                and fields[2].strip()
                and type(v) == int
                and 0 <= v <= 90
                and w in (0, 1, 2, 3, 4)
                and type(r) in (int, float)
                and 0.5 <= r <= 2,
                "配置无效",
            )
            db.write(
                "update devices set name=?,persona=?,model=?,voice=?,memory=?,volume=?,wake=?,rate=? where id=?",
                *fields,
                v,
                int(w),
                r,
                k,
            )
            hub.config(k)
            db.log(k, "更新配置")
        elif action == "story-prompts":
            require(db.story_prompts(k) is not None, "请选择一台 Client1 设备")
            prompts = [p.get("pitch_prompt"), p.get("write_prompt")]
            require(
                all(
                    isinstance(x, str) and len(x) <= bedtime.PROMPT_LIMIT
                    for x in prompts
                ),
                f"选题和文稿提示词均须为文本，每项最多 {bedtime.PROMPT_LIMIT:,} 字符",
            )
            pitch, write = (
                value if value.strip() and value != default else None
                for value, default in zip(
                    prompts, (bedtime.DEFAULT_PITCH, bedtime.DEFAULT_WRITE)
                )
            )
            db.write(
                "update devices set pitch_prompt=?,write_prompt=? where id=?",
                pitch,
                write,
                k,
            )
            db.log(k, "更新故事提示词")
        elif action == "ota":
            s = hub.users.get(k)
            url = p["url"]
            require(isinstance(url, str))
            u = urlsplit(url)
            sha = p["sha"]
            require(
                s
                and s.out is not None
                and s.mode == IDLE
                and (s.v2 or os.getenv("ALLOW_LEGACY_OTA") == "1")
                and p["role"] == db.device(k)["role"]
                and u.scheme == "https"
                and u.hostname
                and not u.username
                and len(url) <= 500
                and re.fullmatch("[a-f0-9]{64}", sha),
                "升级参数无效或设备非空闲",
            )
            if s.v2 and os.getenv("RELEASE_ONLY") == "1":
                manifest = json.loads((ROOT / "releases" / (sha + ".json")).read_text())
                require(
                    manifest["role"] == p["role"]
                    and manifest["identity"] == "nvs-v2"
                    and manifest["sha256"] == sha
                    and not manifest["dev"]
                    and manifest["board"] == "waveshare/esp32-s3-audio-board"
                    and manifest["minimum_gateway"] <= 2
                )
            hub.state(s, UPDATE, url=url, sha=sha)
            db.log(k, "开始升级 " + sha)
        else:
            return JSONResponse({}, 404)
        return {"ok": True}

    @ui.post("/{action}")
    async def change(action: str, request: Request):
        try:
            b = bytearray()
            async for part in request.stream():
                require(len(b) + len(part) <= 2600000)
                b.extend(part)
            p = json.loads(b)
            require(
                isinstance(p, dict)
                and all(
                    isinstance(v, (str, int, float, bool, type(None)))
                    for v in p.values()
                )
            )
            if action == "message":
                data = base64.b64decode(p["audio"], validate=True)
                require(320 <= len(data) <= 1920000 and len(data) % 2 == 0)
                await db.tx(validate_pair, p)
                p["audio"] = await asyncio.to_thread(db.save, data)
            return await db.tx(operation, action, p)
        except (
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
            FileNotFoundError,
        ) as e:
            return JSONResponse(
                {
                    "error": str(e)
                    if action in ("delete", "story-prompts")
                    else "请求参数无效、设备忙或绑定已变更"
                },
                400,
            )

    def validate_pair(p):
        require(db.peer(p["id"])[0] == p["pair"])

    return ui, gateway


async def main():
    os.umask(0o077)
    load_dotenv(ROOT / ".env")
    ui, gw = create(ROOT / "data/audio.db", Auth())
    opts = dict(access_log=False, log_level="info")
    a = uvicorn.Server(
        uvicorn.Config(
            ui,
            host=os.getenv("ADMIN_BIND", "127.0.0.1"),
            port=int(os.getenv("ADMIN_PORT", 8791)),
            **opts,
        )
    )
    g = uvicorn.Server(
        uvicorn.Config(
            gw,
            host=os.getenv("BIND", "127.0.0.1"),
            port=int(os.getenv("DEVICE_PORT", 8790)),
            ws_max_size=8192,
            ws_ping_interval=2,
            ws_ping_timeout=5,
            ws_per_message_deflate=False,
            **opts,
        )
    )
    async with ui.router.lifespan_context(ui):
        a.config.lifespan = "off"
        g.config.lifespan = "off"
        tasks = [asyncio.create_task(x.serve()) for x in (a, g)]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        a.should_exit = g.should_exit = True
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
