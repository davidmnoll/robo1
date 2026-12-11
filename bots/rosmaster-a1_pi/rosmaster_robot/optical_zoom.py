"""Step the lens using the camera device already selected for usb_cam."""
import fcntl
import os
import struct
from contextlib import contextmanager

from rclpy.node import Node
from std_srvs.srv import Trigger
import rclpy

# Linux videodev2.h, for the Pi's V4L2 ABI.
QUERYCTRL = 0xc0445624
G_CTRL = 0xc008561b
S_CTRL = 0xc008561c
ZOOM_ABSOLUTE = 0x009a090d
ZOOM_RELATIVE = 0x009a090e
QUERY = struct.Struct("=II32siiiiIII")
CONTROL = struct.Struct("=Ii")


@contextmanager
def device(path):
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        yield fd
    finally:
        os.close(fd)


def lens_control(fd):
    for identifier in (ZOOM_ABSOLUTE, ZOOM_RELATIVE):
        query = QUERY.pack(identifier, 0, b"", 0, 0, 0, 0, 0, 0, 0)
        try:
            fields = QUERY.unpack(fcntl.ioctl(fd, QUERYCTRL, query))
        except OSError:
            continue
        minimum, maximum, step, _, flags = fields[3:8]
        # Ignore disabled, grabbed, read-only or inactive controls.
        if fields[1] == 1 and maximum > minimum and step > 0 and not flags & 0x0f:
            if identifier == ZOOM_ABSOLUTE and flags & 0x40:  # write-only
                continue
            if identifier == ZOOM_RELATIVE and not minimum < 0 < maximum:
                continue
            return identifier, minimum, maximum, step
    return None


def step_lens(path, direction):
    with device(path) as fd:
        control = lens_control(fd)
        if control is None:
            raise ValueError("Camera zoom control unavailable")
        identifier, minimum, maximum, step = control
        if identifier == ZOOM_RELATIVE:
            value = min(maximum, max(minimum, direction * step))
        else:
            current = CONTROL.unpack(fcntl.ioctl(fd, G_CTRL, CONTROL.pack(identifier, 0)))[1]
            # About two seconds across the range while a 10 Hz shortcut is held.
            increment = max(1, round((maximum - minimum) / (20 * step))) * step
            last = minimum + ((maximum - minimum) // step) * step
            value = max(minimum, min(last, current + direction * increment))
        fcntl.ioctl(fd, S_CTRL, CONTROL.pack(identifier, value))


class OpticalZoom(Node):
    def __init__(self):
        super().__init__("optical_zoom")
        self.path = self.declare_parameter("camera_device", "/dev/video0").value
        self.robot = self.declare_parameter("robot_id", "rosmaster1").value
        self.handlers = []
        self.refresh()
        self.create_timer(3, self.refresh)

    def refresh(self):
        try:
            with device(self.path) as fd:
                supported = lens_control(fd) is not None
        except OSError:
            supported = False
        if supported and not self.handlers:
            for name, direction in (("in", 1), ("out", -1)):
                def move(request, response, step=direction):
                    try:
                        step_lens(self.path, step)
                        response.success = True
                    except (OSError, ValueError) as exc:
                        response.message = str(exc)
                    return response
                self.handlers.append(self.create_service(Trigger, f"/{self.robot}/optical_zoom/{name}", move))
        elif not supported:
            while self.handlers:
                self.destroy_service(self.handlers.pop())


def main():
    rclpy.init()
    node = OpticalZoom()
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()
