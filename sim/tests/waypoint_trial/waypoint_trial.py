"""Webots Supervisor acceptance fixture. Commands enter through the apartment rover's ROS subscriber."""
import json
import math
import os
from pathlib import Path
import traceback
import threading
import time

import rclpy
from controller import Supervisor
from std_msgs.msg import String


def run(sim):
    rclpy.init()
    node = rclpy.create_node("waypoint_trial")
    pub = node.create_publisher(String, "/bot_alpha/aim_control", 10)
    latest = {}
    node.create_subscription(String, "/bot_alpha/telemetry", lambda msg: latest.update(json.loads(msg.data)), 10)
    rover = sim.getFromDef("BOT_ALPHA")
    children = sim.getRoot().getField("children")
    barrier = None

    def wall(name,x,y,width,length):
        children.importMFNodeFromString(-1, f'DEF {name} Solid {{ translation {x} {y} 0.35 children [ Shape {{ geometry Box {{ size {width} {length} 0.7 }} }} ] boundingObject Box {{ size {width} {length} 0.7 }} locked TRUE }}')
        return sim.getFromDef(name)

    command = {}
    def send(kind,lease,**args):
        nonlocal command
        if kind=="aim_hold" and latest.get("navigation",{}).get("lease")!=lease:
            return
        command = dict(type=kind,lease=lease,**args)

    def transmit():
        while rclpy.ok():
            if command:
                pub.publish(String(data=json.dumps(command)))
            time.sleep(.08)
    threading.Thread(target=transmit,daemon=True).start()

    phase, lease = "connect", "first"
    goal = None
    max_side = max_turn = 0.
    inserted = False
    last_log = -5.
    while sim.step(int(sim.getBasicTimeStep())) != -1:
        for _ in range(4):
            rclpy.spin_once(node,timeout_sec=0)
        now = sim.getTime()
        assert now < 60, f"Timed out in {phase}: {latest}"
        if not latest or not pub.get_subscription_count():
            continue
        nav = latest["navigation"]
        xy = latest["x"],latest["y"]
        if now-last_log>=2:
            print("TRIAL", phase, round(now,2), xy, nav, flush=True)
            last_log = now
        if phase == "connect":
            initial = xy
            if now < 1: continue
            send("aim_point",lease,u=.57,v=.60)
            phase = "first"
        elif phase == "first" and nav["goal"]:
            first = nav["goal"]
            lease = "replacement"
            send("aim_point",lease,u=.5,v=.585)
            phase = "replace"
        elif phase == "replace" and nav["goal"] != first:
            goal = nav["goal"]
            assert math.dist(first,goal)>.1 and nav["state"]=="active",(first,nav)
            print("REPLACED",first,goal,flush=True)
            phase = "detour"
        elif phase == "detour":
            assert nav["goal"] == goal, (nav,goal)
            if not inserted and xy[0]-initial[0]>.06:
                wx = (initial[0]+goal[0])/2
                barrier = wall("TRIAL_BARRIER",wx,initial[1],.18,.50)
                inserted = True
            if inserted:
                pos = rover.getPosition()
                clearance = math.hypot(max(abs(pos[0]-wx)-.09,0),max(abs(pos[1]-initial[1])-.25,0))
                assert clearance > .10, f"Wall collision: {pos}, clearance {clearance}"
                max_side=max(max_side,abs(xy[1]-initial[1]))
                max_turn=max(max_turn,abs(latest["yaw"]))
            assert nav["state"] not in ("blocked","paused"),latest
            if nav["state"]=="arrived":
                assert inserted and max_side>.3 and max_turn>.35
                assert math.dist(xy,goal)<.06 and latest["gps_speed_mps"]<.015 and latest["wheel_rad_s"]==[0,0],latest
                print("ARRIVED",json.dumps(dict(goal=goal,pose=xy,error=math.dist(xy,goal),detour=max_side,yaw=max_turn,
                      gps_speed=latest["gps_speed_mps"],wheels=latest["wheel_rad_s"])),flush=True)
                arrival = {"goal":goal,"pose":xy,"error_m":math.dist(xy,goal),"max_detour_m":max_side,
                           "yaw_change_rad":max_turn,"gps_speed_mps":latest["gps_speed_mps"],"wheel_rad_s":latest["wheel_rad_s"]}
                lease = "enclosed"
                send("aim_point",lease,u=.5,v=.72)
                phase = "enclose"
        elif phase == "enclose" and nav["goal"] != goal and nav["state"]=="active":
            x,y,_ = rover.getPosition()
            for n,(dx,dy,w,h) in enumerate(((.32,0,.06,.72),(-.32,0,.06,.72),(0,.32,.72,.06),(0,-.32,.72,.06))):
                wall(f"TRIAL_SIDE_{n}",x+dx,y+dy,w,h)
            phase = "blocked"
        elif phase == "blocked" and nav["state"]=="blocked" and latest["gps_speed_mps"]<.015:
            assert latest["wheel_rad_s"]==[0,0]
            Path(os.environ["WAYPOINT_TRIAL_RESULT"]).write_text(json.dumps({"arrival":arrival, "blocked":latest}))
            print("PASS Webots waypoint replacement, fixed world target through rotation, obstacle detour, measured arrival and enclosed stop",latest,flush=True)
            return
        send("aim_hold",lease)


if __name__ == "__main__":
    supervisor = Supervisor()
    try:
        run(supervisor)
    except Exception:
        traceback.print_exc()
        supervisor.simulationQuit(1)
    else:
        supervisor.simulationQuit(0)
