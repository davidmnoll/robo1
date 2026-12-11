"""Local Chrome -> API -> WebRTC bridge -> ROS 2 Joy -> recording Rosmaster motor."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import socket
import tempfile
import time
from unittest.mock import AsyncMock, patch

from aiortc import RTCConfiguration, RTCPeerConnection
from fastapi.staticfiles import StaticFiles
import uvicorn

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ROBOT = "test_rover"


async def run(gw, count):
    from app.routers.public_bookings import GuestKey

    key = GuestKey()
    async with gw.engine.begin() as conn:
        await conn.run_sync(gw.Base.metadata.create_all)
    async with gw.AsyncSessionLocal.begin() as db:
        user = gw.User(email="fixture", password_hash="unused")
        db.add(user)
        await db.flush()
        lobby = gw.Lobby(
            owner_id=user.id,
            name="Drive fixture",
            is_public=True,
            access_key="fixture",
            ros_host="",
            ros_port=0,
        )
        db.add(lobby)
        await db.flush()
        db.add(gw.Bot(lobby_id=lobby.id, name="Rover", ros_namespace=ROBOT))
        db.add(
            gw.StationBookingPage(
                lobby_id=lobby.id,
                settings={"enabled": True, "robot": ROBOT, "location": "Fixture"},
            )
        )
        now = datetime.utcnow()
        booking = gw.BillingSession(
            lobby_id=lobby.id,
            bot_namespace=ROBOT,
            status="active",
            guest_key_hash=key.digest,
            scheduled_start=now - timedelta(minutes=1),
            scheduled_end=now + timedelta(hours=1),
        )
        db.add(booking)
        await db.flush()
        fragment = key.fragment(booking.id)

    @gw.app.get("/clock")
    async def clock():
        return time.monotonic()

    gw.app.mount("/", StaticFiles(directory=ROOT / "web/dist"))
    events = []
    offer, pong = asyncio.Queue(), asyncio.Queue()
    errors = []
    async with AsyncExitStack() as cleanup:
        cleanup.enter_context(
            patch.object(gw, "_get_ice_servers", return_value={"iceServers": []})
        )
        cleanup.enter_context(
            patch.object(
                gw,
                "RTCPeerConnection",
                lambda: RTCPeerConnection(RTCConfiguration(iceServers=[])),
            )
        )
        sock = cleanup.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/booking.html#{fragment}"
        server = uvicorn.Server(
            uvicorn.Config(gw.app, lifespan="off", log_level="error", access_log=False)
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))

        async def shutdown():
            server.should_exit = True
            await serving

        cleanup.push_async_callback(shutdown)
        while not server.started:
            await asyncio.sleep(0.02)

        volumes = [
            ("ros-bridge", "/bridge"),
            ("bots/rosmaster-a1_pi/rosmaster_robot", "/rover"),
            ("api/tests/drive_disconnect", "/test"),
        ]
        mounts = [
            arg for src, dst in volumes for arg in ("-v", f"{ROOT / src}:{dst}:ro")
        ]
        station = await asyncio.create_subprocess_exec(
            "docker",
            "run",
            "--rm",
            "-i",
            "-p",
            "127.0.0.1:45740-45747:45740-45747/udp",
            *mounts,
            "-e",
            "PYTHONPATH=/bridge:/rover",
            "-e",
            "ENABLE_SLAM=0",
            "-e",
            "ROS_LOCALHOST_ONLY=1",
            "-e",
            "RCUTILS_LOGGING_USE_STDOUT=0",
            "robo1-drive-disconnect",
            "python3",
            "/test/station.py",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )

        def send(msg):
            station.stdin.write(json.dumps(msg).encode() + b"\n")

        async def receive():
            async for line in station.stdout:
                data = json.loads(line)
                if data["kind"] == "offer":
                    await offer.put(data["payload"])
                elif data["kind"] == "pong":
                    await pong.put(data["t"])
                else:
                    events.append(data)

        reader = asyncio.create_task(receive())

        async def close_station():
            if station.returncode is None:
                station.stdin.close()
            await asyncio.wait_for(station.wait(), 15)
            await reader

        cleanup.push_async_callback(close_station)
        reply = AsyncMock()
        payload = await asyncio.wait_for(offer.get(), 30)
        lines = []
        for line in payload["sdp"].splitlines():
            if line.startswith("a=candidate:") and " typ host" in line:
                parts = line.split()
                parts[4] = "127.0.0.1"
                line = " ".join(parts)
            lines.append(line)
        payload["sdp"] = "\r\n".join(lines) + "\r\n"
        with patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
            await gw.handle_forwarder_offer(reply, payload, lobby.id)
        send(reply.send_json.await_args.args[0])
        async with asyncio.timeout(25):
            while gw.hop1_control_channels[ROBOT].readyState != "open":
                await asyncio.sleep(0.05)

        async def calibrate():
            samples = []
            for _ in range(12):
                a = time.monotonic()
                send({"type": "ping"})
                remote = await asyncio.wait_for(pong.get(), 2)
                b = time.monotonic()
                samples.append(((b - a) * 500, (a + b) / 2 - remote))
            return min(samples)

        agg = gw.get_or_create_control_aggregator(ROBOT)
        cleanup.callback(agg.stop)
        api_inputs = []
        original = agg.push_command

        def observe(key, message):
            api_inputs.append((time.monotonic(), json.loads(message)["axes"][1]))
            original(key, message)

        cleanup.enter_context(patch.object(agg, "push_command", observe))
        for i in range(count):
            direction = ("forward", "reverse")[i % 2]
            events.clear()
            api_inputs.clear()
            uncertainty, offset = await calibrate()
            proc = await asyncio.create_subprocess_exec(
                "node",
                str(HERE / "browser.cjs"),
                url,
                direction,
                stdout=asyncio.subprocess.PIPE,
            )
            output, _ = await asyncio.wait_for(proc.communicate(), 60)
            if proc.returncode:
                raise RuntimeError("Chrome trial failed")
            browser = json.loads(output)
            await asyncio.sleep(1)
            err_after, off_after = await calibrate()
            uncertainty += (
                browser["clockErrorMs"] + abs(off_after - offset) * 1000 + err_after
            )
            start = browser["last"]
            received = [t for t, speed in api_inputs if speed]
            if len(received) != 8:
                raise AssertionError(
                    f"Expected eight driving inputs at the API, received {len(received)}"
                )
            api_last = received[-1]

            def nonzero(kind):
                return [e for e in events if e["kind"] == kind and e["speed"]]

            bridge_last = nonzero("bridge")[-1]["t"]
            dds_last = nonzero("dds")[-1]["t"]
            motors = [e for e in events if e["kind"] == "motor"]
            if not any(
                abs(e["speed"]) >= 0.249 and e["t"] + offset <= start for e in motors
            ):
                raise AssertionError(
                    "Did not reach steady driving speed before disconnect"
                )
            zero = next(
                e["t"] for e in motors if e["t"] >= dds_last and e["speed"] == 0
            )
            if motors[-1]["t"] - zero < 0.3 or any(
                e["speed"] for e in motors if e["t"] >= zero
            ):
                raise AssertionError("Motor did not remain stopped")
            elapsed = (zero + offset - start) * 1000
            print(
                f"{i + 1} {direction}: API last input {(api_last - start) * 1000:.1f} ms, "
                f"bridge last drive {(bridge_last + offset - start) * 1000:.1f} ms, "
                f"ROS last drive {(dds_last + offset - start) * 1000:.1f} ms, motor zero {elapsed:.1f} ms "
                f"(clock uncertainty <= {uncertainty:.1f} ms)",
                flush=True,
            )
            if elapsed + uncertainty > 500:
                errors.append(i + 1)
        if errors:
            raise AssertionError(f"500 ms stop budget exceeded in trials {errors}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=6)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("at least one trial is required")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp}/fixture.db"
        from app import main as gw

        logging.getLogger().setLevel(logging.WARNING)
        asyncio.run(run(gw, args.trials))
