"""Exercise the production Rosmaster callbacks with a virtual clock and recording motor driver."""
from contextlib import ExitStack
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def load_controller():
    # Stand in only for ROS/serial bindings so this also runs on machines without ROS.
    class Node:
        def __init__(self, name):
            self.get_logger = Mock()
            self.create_subscription = Mock()
            self.create_publisher = Mock()
            self.create_timer = Mock()

    bindings = {
        "rclpy": Mock(), "rclpy.node": SimpleNamespace(Node=Node),
        "rclpy.clock": Mock(), "rclpy.qos": Mock(), "sensor_msgs.msg": Mock(),
        "std_msgs.msg": Mock(), "Rosmaster_Lib": Mock(),
    }
    path = Path(__file__).resolve().parents[1] / "rosmaster_robot" / "controller.py"
    spec = importlib.util.spec_from_file_location("controller_under_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", bindings):
        spec.loader.exec_module(module)
    return module


controller = load_controller()


class DriveWatchdog(unittest.TestCase):
    def setUp(self):
        self.ms = 1000
        self.time = Mock()
        self.time.monotonic.side_effect = lambda: self.ms / 1000
        self.time.time.side_effect = lambda: 1_800_000_000 + self.ms / 1000
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(controller, "time", self.time))
        self.motor = Mock()
        self.motor.get_battery_voltage.return_value = 12.0
        patches.enter_context(patch.object(controller, "Rosmaster", return_value=self.motor))
        self.node = controller.RosmasterController("test_rover")

    def joy(self, throttle, steering=0):
        self.node.joy_callback(SimpleNamespace(axes=[0, throttle, 0, steering]))

    def tick(self):
        self.ms += 20
        self.node.control_callback()
        return self.motor.set_car_motion.call_args.args[0]

    def cruise(self, throttle=1):
        for _ in range(50):
            self.joy(throttle, 1)
            speed = self.tick()
        return speed

    def test_loss_commands_zero_and_centers_steering(self):
        for direction in (1, -1):
            self.assertEqual(self.cruise(direction), direction * self.node.MAX_LINEAR_SPEED)
            last_input = self.ms - 20
            while self.ms - last_input < 1000 and self.tick() != 0:
                pass
            elapsed = self.ms - last_input
            self.assertLessEqual(elapsed, 500, f"motor zero took {elapsed} ms")
            self.assertEqual(self.motor.set_pwm_servo.call_args.args, (self.node.SERVO_STEERING, 90))
            for _ in range(25):
                self.assertEqual(self.tick(), 0)

    def test_release_decelerates_and_new_input_can_resume(self):
        speed = self.cruise()
        self.joy(0)
        self.assertAlmostEqual(self.tick(), speed - self.node.LINEAR_DECEL * .02)
        for _ in range(25):
            self.tick()
        self.assertEqual(self.tick(), 0)
        self.joy(1)
        self.assertAlmostEqual(self.tick(), self.node.LINEAR_ACCEL * .02)

    def test_clamps_axes_and_rejects_nonfinite_motion(self):
        self.assertEqual(self.cruise(4), self.node.MAX_LINEAR_SPEED)
        self.joy(1, -4)
        self.tick()
        self.assertEqual(self.motor.set_pwm_servo.call_args.args[1], 120)
        for invalid in (float("nan"), float("inf"), -float("inf")):
            self.joy(1, invalid)
            self.assertEqual(self.tick(), 0)
            self.assertEqual(self.motor.set_pwm_servo.call_args.args[1], 90)

    def test_wall_clock_jump_does_not_extend_deadline(self):
        self.cruise()
        self.time.time.side_effect = lambda: 0
        for _ in range(25):
            self.tick()
        self.assertEqual(self.motor.set_car_motion.call_args.args, (0, 0, 0))
