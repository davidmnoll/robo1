"""Run from api with PYTHONPATH=. .venv/bin/python tests/simulate_audio.py.

Use a fresh process. Exercise the API offer handler and real WebRTC data/media
channels with synthetic tones and a temporary database. No speakers or mics.
"""
import asyncio
import hashlib
import json
import logging
import os
import tempfile
from collections import deque
from contextlib import AsyncExitStack
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from av import AudioFrame, VideoFrame

RATE = 48000
SAMPLES = 960
TONES = (450, 750, 1050, 1350)
ROBOT = "audio-simulation"


class Camera(VideoStreamTrack):
    async def recv(self):
        await asyncio.sleep(.1)
        frame = VideoFrame.from_ndarray(np.zeros((64, 64, 3), dtype=np.uint8), format="rgb24")
        frame.pts, frame.time_base = await self.next_timestamp()
        return frame


class Tone(AudioStreamTrack):
    def __init__(self, frequency):
        super().__init__()
        self.frequency = frequency
        self.pts = 0
        self.enabled = True
        self.deadline = 0.0

    async def recv(self):
        loop = asyncio.get_running_loop()
        self.deadline = max(self.deadline + SAMPLES / RATE, loop.time())
        await asyncio.sleep(max(0, self.deadline - loop.time()))
        phase = (np.arange(SAMPLES) + self.pts) * (2 * np.pi * self.frequency / RATE)
        pcm = (np.sin(phase) * (7000 if self.enabled else 0)).astype(np.int16)
        frame = AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        frame.pts = self.pts
        frame.sample_rate = RATE
        frame.time_base = Fraction(1, RATE)
        self.pts += SAMPLES
        return frame


class Probe:
    def __init__(self):
        self.frames = deque(maxlen=100)

    async def read(self, track):
        while True:
            frame = await track.recv()
            self.record(frame)

    def record(self, frame):
        samples = frame.to_ndarray()
        mono = samples[0] if frame.format.is_planar else samples.reshape(-1, len(frame.layout.channels))[:, 0]
        spectrum = np.abs(np.fft.rfft(mono.astype(float))) * 2 / len(mono)
        self.frames.append([spectrum[round(f * len(mono) / frame.sample_rate)] for f in TONES])

    def levels(self):
        if len(self.frames) < 5:
            raise RuntimeError("Insufficient decoded frames")
        return np.median(self.frames, axis=0).astype(int)


class Peer:
    def __init__(self, gw, user, cleanup):
        self.gw = gw
        self.user = user
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        cleanup.push_async_callback(self.pc.close)
        self.control = self.pc.createDataChannel("control")
        self.cap = self.pc.createDataChannel("cap")
        self.heads = {}
        self.probes = []

        @self.pc.on("track")
        def on_track(track):
            if track.kind == "audio":
                probe = Probe()
                self.probes.append(probe)
                task = asyncio.create_task(probe.read(track))
                cleanup.callback(task.cancel)
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def connect(self, mic, receive_group=False):
        self.pc.addTransceiver("video", direction="recvonly")
        self.pc.addTransceiver("audio", direction="recvonly")
        self.pc.addTransceiver(mic, direction="sendrecv" if receive_group else "sendonly")
        await self.negotiate()

    async def negotiate(self):
        await self.pc.setLocalDescription(await self.pc.createOffer())
        offer = self.gw.WebRTCOffer(sdp=self.pc.localDescription.sdp, type="offer", client_id="sim")
        answer = await self.gw.start_webrtc(ROBOT, offer, self.user)
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type="answer"))
        async with asyncio.timeout(10):
            while self.cap.readyState != "open" or self.control.readyState != "open":
                await asyncio.sleep(.02)

    def goal(self, path, body):
        wire = json.dumps(dict(path=path, verb="goal", body=body, prev=self.heads.get(path, "")))
        self.heads[path] = hashlib.sha256(wire.encode()).hexdigest()
        self.cap.send(wire)


async def simulate(gw):
    async with gw.engine.begin() as conn:
        await conn.run_sync(gw.Base.metadata.create_all)
    async with gw.AsyncSessionLocal.begin() as db:
        users = [gw.User(email=name+"@example.invalid", password_hash="unused") for name in ("talker", "listener")]
        db.add_all(users)
        await db.flush()
        station = gw.Lobby(owner_id=users[0].id, name="Audio simulation", access_key="local-fixture", ros_host="", ros_port=0)
        db.add(station)
        await db.flush()
        db.add(gw.Bot(lobby_id=station.id, name="Sim", ros_namespace=ROBOT))
        db.add(gw.LobbyMembership(lobby_id=station.id, user_id=users[1].id, role="pilot"))

    failures = []
    def check(label, passed, detail):
        print(f"{'PASS' if passed else 'FAIL'} {label}: {detail}", flush=True)
        if not passed:
            failures.append(label)

    async with AsyncExitStack() as cleanup:
        # Host-only ICE candidates keep this test independent of external STUN.
        cleanup.enter_context(patch.object(gw, "RTCPeerConnection", lambda: RTCPeerConnection(RTCConfiguration(iceServers=[]))))
        host = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        cleanup.push_async_callback(host.close)
        first, second, mic, other_mic = map(Tone, TONES)
        speaker_probe = Probe()
        host.addTrack(Camera())
        host.addTransceiver(first, direction="sendrecv")
        host.addTransceiver(second, direction="sendonly")
        host.createDataChannel("telemetry")

        @host.on("track")
        def receive_speaker(track):
            if track.kind == "audio":
                task = asyncio.create_task(speaker_probe.read(track))
                cleanup.callback(task.cancel)
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

        @host.on("datachannel")
        def advertise_speaker(channel):
            if channel.label == "cap":
                channel.send(json.dumps(dict(
                    path=f"bot:{ROBOT}/audio/speaker/enabled", verb="proof", prev="",
                    body={"manifest": {"type": "bool", "writable": True}, "value": False})))

        await host.setLocalDescription(await host.createOffer())
        reply = AsyncMock()
        await gw.handle_forwarder_offer(reply, {"robot": ROBOT, "sdp": host.localDescription.sdp}, station.id)
        answer = reply.send_json.await_args.args[0]
        await host.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type="answer"))
        async with asyncio.timeout(10):
            while f"bot:{ROBOT}/audio/speaker/vote" not in gw.capability_broker.facts:
                await asyncio.sleep(.02)

        mixer = await gw.media_graph.activate_local_audio_mixer(
            lobby_id=station.id, node_id="sim", mode="mix", selected_input=None,
            input_specs=[(ROBOT, "audio/mic_1"), (ROBOT, "audio/mic_2")],
            resolve_track=lambda ns, port: gw.media_relay.subscribe(gw.robot_named_audio_tracks[(ns, port)], buffered=False),
            register_output_track=gw.robot_incoming_audio_tracks.__setitem__)
        cleanup.callback(mixer.track.stop)
        gw.lobby_resolved_routes[station.id] = {"user_audio_route": {"type": "audio_mixer", "output_namespace": mixer.output_namespace}}
        speaker = gw.browser_audio_relay_tracks[ROBOT]
        speaker_pcm = Probe()
        original_recv = speaker.recv
        async def observe_speaker():
            frame = await original_recv()
            speaker_pcm.record(frame)
            return frame
        cleanup.enter_context(patch.object(speaker, "recv", observe_speaker))
        talker, listener = [Peer(gw, user, cleanup) for user in users]
        await talker.connect(mic)
        await listener.connect(other_mic, receive_group=True)

        async def measure():
            await asyncio.sleep(.45)  # Let any pre-toggle RTP and jitter buffers drain.
            for probe in listener.probes:
                probe.frames.clear()
            async with asyncio.timeout(10):
                while not listener.probes or min(len(p.frames) for p in listener.probes) < 12:
                    await asyncio.sleep(.05)
            return np.array([probe.levels() for probe in listener.probes])

        key = f"{ROBOT}:{users[0].email}:sim"
        path = f"lobby:{station.id}/role/pilot/{key}/audio/produce"
        def route(group, robot=False):
            allow = []
            if group:
                allow.append(f"lobby:{station.id}/role/pilot/*")
            if robot:
                allow.append(f"lobby:{station.id}/role/bot/{ROBOT}/audio/consume")
            talker.goal(path, dict(channels="mono", sample_rate=RATE, active=group or robot, allow=allow))

        for label, group in [("initial group mute", False), ("group unmute", True), ("group re-mute", False), ("second unmute", True)]:
            if label != "initial group mute":
                route(group)
            levels = await measure()
            if label == "initial group mute":
                check("two station tones in the same decoded track", any(a > 400 and b > 400 for a,b,_,_ in levels), levels.tolist())
            level = max(levels[:, 2])
            applied = gw.user_audio_routing.get(key, {}).get("to_group", False)
            check(label, applied == group and (level > 400 if group else level < 100), f"server group={applied}, received mic amplitude={level}")

        second.enabled = False
        levels = await measure()
        check("remove second tone while first continues", any(a > 400 and b < 100 for a,b,_,_ in levels), levels.tolist())
        second.enabled = True
        levels = await measure()
        check("restore second tone", any(a > 400 and b > 400 for a,b,_,_ in levels), levels.tolist())

        vote = f"bot:{ROBOT}/audio/speaker/vote"
        route(False, robot=True)
        for label, voter, value, expected in [
            ("one of two speaker votes", talker, True, False),
            ("unanimous speaker votes", listener, True, True),
            ("withdraw speaker vote", listener, False, False),
        ]:
            voter.goal(vote, value)
            await asyncio.sleep(.4)
            before = speaker._push_count
            speaker_probe.frames.clear()
            levels = await measure()
            forwarded = speaker._push_count - before
            amplitude = speaker_probe.levels()[2]
            check(label, (forwarded > 0) == expected and (amplitude > 400 if expected else amplitude < 100),
                  f"robot relay received {forwarded} mic frames, decoded speaker amplitude={amplitude}")
            check(label+" preserves group mute", max(levels[:,2]) < 100, f"listener mic amplitude={max(levels[:,2])}")
        other_path = f"lobby:{station.id}/role/pilot/{ROBOT}:{users[1].email}:sim/audio/produce"
        # Bind the late-joining listener's mic to the original talker's new receive slot.
        talker.pc.addTransceiver("audio", direction="recvonly")
        await talker.negotiate()
        for enabled in (False, True, False):
            listener.goal(other_path, dict(channels="mono", sample_rate=RATE, active=enabled,
                          allow=[f"lobby:{station.id}/role/pilot/*"] if enabled else []))
            await asyncio.sleep(.45)
            for probe in talker.probes:
                probe.frames.clear()
            async with asyncio.timeout(10):
                while len(talker.probes) < 2 or min(len(p.frames) for p in talker.probes) < 12:
                    await asyncio.sleep(.05)
            level = max(p.levels()[3] for p in talker.probes)
            check(f"renegotiated group route enabled={enabled}", level > 400 if enabled else level < 100,
                  f"original rider received late rider amplitude={level}")
        listener.goal(other_path, dict(channels="mono", sample_rate=RATE, active=True,
                                      allow=[f"lobby:{station.id}/role/bot/{ROBOT}/audio/consume"]))
        listener.goal(vote, True)
        await asyncio.sleep(.7)
        speaker_probe.frames.clear()
        speaker_pcm.frames.clear()
        await asyncio.sleep(1)
        speaker_frames = np.array(speaker_probe.frames)
        if len(speaker_frames) < 5:
            raise RuntimeError("Insufficient decoded speaker frames for overlap test")
        amplitudes = speaker_frames[:, 2:]
        # Allow for codec transition artifacts around cuts between sources.
        # Both tones on a real continuous mix should last for most frames.
        overlap = np.mean(np.all(amplitudes > 1200, axis=1))
        pcm_overlap = np.mean(np.all(np.array(speaker_pcm.frames)[:, 2:] > 1200, axis=1))
        check("two simultaneous rider voices mixed at robot", pcm_overlap > .8 and overlap > .8,
              f"{pcm_overlap:.0%} of server output frames and "
              f"{overlap:.0%} of {len(amplitudes)} frames contain both tones; "
              f"per-source presence={np.mean(amplitudes > 1200, axis=0).round(2).tolist()}")
    await asyncio.sleep(.2)
    return failures


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + str(Path(directory) / "sim.db")
        from app import main as gw
        logging.getLogger().setLevel(logging.WARNING)
        failed = asyncio.run(asyncio.wait_for(simulate(gw), timeout=120))
    raise SystemExit(1 if failed else 0)
