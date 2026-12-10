"""ROS container half of the disconnect test. Stdio carries signaling and observations only."""

import asyncio
import json
import sys
import time

from unittest.mock import patch

import rclpy
from aiortc import VideoStreamTrack
from rclpy.executors import SingleThreadedExecutor
from sensor_msgs.msg import Image

import camera_forwarder as bridge
import controller

ROBOT = "test_rover"


def event(kind, **data):
    print(json.dumps(dict(kind=kind, t=time.monotonic(), **data)), flush=True)


class RecordingMotor:
    def create_receive_threading(self):
        pass

    def set_pwm_servo(self, *args):
        pass

    def get_battery_voltage(self):
        return None

    def set_car_motion(self, linear, lateral, angular):
        event("motor", speed=linear)


class Rover(controller.RosmasterController):
    def joy_callback(self, msg):
        event("dds", speed=msg.axes[1])
        super().joy_callback(msg)


class Station(bridge.RobotBridgeNode):
    def _run_command_socket(self):
        pass  # Use the test runner as the signaling transport.

    def _send_ws_message(self, payload):
        if payload["type"] == "webrtc_offer":
            event("offer", payload=payload)

    def _handle_control_message(self, robot_id, message):
        command = json.loads(message)
        if command.get("type") == "joy":
            event("bridge", speed=command["axes"][1])
        super()._handle_control_message(robot_id, message)


async def main():
    rclpy.init()
    controller.ROSMASTER_AVAILABLE = True
    controller.Rosmaster = RecordingMotor
    rover = Rover(ROBOT)
    station = Station(asyncio.get_running_loop())
    camera = rover.create_publisher(Image, f"/{ROBOT}/camera/image_raw", 1)
    executor = SingleThreadedExecutor()
    executor.add_node(rover)
    executor.add_node(station)

    async def spin():
        while True:
            executor.spin_once(timeout_sec=0)
            await asyncio.sleep(0.001)

    spinner = asyncio.create_task(spin())
    try:
        while ROBOT not in station.discovered_robots:
            station._discover_robots()
            await asyncio.sleep(0.05)
        # Allocate ICE sockets inside the UDP range published on host loopback.
        loop = asyncio.get_running_loop()
        bind_udp = loop.create_datagram_endpoint
        ports = iter(range(45740, 45748))

        async def published_udp(factory, **kwargs):
            addr, port = kwargs["local_addr"]
            kwargs["local_addr"] = (addr, port or next(ports))
            return await bind_udp(factory, **kwargs)

        with patch.object(loop, "create_datagram_endpoint", published_udp):
            await station._create_forwarder_offer(ROBOT, VideoStreamTrack())
        while line := await asyncio.to_thread(sys.stdin.readline):
            msg = json.loads(line)
            if msg["type"] == "ping":
                event("pong")
            elif msg["type"] == "webrtc_answer":
                station._handle_webrtc_answer(msg)
            else:
                break
    finally:
        spinner.cancel()
        for pc in list(station._peer_connections.values()):
            await pc.close()
        rover.destroy_publisher(camera)
        station.destroy_node()
        rover.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
