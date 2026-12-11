"""Run inside the offline Webots image, with the checkout's sim directory mounted at /trial-source."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile

source = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as directory:
    project = Path(directory)
    (project/"worlds").mkdir()
    shutil.copytree(source/"controllers",project/"controllers")
    shutil.copytree(source/"tests/waypoint_trial",project/"controllers/waypoint_trial")
    world = (source/"worlds/turtlebot_apartment.wbt").read_text()
    world = world.replace('controller "ceiling_camera"', 'supervisor TRUE\n  controller "waypoint_trial"')
    world = world.replace('translation -2 -1 0','translation -2 -2 0').replace('rotation 0 0 1 0.52','rotation 0 0 1 0')
    world = world.replace("basicTimeStep 32","basicTimeStep 64")
    world = world[:world.index('DEF BOT_BETA')]
    path = project/"worlds/trial.wbt"
    path.write_text(world)
    receipt = project/"result.json"
    env = {"WAYPOINT_TRIAL_RESULT":str(receipt),**os.environ,"QT_QPA_PLATFORM":"xcb","LIBGL_ALWAYS_SOFTWARE":"1","ROS_LOCALHOST_ONLY":"1","LP_NUM_THREADS":"2"}
    result = subprocess.run(["xvfb-run","-a","webots","--batch","--mode=fast","--no-rendering","--minimize","--stdout","--stderr",str(path)],
                            env=env,timeout=650)
    result.check_returncode()
    print("PASS Webots apartment acceptance", receipt.read_text(), flush=True)
