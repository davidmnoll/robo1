"""From api: PYTHONPATH=. .venv/bin/python tests/table_trial.py (Node 24+)."""
import asyncio
from contextlib import AsyncExitStack, suppress
import json
import logging
import os
from pathlib import Path
import socket
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
import uvicorn
import websockets


async def exercise(root):
    if "--friends" in sys.argv and "--dev" in sys.argv:
        raise ValueError("The friends trial uses two isolated local fixture accounts")
    async with AsyncExitStack() as stack:
        if "--dev" in sys.argv:
            base = "https://dev.robo1.app/api"
            credentials = {"email":os.environ["ROBO1_TRIAL_USER"], "password":os.environ["ROBO1_TRIAL_PASSWORD"]}
        else:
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
                if "--friends" in sys.argv:
                    db.add(gw.User(email="trial-rider",password_hash=owner.password_hash))

            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            base = f"127.0.0.1:{port}/api"
            server = uvicorn.Server(uvicorn.Config(gw.app, lifespan="off", log_level="error"))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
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
            base = "http://" + base
            credentials = {"email":owner.email, "password":"trial-password"}
        await play(root, stack, base, credentials)


async def exercise_host_handoff(stack, request, wsbase, token, sid):
    second = (await request("POST", "/lobbies", {"name":"Concurrent host trial","game_style":"remote"}))["id"]
    stack.push_async_callback(request, "DELETE", f"/lobbies/{second}")
    async def connect(lid):
        ws = await stack.enter_async_context(websockets.connect(wsbase + "/internal/ws/lobbies?desktop=1"))
        await ws.send(json.dumps({"lobby": lid, "token": token}))
        return ws

    async def send(ws, **payload):
        await ws.send(json.dumps(payload))

    async def receive(ws, *types):
        async with asyncio.timeout(12):
            while True:
                event = json.loads(await ws.recv())
                if event["type"] in types:
                    return event

    map_host = dict(type="register_virtual_host", car_host=True, render_video=True, host_protocol=1)
    screen = dict(type="register_studio", presentation="screen", host_protocol=1)
    old = await connect(sid)
    await send(old, **map_host)
    await receive(old, "registered_virtual_host")
    await send(old, type="add_element", element_type="wall", x=17)
    await receive(old, "ack")
    candidate = await connect(sid)
    await send(candidate, **screen)
    ticket = (await receive(candidate, "studio_error"))["replace_host"]
    await send(candidate, **screen, replace_host=ticket)
    await receive(old, "studio_retire")
    await send(old, type="add_element", element_type="wall", x=23)
    # The old window has received retirement but hasn't released its resources.
    # A different station can still start while the candidate waits.
    independent = await connect(second)
    await send(independent, **screen)
    await receive(independent, "studio_ready")
    try:
        await asyncio.wait_for(receive(candidate, "studio_ready"), .15)
        raise AssertionError("Replacement became ready before its predecessor stopped")
    except asyncio.TimeoutError:
        pass
    await old.close()
    await receive(candidate, "studio_ready")
    third = await connect(sid)
    await send(third, **map_host, replace_host=ticket)
    assert "changed" in (await receive(third, "studio_error"))["detail"]
    await send(third, **map_host)
    fresh = (await receive(third, "studio_error"))["replace_host"]
    assert fresh != ticket
    await send(third, **map_host, replace_host=fresh)
    await receive(candidate, "studio_retire")
    await candidate.close()
    await receive(third, "registered_virtual_host")
    await send(third, type="get_world_state")
    elements = (await receive(third, "world_state"))["elements"]
    assert [element["x"] for element in elements] == [17]
    await third.close()
    await independent.close()
    print("Map/screen handoff fenced stale map edits and replacement tickets; concurrent station kept hosting.")


async def play(root, stack, base, credentials):
    wsbase = base.replace("http", "ws", 1)
    token = None

    async def request(method, path, body=None, *, bearer=None):
        headers = {"Content-Type": "application/json"}
        if bearer or token:
            headers["Authorization"] = "Bearer " + (bearer or token)
        req = Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=headers)

        def read():
            with urlopen(req, timeout=20) as response:
                return json.load(response)
        return await asyncio.to_thread(read)

    auth = await request("POST", "/auth/login", credentials)
    token = auth["access_token"]
    uid = auth["user"]["id"]
    car = await request("GET", "/car")
    if car["station"] or car["proposal"] or len(car["members"]) != 1 or car["driver"] != uid:
        raise RuntimeError("Use a dedicated idle solo trial account")
    sid = (await request("POST", "/lobbies", {"name":"Published table trial","game_style":"remote"}))["id"]
    stack.push_async_callback(request, "DELETE", f"/lobbies/{sid}")
    await exercise_host_handoff(stack, request, wsbase, token, sid)
    station_path = f"/stations/{sid}"
    friends = "--friends" in sys.argv
    rider_token = token
    if friends:
        login = await request("POST","/auth/login",{"email":"trial-rider","password":"trial-password"})
        rider_token = login["access_token"]
        await request("POST","/friends",{"username":"trial-rider"})
        await request("POST","/friends",{"username":credentials["email"]},bearer=rider_token)
        await request("POST","/car/invite/"+str(login["user"]["id"]))
        await request("POST","/car/join/"+str(uid),bearer=rider_token)
    custom = "--custom" in sys.argv
    artifact = (json.loads((Path(__file__).resolve().parents[2] / "shared/composition/examples/relay-practice.json").read_text())
                if custom else {"entry":"PlayTable@1"})
    # Put the second player first in the declaration and gateway roster. The
    # child invocation still binds its first turn to the named starter input.
    reversed_inputs = custom and "--reverse-inputs" in sys.argv
    if reversed_inputs:
        old = artifact["entry"]
        name = artifact["entry"] = "RelayPractice@2"
        graph = artifact["definitions"][name] = artifact["definitions"].pop(old)
        graph["implements"] = name
        artifact["contracts"][name] = artifact["contracts"].pop(old)
        inputs = artifact["contracts"][artifact["entry"]]["inputs"]
        inputs[1], inputs[2] = inputs[2], inputs[1]
    if custom and friends:
        artifact["interchangeable_sessions"] = ["starter","finisher"]
    publication = await request("PUT", station_path+"/workflow", artifact)
    assert await request("PUT", station_path+"/workflow", publication) == publication
    assert await request("GET", station_path+"/workflow") == publication
    expected = [("Starter","starter"), ("Finisher","finisher")] if custom else [("Red","red"), ("Blue","blue")]
    if reversed_inputs:
        expected.reverse()
    seats = [label for label, _ in expected]
    def bindings(groups):
        return [(g["name"],g["workflow_input"]) for g in groups]
    assert bindings((await request("GET", station_path+"/entry"))["groups"]) == expected
    async def picker():
        stations = (await request("GET", "/lobbies"))["items"]
        return next(s["car_access"] for s in stations if s["id"] == sid)
    assert (await picker())["open_groups"] == seats
    if not friends:
        await request("POST", f"/car/prepare/{sid}", {})
        assert bindings((await request("GET", "/car"))["layout"]["groups"]) == expected
    devices = []
    connections = []
    device_tokens = {}
    for name, bearer in zip(seats,(token,rider_token)):
        session = await stack.enter_async_context(websockets.connect(wsbase + "/car/session"))
        await session.send(json.dumps({"type": "authenticate", "token": bearer}))
        device = json.loads(await session.recv())["id"]
        devices.append(device)
        device_tokens[device] = bearer
        connections.append((session,device))
        await request("PUT", "/car/devices", {"device_id": device, "capabilities": [], "handlers":["TakeTurn@1"]}, bearer=bearer)
        if friends:
            continue
        await request("PUT", f"/car/seats/{sid}", {"device_id": device, "seat": name, "acknowledge": True})
        assert (await picker())["open_groups"] == (seats[1:] if name==seats[0] else [])
    assert (await picker())["allowed"]
    if reversed_inputs:
        devices.reverse()  # From here on, use turn order instead of declaration order.
        seats.reverse()
    async def maintain_claims():
        while True:
            await asyncio.sleep(25)
            for conn, device in connections:
                await conn.send("ping")
                await request("PUT", "/car/devices", {"device_id":device,"capabilities":[]}, bearer=device_tokens[device])
    heartbeat = asyncio.create_task(maintain_claims())
    async def stop_heartbeat():
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
    stack.push_async_callback(stop_heartbeat)
    await request("PUT", "/car/navigation", {"driver_id": uid, "station_id": sid})

    if friends:
        proposal = (await request("GET","/car"))["proposal"]
        await request("PUT","/car/navigation",{"driver_id":uid,"station_id":sid,"ballot":proposal["ballot"]},bearer=rider_token)
        assert (await request("GET","/car"))["station"] == sid

    async def start_host(replace=False):
        proc = await asyncio.create_subprocess_exec(
            "node", "--localstorage-file=" + str(root / "host.store"),
            str(Path(__file__).resolve().parents[2] / "virtual-lobby/tests/table-peer.mjs"),
            wsbase + "/internal/ws/lobbies?desktop=1",
            env={**os.environ, "TABLE_TRIAL_TOKEN": token, "TABLE_TRIAL_STATION":str(sid),
                 "TABLE_TRIAL_REPLACE":str(int(replace))}, stdout=asyncio.subprocess.PIPE)

        async def stop():
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()
        stack.push_async_callback(stop)
        if await proc.stdout.readline() != b"ready\n":
            raise RuntimeError("Desktop table host did not register")
        return stop

    ice = await request("GET", "/ice-servers") if base.startswith("https:") else {"iceServers":[]}
    async def client(device):
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[RTCIceServer(**s) for s in ice["iceServers"]]))
        stack.push_async_callback(pc.close)
        channel = pc.createDataChannel("table")
        pc.addTransceiver("audio", direction="recvonly")
        messages = asyncio.Queue()
        channel.on("message", lambda wire: messages.put_nowait(json.loads(wire)))
        channel.on("open", lambda: channel.send('{"type":"sync"}'))
        await pc.setLocalDescription(await pc.createOffer())
        answer = await request("POST", f"/lobbies/{sid}/table/offer",
                               {"device_id": device, "sdp": pc.localDescription.sdp}, bearer=device_tokens.get(device))
        await pc.setRemoteDescription(RTCSessionDescription(**answer))

        async def frame(kind, after=-1):
            while True:
                msg = await asyncio.wait_for(messages.get(), 12)
                if msg["type"] == kind and msg["revision"] > after:
                    return msg

        def action(name, rev):
            channel.send(json.dumps({"type": "action", "id": name, "revision": rev}))
        return pc, frame, action

    try:
        await client("unclaimed-session")
        raise AssertionError("Unclaimed session admitted")
    except HTTPError as denied:
        assert denied.code == 403
    stop_host = await start_host()
    _, red_frame, red = await client(devices[0])
    revision = (await red_frame("snapshot"))["revision"]
    blue_pc, blue_frame, blue = await client(devices[1])
    await blue_frame("snapshot")
    blue("sit",revision)
    revision = (await red_frame("patch",revision))["revision"]
    # Starting a published table is shared; only the bound starter may roll.
    blue("start", revision)
    revision = (await red_frame("patch",revision))["revision"]
    blue("roll", revision)
    for action in ("roll", "score-12"):
        red(action, revision)
        revision = (await red_frame("patch", revision))["revision"]
    await blue_pc.close()
    async with websockets.connect(wsbase+"/internal/ws/lobbies?desktop=1") as old:
        await old.send(json.dumps({"lobby":sid,"token":token}))
        await old.send(json.dumps({"type":"register_studio","presentation":"board","workflows":["older"]}))
        while True:
            event = json.loads(await old.recv())
            if event["type"] == "studio_error":
                assert "does not support" in event["detail"]
                break
            assert event["type"] != "studio_ready"
    stop_host = await start_host(replace=True)
    snap = await red_frame("snapshot", revision-1)
    assert seats[1]+"’s turn" in next(n["text"] for n in snap["nodes"] if n["id"] == "status")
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
    async def saved():
        audit = await asyncio.create_subprocess_exec(
            "node", "--localstorage-file=" + str(root / "host.store"), "-p",
            "localStorage.getItem('trial')", stdout=asyncio.subprocess.PIPE)
        data, _ = await audit.communicate()
        assert audit.returncode == 0
        return json.loads(data)
    completed = await saved()
    parent = completed["parent"]
    assert parent["status"] == "finished" and parent["digest"] == publication["digest"]
    if custom:
        assert parent["result"] == {"finish": completed["round"]["result"]["second"]}
    else:
        assert parent["result"] == completed["round"]["result"]
    assert [list(seat["scores"]) for seat in completed["game"]["seats"]] == [["Chance"],["Chance"]]
    first, second = (completed["round"]["result"][k]["indices"] for k in ("first","second"))
    assert first[0] == second[0] and first[1] != second[1]
    revision += 2
    red("roll",revision)
    await red_frame("patch",revision)
    red("cancel-round",revision+1)
    await red_frame("patch",revision+1)
    red("score-0",revision+2)
    await stop_host()
    await start_host()
    snap = await red_frame("snapshot", revision+1)
    assert snap["revision"] == revision+2
    assert "Round stopped" in next(n["text"] for n in snap["nodes"] if n["id"]=="status")
    stopped = await saved()
    assert stopped["parent"]["status"] == "cancelled" and "round" not in stopped
    assert stopped["parent"]["id"] != parent["id"]
    print(f"Station {sid}: published round finished once, downgrade and unclaimed session denied, cancellation restored.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(asyncio.wait_for(exercise(Path(directory)), 180))
