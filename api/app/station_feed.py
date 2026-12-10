"""One on-demand video uplink per station, shared by its lobby viewers."""
import asyncio
import secrets

from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay


def video_only(sdp):
    if not isinstance(sdp, str):
        return False
    media = [line.split()[0] for line in sdp.splitlines() if line.startswith("m=")]
    return media == ["m=video"]


class StationFeed:
    def __init__(self, host):
        self.host = host
        self.viewers = set()
        self.upstream = None
        self.source = None
        self.relay = MediaRelay()
        self.session = None
        self.available = asyncio.Event()

    async def subscribe(self, websocket):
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
        return self.relay.subscribe(self.source, buffered=False)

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
