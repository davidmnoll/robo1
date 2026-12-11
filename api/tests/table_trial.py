"""From api: PYTHONPATH=. .venv/bin/python tests/table_trial.py (Node 24+)."""
import asyncio
from contextlib import AsyncExitStack
import json
import logging
import os
from pathlib import Path
import socket
import tempfile
from urllib.request import Request, urlopen

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
import uvicorn
import websockets


async def exercise(root):
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{root}/trial.db"
    os.environ["SECRET_KEY"] = os.urandom(32).hex()
    from app import main as gw
    from app.routers import table_routes
    from unittest.mock import patch

    async with gw.engine.begin() as db:
        await db.run_sync(gw.Base.metadata.create_all)
    async with gw.AsyncSessionLocal.begin() as db:
        owner = gw.User(email="table-trial", password_hash=gw.hash_password("trial-password"))
        db.add(owner)
        await db.flush()
        db.add(gw.Lobby(owner_id=owner.id, name="Table", access_key="trial", game_style="remote",
                        ros_host="", ros_port=0))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    base = f"127.0.0.1:{port}/api"
    server = uvicorn.Server(uvicorn.Config(gw.app, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    token = None

    async def request(method, path, body):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = Request("http://" + base + path, method=method, data=json.dumps(body).encode(), headers=headers)

        def read():
            with urlopen(req, timeout=20) as response:
                return json.load(response)
        return await asyncio.to_thread(read)

    async with AsyncExitStack() as stack:
        logging.getLogger("aioice").setLevel(logging.WARNING)
        stack.enter_context(patch.object(table_routes, "RTCPeerConnection",
                                         lambda: RTCPeerConnection(RTCConfiguration(iceServers=[]))))
        async def shutdown():
            server.should_exit = True
            await serving
            await gw.engine.dispose()
        stack.push_async_callback(shutdown)
        while not server.started:
            if serving.done():
                serving.result()
            await asyncio.sleep(.02)
        auth = await request("POST", "/auth/login", {"email": owner.email, "password": "trial-password"})
        token = auth["access_token"]
        await request("PUT", "/stations/1/entry", {"groups": [{"name": name, "distinct_session": True}
                                                              for name in ("Red", "Blue")], "requirements": []})
        await request("POST", "/car/prepare/1", {})
        devices = []
        for name in ("Red", "Blue"):
            session = await stack.enter_async_context(websockets.connect("ws://" + base + "/car/session"))
            await session.send(json.dumps({"type": "authenticate", "token": token}))
            device = json.loads(await session.recv())["id"]
            devices.append(device)
            await request("PUT", "/car/devices", {"device_id": device, "capabilities": []})
            await request("PUT", "/car/seats/1", {"device_id": device, "seat": name, "acknowledge": True})
        await request("PUT", "/car/navigation", {"driver_id": owner.id, "station_id": 1})

        async def start_host():
            proc = await asyncio.create_subprocess_exec(
                "node", "--localstorage-file=" + str(root / "host.store"),
                str(Path(__file__).resolve().parents[2] / "virtual-lobby/tests/table-peer.mjs"),
                "ws://" + base + "/internal/ws/lobbies?desktop=1",
                env={**os.environ, "TABLE_TRIAL_TOKEN": token}, stdout=asyncio.subprocess.PIPE)

            async def stop():
                if proc.returncode is None:
                    proc.terminate()
                    await proc.wait()
            stack.push_async_callback(stop)
            if await proc.stdout.readline() != b"ready\n":
                raise RuntimeError("Desktop table host did not register")
            return stop

        async def client(device):
            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            stack.push_async_callback(pc.close)
            channel = pc.createDataChannel("table")
            pc.addTransceiver("audio", direction="recvonly")
            messages = asyncio.Queue()
            channel.on("message", lambda wire: messages.put_nowait(json.loads(wire)))
            channel.on("open", lambda: channel.send('{"type":"sync"}'))
            await pc.setLocalDescription(await pc.createOffer())
            answer = await request("POST", "/lobbies/1/table/offer",
                                   {"device_id": device, "sdp": pc.localDescription.sdp})
            await pc.setRemoteDescription(RTCSessionDescription(**answer))

            async def frame(kind, after=-1):
                while True:
                    msg = await asyncio.wait_for(messages.get(), 12)
                    if msg["type"] == kind and msg["revision"] > after:
                        return msg

            def action(name, rev):
                channel.send(json.dumps({"type": "action", "id": name, "revision": rev}))
            return pc, frame, action

        stop_host = await start_host()
        _, red_frame, red = await client(devices[0])
        revision = (await red_frame("snapshot"))["revision"]
        blue_pc, blue_frame, blue = await client(devices[1])
        await blue_frame("snapshot")
        for action in ("sit", "start", "roll", "score-12"):
            red(action, revision)
            revision = (await red_frame("patch", revision))["revision"]
        await blue_pc.close()
        await stop_host()
        stop_host = await start_host()
        snap = await red_frame("snapshot", revision-1)
        assert "Blue’s turn" in next(n["text"] for n in snap["nodes"] if n["id"] == "status")
        # A different transport reclaims the same authenticated car session and seat.
        _, blue_frame, blue = await client(devices[1])
        snap = await blue_frame("snapshot")
        assert snap["revision"] == revision
        assert "Your turn" in next(n["text"] for n in snap["nodes"] if n["id"] == "status")
        red("roll", revision)
        blue("roll", revision)
        next_frame = await blue_frame("patch", revision)
        assert next_frame["revision"] == revision + 1
        assert any(n["id"] == "roll" and not n["disabled"] for n in next_frame["nodes"])
        blue("score-12", revision+1)
        await blue_frame("patch", revision+1)
        await stop_host()
        audit = await asyncio.create_subprocess_exec(
            "node", "--localstorage-file=" + str(root / "host.store"), "-p",
            "JSON.stringify(JSON.parse(localStorage.getItem('trial')).round.result)",
            stdout=asyncio.subprocess.PIPE)
        data, _ = await audit.communicate()
        assert audit.returncode == 0
        evidence = json.loads(data)
        first, second = evidence["first"]["indices"], evidence["second"]["indices"]
        assert first[0] == second[0] and first[1] != second[1]
        print("Two authenticated car sessions completed one round across a host restart and WebRTC reconnect.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(asyncio.wait_for(exercise(Path(directory)), 70))
