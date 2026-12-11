"""One on-demand video uplink per station, shared by its lobby viewers."""
import asyncio
import secrets

from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay
from aiortc.mediastreams import MediaStreamError
import time


def video_only(sdp):
    if not isinstance(sdp, str):
        return False
    media = [line.split()[0] for line in sdp.splitlines() if line.startswith("m=")]
    return media == ["m=video"]


class PlaybackTrack(MediaStreamTrack):
    """One viewer's PlayVideo goal. Each recv satisfies one transient frame request."""
    kind = "video"

    def __init__(self, source, stream_id, desired):
        super().__init__()
        self.source = source
        self.stream_id = stream_id
        self.desired = desired
        self.outcome = "active"
        self.observed = None
        self.frames = 0
        self.last_frame = None

    async def recv(self):
        if self.outcome in ("succeeded","cancelled","error"):
            raise MediaStreamError
        try:
            while True:
                frame = await self.source.recv()
                self.observed = {"width":frame.width,"height":frame.height,"pts":frame.pts}
                if frame.width >= self.desired["min_width"] and frame.height >= self.desired["min_height"]:
                    self.frames += 1
                    self.last_frame = time.monotonic()
                    if self.desired["mode"]=="first_frame":
                        self.outcome="succeeded"
                        self.stop()
                    return frame
        except MediaStreamError:
            self.outcome="error" if self.outcome=="active" else self.outcome
            self.stop()
            raise

    def progress(self):
        state = "waiting_for_frame"
        if self.readyState == "ended":
            state = "stopped"
        elif self.last_frame is not None:
            state = "playing" if time.monotonic()-self.last_frame < 2 else "stalled"
        return {"goal":"PlayVideo@1","id":self.id,"track":self.stream_id,"state":state,"outcome":self.outcome,"desired":self.desired,"observed":self.observed,"frames":self.frames}

    def stop(self):
        if self.outcome=="active":
            self.outcome="cancelled"
        self.source.stop()
        super().stop()


class StationFeed:
    def __init__(self, host):
        self.host = host
        self.viewers = set()
        self.upstream = None
        self.source = None
        self.relay = MediaRelay()
        self.session = None
        self.available = asyncio.Event()

    async def subscribe(self, websocket, desired=None):
        desired={"mode":"maintain","min_width":1,"min_height":1,**(desired or {})}
        if (set(desired)!={"mode","min_width","min_height"} or desired["mode"] not in ("maintain","first_frame")
                or any(type(desired[k])!=int or not 1<=desired[k]<=16384 for k in ("min_width","min_height"))):
            raise ValueError("Invalid playback goal")
        self.viewers.add(websocket)
        if self.upstream is None:
            pc = self.upstream = RTCPeerConnection()
            session = self.session = secrets.token_hex(16)
            self.available = asyncio.Event()
            pc.addTransceiver("video", direction="recvonly")

            @pc.on("connectionstatechange")
            async def upstream_changed():
                if pc.connectionState == "failed" and self.upstream is pc:
                    await self.close()

            await pc.setLocalDescription(await pc.createOffer())
            if self.upstream is not pc:
                raise RuntimeError("Feed ended during negotiation")
            await self.host.send_json({"type": "station_feed_offer", "session": session,
                                       "sdp": pc.localDescription.sdp})
        await asyncio.wait_for(self.available.wait(), 25)
        if self.source is None:
            raise RuntimeError("Feed ended")
        track = PlaybackTrack(self.relay.subscribe(self.source, buffered=False), self.session, desired)

        @track.on("ended")
        async def release_finished_viewer():
            await self.release(websocket)

        return track

    async def answer(self, message):
        pc = self.upstream
        if pc is None or message.get("session") != self.session or pc.signalingState != "have-local-offer":
            return
        sdp = message.get("sdp", "")
        if not video_only(sdp):
            await self.close()
            return
        await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="answer"))
        if pc is self.upstream:
            self.source = pc.getReceivers()[0].track
            self.available.set()

    async def release(self, websocket):
        if websocket not in self.viewers:
            return
        self.viewers.remove(websocket)
        if not self.viewers:
            await self.close()

    async def close(self):
        pc, session = self.upstream, self.session
        self.upstream = self.source = self.session = None
        self.available.set()
        viewers = list(self.viewers)
        self.viewers.clear()
        await asyncio.gather(*(ws.close() for ws in viewers), return_exceptions=True)
        if pc:
            try:
                await self.host.send_json({"type": "station_feed_stop", "session": session})
            except (RuntimeError, OSError):
                pass
            finally:
                await pc.close()
