"""Exercise the deployed gateway image with a disposable raycast station and two WebRTC peers."""
import asyncio
from contextlib import AsyncExitStack
import json
import os
import socket
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
import uvicorn
import websockets


async def until(predicate):
    async with asyncio.timeout(8):
        while not predicate():
            await asyncio.sleep(.02)


async def run(directory):
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{directory}/drive.db"
    os.environ["SECRET_KEY"] = os.urandom(32).hex()
    from app import main as gw
    from app.models import CarNavigation
    from app.station_options import new_visit

    async with gw.engine.begin() as conn:
        await conn.run_sync(gw.Base.metadata.create_all)
    async with gw.AsyncSessionLocal.begin() as db:
        owner = gw.User(email="trial", password_hash="unused")
        db.add(owner)
        await db.flush()
        station = gw.Lobby(owner_id=owner.id, name="Drive trial", access_key="trial", ros_host="",
                           ros_port=0, robot_preset=True, game_style=gw.SERVER_MAP, is_virtual=True)
        db.add(station)
        await db.flush()
        db.add_all([new_visit(owner.id, station.id),
                    CarNavigation(driver_id=owner.id, station_id=station.id, revision=1),
                    gw.UserSubscription(user_id=owner.id, plan_id=gw.DEFAULT_SUBSCRIPTION_PLAN_ID, status="active"),
                    gw.VirtualPlayer(namespace="trial", name="trial", lobby_id=station.id, x=0, y=0, yaw=0)])
    token = gw.create_access_token({"sub": str(owner.id)})
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{listener.getsockname()[1]}/api"
    server = uvicorn.Server(uvicorn.Config(gw.app, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    await until(lambda: server.started)
    gw.RTCPeerConnection = lambda: RTCPeerConnection(RTCConfiguration(iceServers=[]))

    def request(path, body=None, headers=None, method=None):
        req = Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", **(headers or {})})
        try:
            with urlopen(req, timeout=15) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    async with AsyncExitStack() as stack:
        async def shutdown():
            server.should_exit = True
            await serving
            await gw.engine.dispose()
        stack.push_async_callback(shutdown)
        status, publication = await asyncio.to_thread(request, f"/stations/{station.id}/workflow")
        assert status == 200 and publication["entry"] == "Drive@2"
        assert publication["session_defaults"] == {"camera_session":"driver_session"}

        async def device():
            ws = await stack.enter_async_context(websockets.connect(base.replace("http", "ws") + "/car/session"))
            await ws.send(json.dumps({"type":"authenticate","token":token}))
            device_id = json.loads(await ws.recv())["id"]
            code, _ = await asyncio.to_thread(request, "/car/devices", {"device_id":device_id, "capabilities":[]}, {}, "PUT")
            assert code == 200
            return device_id

        first_device, second_device = await device(), await device()

        async def connect(name, device_id):
            pc = gw.RTCPeerConnection()
            stack.push_async_callback(pc.close)
            pc.addTransceiver("video", direction="recvonly")
            driver = pc.createDataChannel("driver")
            control = pc.createDataChannel("control")
            state = {}
            driver.on("message", lambda msg: state.update(json.loads(msg)))
            await pc.setLocalDescription(await pc.createOffer())
            status, answer = await asyncio.to_thread(request, "/robots/trial/webrtc", {
                "sdp": pc.localDescription.sdp, "type": "offer", "client_id": name, "device_id":device_id})
            assert status == 200, status
            await pc.setRemoteDescription(RTCSessionDescription(**answer))
            await until(lambda: driver.readyState == "open")
            driver.send('{"type":"status"}')
            await until(lambda: state.get("workflow") == publication["digest"])
            return pc, driver, control, state

        async def velocity(state, grant, expected):
            status, _ = await asyncio.to_thread(request, "/robots/trial/cmd_vel", {"linear_x": .3},
                {"X-Drive-Session":state["session"], "X-Drive-Grant":grant})
            assert status == expected, (status, expected)

        a, driver, control, state = await connect("first", first_device)
        _, second, camera, other = await connect("second", second_device)
        driver.send('{"type":"claim","role":"both"}')
        await until(lambda: all("grant" in role for role in state["roles"].values()))
        motion = state["roles"]["driver"]
        old_camera = state["roles"]["camera"]["grant"]
        player = gw.virtual_ns_world["trial"].players["trial"]
        await velocity(state, motion["grant"], 200)
        await until(lambda: player.lin > 0)
        await until(lambda: player.lin == 0)
        await velocity(other, motion["grant"], 403)
        async def layout(role):
            status, _ = await asyncio.to_thread(request, "/car/layout", {"driver_id":owner.id, "separate_control":role}, {}, "PUT")
            assert status == 200
        await layout("camera")
        await until(lambda: not state["roles"]["camera"]["eligible"])
        assert "grant" in state["roles"]["driver"]
        code, car = await asyncio.to_thread(request, "/car")
        assert code == 200 and car["station"] == station.id
        split = next(g for g in car["layout"]["groups"] if g.get("split_control") == "camera")
        async def claim(device_id, expected):
            code, _ = await asyncio.to_thread(request, f"/car/seats/{station.id}",
                {"device_id":device_id,"seat":split["name"],"acknowledge":True}, {}, "PUT")
            assert code == expected, code
        await claim(first_device, 409)
        await claim(second_device, 200)
        await until(lambda: other["roles"]["camera"]["available"] and not other["roles"]["driver"]["eligible"])
        second.send(json.dumps({"type":"claim","role":"camera","acknowledged":other["elsewhere"]}))
        await until(lambda: "grant" in other["roles"]["camera"])
        def pan(channel, grant):
            channel.send(json.dumps({"type":"camera_ptz","pan_delta": .2,"tilt_delta":0,"driver_grant":grant}))
        initial = player.camera_pan
        pan(control, old_camera)
        await asyncio.sleep(.15)
        assert player.camera_pan == initial
        pan(camera, other["roles"]["camera"]["grant"])
        await until(lambda: player.camera_pan != initial)
        await velocity(state, motion["grant"], 200)
        await a.close()
        await until(lambda: gw.control_aggregators["trial"].driver_seat.occupants["driver"].session is None)
        await velocity(state, motion["grant"], 403)
        _, reconnect, _, resumed = await connect("reconnect", first_device)
        reconnect.send(json.dumps({"type":"resume","role":"driver","resume":motion["resume"]}))
        await until(lambda: "grant" in resumed["roles"]["driver"])
        await velocity(resumed, motion["grant"], 403)
        await velocity(resumed, resumed["roles"]["driver"]["grant"], 200)
        await velocity(other, other["roles"]["camera"]["grant"], 403)
        await layout(None)
        await until(lambda: "grant" not in other["roles"]["camera"] and resumed["roles"]["camera"]["available"])
        reconnect.send(json.dumps({"type":"claim","role":"both","acknowledged":resumed["elsewhere"]}))
        await until(lambda: all("grant" in info for info in resumed["roles"].values()))
        print("PASS car split, distinct device claim, merge, Drive publication, atomic claim, camera handoff, simulated motion, expiry, REST scope and reconnect.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(directory))
