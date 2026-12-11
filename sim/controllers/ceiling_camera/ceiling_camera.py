"""Publish the fixed apartment camera on the simulation's ROS domain."""
from controller import Robot
import rclpy
from rclpy.qos import QoSProfile
from sensor_msgs.msg import Image


def main():
    robot = Robot()
    period_ms = 3 * int(robot.getBasicTimeStep())
    camera = robot.getDevice("ceiling camera")
    camera.enable(period_ms)

    rclpy.init()
    node = rclpy.create_node("apartment_ceiling_camera")
    publisher = node.create_publisher(Image, "/camera/image_raw", QoSProfile(depth=1))
    try:
        while robot.step(period_ms) != -1:
            if not publisher.get_subscription_count():
                continue
            pixels = camera.getImage()
            if pixels is None:
                continue
            msg = Image()
            nanoseconds = round(robot.getTime() * 1_000_000_000)
            msg.header.stamp.sec, msg.header.stamp.nanosec = divmod(nanoseconds, 1_000_000_000)
            msg.header.frame_id = "apartment_ceiling_camera_optical_frame"
            msg.height = camera.getHeight()
            msg.width = camera.getWidth()
            msg.encoding = "bgra8"
            msg.step = 4 * msg.width
            msg.data = bytes(pixels)
            publisher.publish(msg)
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
