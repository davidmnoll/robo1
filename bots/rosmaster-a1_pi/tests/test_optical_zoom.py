"""Exercise camera-native zoom requests without ROS or a physical lens."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def load_driver():
    path = Path(__file__).resolve().parents[1] / "rosmaster_robot" / "optical_zoom.py"
    spec = importlib.util.spec_from_file_location("optical_zoom_under_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", {
        "rclpy": Mock(), "rclpy.node": Mock(Node=object), "std_srvs.srv": Mock(),
    }):
        spec.loader.exec_module(module)
    return module


zoom = load_driver()


class LensDriverTest(unittest.TestCase):
    def setUp(self):
        self.controls = {}
        self.position = 0
        self.writes = []
        ioctl = patch.object(zoom.fcntl, "ioctl", self.ioctl)
        ioctl.start()
        self.addCleanup(ioctl.stop)

    def ioctl(self, fd, request, payload):
        if request == zoom.QUERYCTRL:
            identifier = zoom.QUERY.unpack(payload)[0]
            if identifier not in self.controls:
                raise OSError("Unsupported control")
            minimum, maximum, step, flags = self.controls[identifier]
            return zoom.QUERY.pack(identifier, 1, b"zoom", minimum, maximum, step, 0, flags, 0, 0)
        identifier, value = zoom.CONTROL.unpack(payload)
        if request == zoom.G_CTRL:
            self.assertEqual(identifier, zoom.ZOOM_ABSOLUTE)
            return zoom.CONTROL.pack(identifier, self.position)
        self.assertEqual(request, zoom.S_CTRL)
        self.writes.append((identifier, value))
        self.position = value
        return payload

    def test_absolute_zoom_respects_lens_step_and_both_limits(self):
        self.controls[zoom.ZOOM_ABSOLUTE] = (10, 31, 4, 0)
        self.position = 26
        for direction in (1, 1, -1, -1, -1, -1, -1, -1):
            zoom.step_lens("/dev/null", direction)
        self.assertEqual(self.writes, [(zoom.ZOOM_ABSOLUTE, value)
                                      for value in (30, 30, 26, 22, 18, 14, 10, 10)])

    def test_relative_lens_accepts_steps_when_absolute_is_write_only(self):
        self.controls[zoom.ZOOM_ABSOLUTE] = (0, 100, 1, 0x40)
        self.controls[zoom.ZOOM_RELATIVE] = (-4, 4, 2, 0x40)
        zoom.step_lens("/dev/null", 1)
        zoom.step_lens("/dev/null", -1)
        self.assertEqual(self.writes, [(zoom.ZOOM_RELATIVE, 2), (zoom.ZOOM_RELATIVE, -2)])

    def test_unsupported_or_read_only_lens_receives_no_write(self):
        for controls in ({}, {zoom.ZOOM_ABSOLUTE: (0, 100, 1, 0x04)}):
            with self.subTest(controls=controls):
                self.controls = controls
                with self.assertRaises(ValueError):
                    zoom.step_lens("/dev/null", 1)
                self.assertEqual(self.writes, [])
