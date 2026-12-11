import base64
import math
import unittest

import numpy as np

from app.floor_camera import FloorCameraMap, WIDTH, HEIGHT
from app.scan_matching import align_scan
from app.virtual_world import VirtualWorld, Wall


class SpatialMapTest(unittest.TestCase):
    def test_phone_stitches_and_relocates_clicked_frame(self):
        texture = np.random.default_rng(12).integers(0, 256, (HEIGHT, WIDTH+160), np.uint8)
        def view(offset):
            return base64.b64encode(texture[:, offset:offset+WIDTH].tobytes()).decode()

        model = FloorCameraMap()
        for offset in range(0, 97, 12):
            model.observe(view(offset))
            self.assertIsNotNone(model.pose)
        self.assertGreater(len(model.frames), 1)
        self.assertTrue(model.pick(view(0), .6, .5))
        chosen = model.snapshot()["goal"]
        self.assertAlmostEqual(chosen[0], .6, delta=.02)
        self.assertFalse(model.pick("invalid", .5, .5))
        self.assertEqual(model.snapshot()["goal"], chosen)
        model.observe("invalid")
        self.assertIsNone(model.snapshot()["cue"])
        for offset in range(96, 11, -12):
            model.observe(view(offset))
        self.assertEqual(model.snapshot()["outcome"], "succeeded")

    def test_rigid_scan_alignment_and_reject_unrelated_scenes(self):
        points = np.random.default_rng(2).uniform(-2, 2, (80, 2))
        angle = .07
        c,s = math.cos(angle), math.sin(angle)
        reference = points @ np.array([[c,s],[-s,c]]) + [.07,-.04]
        translation, turn = align_scan(points, reference)
        np.testing.assert_allclose(translation,[.07,-.04],atol=.005)
        self.assertAlmostEqual(turn, angle, places=2)
        self.assertIsNone(align_scan(points, points+4))

    def test_webots_depth_must_agree_with_floor_plane(self):
        import importlib.util
        import time
        from pathlib import Path
        from unittest.mock import Mock

        source = Path(__file__).resolve().parents[2] / "sim/controllers/bot/waypoint.py"
        spec = importlib.util.spec_from_file_location("webots_waypoint",source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        depth, gps, attitude = Mock(), Mock(), Mock()
        depth.getWidth.return_value, depth.getHeight.return_value = 320, 240
        depth.getFov.return_value = 2
        gps.getValues.return_value = (1,2,0)
        attitude.getRollPitchYaw.return_value = (0,0,0)
        plane_depth = .22 / (.4*.75*math.tan(1))
        depths = [float("inf")]*(320*240)
        depths[168*320+160] = plane_depth
        depth.getRangeImage.return_value = depths
        waypoint = module.Waypoint(depth,gps,attitude)
        def click(v, lease):
            waypoint.events.put((time.monotonic(),dict(type="aim_point",u=.5,v=v,lease=lease)))
            waypoint.update(False)
        click(.7, "initial")
        np.testing.assert_allclose(waypoint.destination,(1+.03+plane_depth,2))
        target = waypoint.destination
        depths[168*320+160] = .1  # occluding surface
        click(.7, "occluded")
        self.assertEqual(waypoint.destination,target)
        click(.3, "sky")
        self.assertEqual(waypoint.destination,target)

        # Wall-time heartbeats can accumulate between simulation ticks. Only a
        # continuous chain for the same lease may keep the closed-loop goal alive.
        from unittest.mock import patch
        waypoint.target = (1.5, 2)
        waypoint.route = [waypoint.target]
        waypoint.lease = "drive"
        waypoint.expires = 10.4
        waypoint.tick = 0
        for t in (10.15, 10.45, 10.75):
            waypoint.events.put((t, {"type":"aim_hold","lease":"drive"}))
        with patch.object(module.time,"monotonic",return_value=11.0):
            self.assertIsNotNone(waypoint.update(False))
            self.assertAlmostEqual(waypoint.expires,11.15)
        waypoint.events.put((11.1, {"type":"aim_hold","lease":"old"}))
        waypoint.events.put((11.2, {"type":"aim_hold","lease":"drive"}))
        with patch.object(module.time,"monotonic",return_value=11.3):
            self.assertIsNone(waypoint.update(False))
            self.assertEqual(waypoint.state,"paused")

    def test_authored_world_and_click_share_a_frame(self):
        world = VirtualWorld(3)
        wall = Wall(3, 0, .1, 1, .2)
        world.set_walls([wall])
        p = world.add_player("rover",0,0,0,"#fff")
        self.assertEqual(len(world.spatial_map()["polygons"][0]),4)
        self.assertTrue(world.aim_at_view("rover","pilot",.4,.85))
        target = p.target
        world.move_camera("rover",20,0)
        self.assertFalse(world.aim_at_view("rover","pilot",.5,.15))
        self.assertEqual(p.target,target)
        self.assertEqual(world.spatial_map()["map_id"],world.player_telemetry("rover")["navigation"]["map_id"])
