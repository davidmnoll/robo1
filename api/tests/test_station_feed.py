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
            a, b = await asyncio.gather(feed.subscribe(first), feed.subscribe(second, {"mode": "first_frame"}))
            self.assertEqual(host.send_json.await_count, 1)
            frames = await asyncio.wait_for(asyncio.gather(a.recv(), b.recv()), 5)
            self.assertEqual(frames[0].pts, frames[1].pts)
            a.stop()
            await feed.release(first)
            self.assertEqual(b.progress()["outcome"], "succeeded")
            await asyncio.sleep(0)
            self.assertNotIn(second, feed.viewers)
            self.assertIsNone(feed.upstream)
            self.assertEqual(host.send_json.await_args.args[0]["type"], "station_feed_stop")
        self.assertFalse(video_only("m=video 9 RTP/AVP 96\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel"))

    async def test_frame_goal_compares_measurement_before_discharge(self):
        from app.station_feed import PlaybackTrack
        from aiortc.mediastreams import MediaStreamError
        from av import VideoFrame
        from unittest.mock import Mock
        source=Mock()
        source.recv=AsyncMock(side_effect=[VideoFrame(16,16),VideoFrame(64,64)])
        playback=PlaybackTrack(source,"camera",{"mode":"first_frame","min_width":64,"min_height":32})
        self.assertEqual(playback.progress()["outcome"],"active")
        self.assertEqual((await playback.recv()).width,64)
        self.assertEqual(playback.progress()["outcome"],"succeeded")
        self.assertEqual(source.recv.await_count,2)
        source.recv=AsyncMock(side_effect=MediaStreamError)
        playback=PlaybackTrack(source,"camera",{"mode":"maintain","min_width":64,"min_height":32})
        with self.assertRaises(MediaStreamError):
            await playback.recv()
        self.assertEqual(playback.progress()["outcome"],"error")
