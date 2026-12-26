"""Exercise supported device protocol combinations over loopback TCP sockets."""

import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import websockets

ROOT = Path(__file__).resolve().parents[1]
PY = """from app.main import create
from app.auth import Auth
from tests.fake_casdoor import handler
import httpx,sys,uvicorn,asyncio,socket
async def launch():
 ui,gw=create(sys.argv[1],Auth(client_id='cid',client_secret='s',redirect_uri='http://127.0.0.1/auth/callback',transport=httpx.MockTransport(handler))); sockets=[];servers=[]
 async with ui.router.lifespan_context(ui):
  for app in [ui,gw]:
   sock=socket.socket();sock.bind(('127.0.0.1',0));sockets.append(sock)
   srv=uvicorn.Server(uvicorn.Config(app,lifespan='off',access_log=False,log_level='error'));servers.append(srv);asyncio.create_task(srv.serve(sockets=[sock]))
  while not all(s.started for s in servers):await asyncio.sleep(.005)
  print(*(s.getsockname()[1] for s in sockets),flush=True)
  await asyncio.Event().wait()
asyncio.run(launch())"""


@pytest.mark.asyncio
@pytest.mark.parametrize("versions", ["11", "12", "22"])
async def test_wire(tmp_path, versions):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")}
    args = [sys.executable, "-c", PY, str(tmp_path / "wire.db")]
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=ROOT, env=env, stdout=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(120):
            port, wsport = (await proc.stdout.readline()).decode().split()
            async with httpx.AsyncClient(
                base_url="http://127.0.0.1:" + port,
                trust_env=False,
            ) as api:
                r = await api.get("/auth/login", follow_redirects=False)
                state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
                r = await api.get(
                    "/auth/callback",
                    params={"code": "ok", "state": state},
                    follow_redirects=False,
                )
                assert r.status_code == 303

                async def post(route, **params):
                    r = await api.post("/" + route, json=params)
                    r.raise_for_status()
                    return r.json()

                async def state():
                    return (await api.get("/state")).json()

                async def register(i):
                    role = "client" + str(i + 1)
                    p = await post("register", role=role)
                    headers = {
                        "Authorization": "Bearer " + p["token"],
                        "X-Role": role,
                        "X-Version": "test",
                    }
                    if versions[i] == "2":
                        headers.update(
                            {"X-Protocol": "2", "X-Audio": "pcm,opus;16000;20"}
                        )
                    return p["id"], websockets.connect(
                        "ws://127.0.0.1:" + wsport + "/device",
                        additional_headers=headers,
                        proxy=None,
                    )

                a, one = await register(0)
                b, two = await register(1)
                async with one as x, two as y:

                    async def mode(ws, n):
                        j = json.loads(await ws.recv())
                        assert j["id"] % 256 == n
                        return j["id"]

                    async def event(ws, id, e, **extra):
                        await ws.send(json.dumps(dict(id=id, event=e, **extra)))

                    for w in (x, y):
                        assert json.loads(await w.recv())["volume"] == 45
                    idle = await mode(x, 0)
                    await mode(y, 0)
                    await post("bind", a=a, b=b)
                    await event(x, idle, "dial")
                    for w in (x, y):
                        await event(w, await mode(w, 6), "ready")
                    u, v = await mode(x, 2), await mode(y, 2)
                    data = b"abc" if versions == "22" else b"abcd"
                    for source, dest, i, j in [(x, y, u, v), (y, x, v, u)]:
                        await source.send(i.to_bytes(4, "little") + data)
                        assert await dest.recv() == j.to_bytes(4, "little") + data
                    await event(y, v, "hangup")
                    await mode(x, 0)
                    await mode(y, 0)
                    snap = await state()
                    assert snap["calls"][0]["ended"]
                    p = snap["devices"][0]["pair"]["id"]
                    original = b"\x34\x12" * 1600
                    await post(
                        "message",
                        id=a,
                        pair=p,
                        due=0,
                        audio=base64.b64encode(original).decode(),
                    )
                    play = await mode(y, 4)
                    played = bytearray()
                    for seq in range(1, 5):
                        frame = await asyncio.wait_for(y.recv(), 2)
                        assert frame[:4] == play.to_bytes(4, "little")
                        played.extend(frame[4:])
                        await event(y, play, "ack", seq=seq)
                    assert any(played[:5120])
                    assert played[5120:9600] == bytes(4480)
                    assert played[9600:] == original
                    await mode(y, 0)
                    assert (await state())["messages"][0]["state"] == "played"
                    await post("unbind", id=b)
                    assert not (await state())["devices"][0].get("pair")
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
