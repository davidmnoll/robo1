import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from app.station_feed import StationFeed, video_only


class StationFeedTest(unittest.IsolatedAsyncioTestCase):
    async def test_viewers_share_one_video_source_until_last_leaves(self):
        host = AsyncMock()
        feed = StationFeed(host)
        first, second = AsyncMock(), AsyncMock()
        def peer():
            return RTCPeerConnection(RTCConfiguration(iceServers=[]))
        source = peer()
        self.addAsyncCleanup(source.close)
        self.addAsyncCleanup(feed.close)

        async def signal(message):
            if message["type"] == "station_feed_offer":
                await source.setRemoteDescription(RTCSessionDescription(message["sdp"], "offer"))
                sender = source.getTransceivers()[0]
                sender.direction = "sendonly"
                sender.sender.replaceTrack(VideoStreamTrack())
                await source.setLocalDescription(await source.createAnswer())
                await feed.answer({**message, "sdp":source.localDescription.sdp})

        host.send_json.side_effect = signal
        with patch("app.station_feed.RTCPeerConnection", side_effect=peer):
            a, b = await asyncio.gather(feed.subscribe(first), feed.subscribe(second))
            self.assertEqual(host.send_json.await_count, 1)
            frames = await asyncio.wait_for(asyncio.gather(a.recv(), b.recv()), 5)
            self.assertEqual(frames[0].pts, frames[1].pts)
            a.stop()
            await feed.release(first)
            self.assertIsNotNone(feed.upstream)
            b.stop()
            await feed.release(second)
            self.assertIsNone(feed.upstream)
            self.assertEqual(host.send_json.await_args.args[0]["type"], "station_feed_stop")
        self.assertFalse(video_only("m=video 9 RTP/AVP 96\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel"))
