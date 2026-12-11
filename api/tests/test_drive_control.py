"""A lost rider input must release the drive without interrupting other riders."""

import json
import unittest
from unittest.mock import Mock, patch

from app import main as gateway


class DriveControl(unittest.TestCase):
    def test_last_rider_timeout_sends_one_neutral(self):
        agg = gateway.ControlAggregator("test-rover")
        channel = Mock(readyState="open")
        clock = Mock()
        clock.time.return_value = 1000.0
        drive = json.dumps({"type": "joy", "axes": [0, 1], "buttons": [1]})
        with (
            patch.dict(gateway.hop1_control_channels, {"test-rover": channel}),
            patch.object(gateway, "_time", clock),
        ):
            clock.monotonic.return_value = 10.0
            agg.push_command("first", drive)
            agg._send_averaged_command()
            clock.monotonic.return_value = 10.15
            agg.push_command("second", drive)
            clock.monotonic.return_value = 10.25
            agg._send_averaged_command()
            remaining = json.loads(channel.send.call_args.args[0])
            self.assertEqual((remaining["axes"][1], remaining["users"]), (1, 1))

            clock.monotonic.return_value = 10.36
            agg._send_averaged_command()
            neutral = json.loads(channel.send.call_args.args[0])
            self.assertEqual(neutral["axes"], [0.0] * 6)
            self.assertEqual(neutral["buttons"], [0] * 12)
            self.assertEqual(neutral["timestamp"], 1000000)
            agg._send_averaged_command()
            self.assertEqual(channel.send.call_count, 3)


class CameraWaypoint(unittest.TestCase):
    def test_floor_point_hold_expiry_and_manual_override(self):
        from app.virtual_world import VirtualWorld, Wall
        world = VirtualWorld(12)
        world.set_walls([Wall(3, 0, 0.1, 2, 0)])
        p = world.add_player("rover", 0, 0, 0, "#fff")
        self.assertFalse(world.aim_at_view("rover", "pilot", 0.5, 0.5))
        self.assertTrue(world.aim_at_view("rover", "pilot", 0.5, 0.72))
        self.assertGreater(p.target[0], 2)
        self.assertLess(p.target[0], 2.5)
        world.tick(0.04)
        self.assertGreater(p.x, 0)
        p.target_until = 0
        x = p.x
        world.tick(0.04)
        self.assertEqual(p.x, x)
        self.assertIsNone(p.target)
        self.assertFalse(world.aim_at_view("rover", "pilot", 0.5, 0.5))
        self.assertTrue(world.aim_at_view("rover", "pilot", 0.5, 0.72))
        world.set_command("rover", -1, 0)
        self.assertIsNone(p.target)
        self.assertFalse(world.aim_at_view("rover", "pilot", float('nan'), 0.5))
