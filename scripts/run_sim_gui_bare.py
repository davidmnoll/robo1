#!/usr/bin/env python3
"""Launch ros-core (rosbridge + camera_forwarder) and Webots sim with GUI
directly on this machine — no Docker, no xvfb, no headless mode.

Works on both Linux and Windows.
"""

import os
import signal
import subprocess
import sys
import shutil
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
IS_WINDOWS = sys.platform == "win32"


def find_ros_setup() -> str | None:
    """Locate a ROS 2 setup script."""
    explicit = os.environ.get("ROS_SETUP_SCRIPT")
    if explicit and Path(explicit).is_file():
        return explicit

    if IS_WINDOWS:
        ros_root = os.environ.get("ROS_WIN_ROOT", r"C:\dev\ros2_jazzy")
        candidates = [
            Path(ros_root) / "local_setup.bash",
            Path(ros_root) / "setup.bash",
            Path(r"C:\opt\ros\jazzy\local_setup.bash"),
            Path(r"C:\opt\ros\humble\local_setup.bash"),
        ]
    else:
        distro = os.environ.get("ROS_DISTRO", "")
        candidates = []
        if distro:
            candidates.append(Path(f"/opt/ros/{distro}/setup.bash"))
        for d in ("humble", "jazzy", "rolling", "galactic", "foxy"):
            candidates.append(Path(f"/opt/ros/{d}/setup.bash"))

    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def find_webots() -> str | None:
    """Locate the webots binary."""
    found = shutil.which("webots")
    if found:
        return found
    if IS_WINDOWS:
        for wpath in [
            Path(r"C:\Program Files\Webots\msys64\mingw64\bin\webots.exe"),
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Webots" / "msys64" / "mingw64" / "bin" / "webots.exe",
        ]:
            if wpath.is_file():
                return str(wpath)
    return None


def find_python() -> str:
    """Find python from the ros venv or system."""
    venv = Path(os.environ.get("ROS_VENV", ROOT_DIR / "ros-bridge" / ".venv"))
    if IS_WINDOWS:
        venv_py = venv / "Scripts" / "python.exe"
    else:
        venv_py = venv / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    # Check for Linux-native venv (useful when running in WSL)
    home = Path.home()
    wsl_venv_py = home / "robo1-ros-venv" / "bin" / "python"
    if wsl_venv_py.is_file():
        return str(wsl_venv_py)
    return sys.executable


def main():
    # ── Settings ──
    rosbridge_port = os.environ.get("ROS_BRIDGE_PORT", "9090")
    sim_root = Path(os.environ.get("SIM_WORKSPACE_ROOT", ROOT_DIR / "sim"))
    world_path = Path(os.environ.get("WEBOTS_WORLD", sim_root / "worlds" / "turtlebot_apartment.wbt"))
    bot_log_dir = Path(os.environ.get("BOT_LOG_DIR", Path(os.environ.get("TEMP", "/tmp")) / "bot_logs"))
    bot_log_dir.mkdir(parents=True, exist_ok=True)

    # ── Validate ──
    ros_setup = find_ros_setup()
    if not ros_setup:
        hint = "Set ROS_SETUP_SCRIPT or ROS_WIN_ROOT." if IS_WINDOWS else "Set ROS_SETUP_SCRIPT or ROS_DISTRO."
        print(f"Could not locate ROS 2 setup.bash. {hint}", file=sys.stderr)
        sys.exit(1)

    if not world_path.is_file():
        print(f"Webots world not found: {world_path}", file=sys.stderr)
        sys.exit(1)

    webots_bin = find_webots()
    if not webots_bin:
        print("webots not found in PATH. Install Webots or add it to PATH.", file=sys.stderr)
        sys.exit(1)

    python_bin = find_python()

    # ── Environment for subprocesses ──
    # Remove venv from environment so rosbridge uses system Python (with ROS packages).
    # camera_forwarder runs via the venv python binary directly.
    env = os.environ.copy()
    venv_path = str(Path(os.environ.get("ROS_VENV", ROOT_DIR / "ros-bridge" / ".venv")))
    if "VIRTUAL_ENV" in env:
        del env["VIRTUAL_ENV"]
    # Strip venv bin dirs from PATH so ros2 subprocess uses system Python
    if "PATH" in env:
        env["PATH"] = os.pathsep.join(
            p for p in env["PATH"].split(os.pathsep)
            if not p.startswith(venv_path)
        )
    env["BOT_LOG_DIR"] = str(bot_log_dir)
    env["WEBOTS_DISABLE_SAVE_WORLD"] = "1"
    env["WEBOTS_DISABLE_SAVE_SCREEN"] = "1"
    env.setdefault("WEBOTS_PROJECT_PATH", str(sim_root))

    procs: list[subprocess.Popen] = []

    def cleanup(*_args):
        print("\n[sim-gui-bare] Shutting down...")
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        print("[sim-gui-bare] Done.")
        sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    # ── 1. rosbridge ──
    print(f"[sim-gui-bare] Starting rosbridge on port {rosbridge_port}...")
    rosbridge_args = " ".join([
        "ros2 run rosbridge_server rosbridge_websocket",
        f"--port {rosbridge_port}",
        "--ros-args --log-level warn",
        "-p default_call_service_timeout:=5.0",
        "-p call_services_in_new_thread:=true",
        "-p send_action_goals_in_new_thread:=true",
    ])
    if IS_WINDOWS:
        rosbridge_cmd = rosbridge_args.split()
    else:
        # Wrap in bash -c so we can source ROS setup first
        rosbridge_cmd = ["bash", "-c", f"source {ros_setup} && {rosbridge_args}"]
    procs.append(subprocess.Popen(rosbridge_cmd, env=env))

    # ── 2. camera_forwarder ──
    # The forwarder needs both venv packages (aiortc etc.) and ROS system packages (rclpy).
    # On Linux, source ROS setup to get PYTHONPATH, then run with venv python.
    cam_env = env.copy()
    cam_script = str(ROOT_DIR / "ros-bridge" / "camera_forwarder.py")
    print("[sim-gui-bare] Starting camera_forwarder...")
    if IS_WINDOWS:
        ros_python_paths = [
            p for p in (os.environ.get("PYTHONPATH") or "").split(os.pathsep)
            if p and ("ros" in p.lower() or "ament" in p.lower())
        ]
        if ros_python_paths:
            existing = cam_env.get("PYTHONPATH", "")
            cam_env["PYTHONPATH"] = os.pathsep.join(ros_python_paths + ([existing] if existing else []))
        procs.append(subprocess.Popen([python_bin, cam_script], env=cam_env))
    else:
        # Source ROS setup to get PYTHONPATH for rclpy, then run venv python
        cam_cmd = ["bash", "-c",
            f"source {ros_setup} && {python_bin} {cam_script}"]
        procs.append(subprocess.Popen(cam_cmd, env=cam_env))

    # ── 3. Webots with GUI ──
    # Webots spawns bot controllers as child processes — they need rclpy,
    # so launch Webots with ROS sourced so controllers inherit PYTHONPATH/LD_LIBRARY_PATH.
    print(f"[sim-gui-bare] Launching Webots GUI: {world_path}")
    if IS_WINDOWS:
        webots_cmd = [webots_bin, "--stdout", "--stderr", "--batch", str(world_path)]
        procs.append(subprocess.Popen(webots_cmd, env=env))
    else:
        webots_args = f"{webots_bin} --stdout --stderr --batch {world_path}"
        webots_cmd = ["bash", "-c", f"source {ros_setup} && {webots_args}"]
        procs.append(subprocess.Popen(webots_cmd, env=env))

    print("[sim-gui-bare] All processes running. Press Ctrl+C to stop.")

    # Wait for any process to exit, then tear everything down
    while True:
        for p in procs:
            try:
                p.wait(timeout=1)
                # A process exited
                print(f"[sim-gui-bare] Process (pid {p.pid}) exited with code {p.returncode}")
                cleanup()
            except subprocess.TimeoutExpired:
                continue


if __name__ == "__main__":
    main()
