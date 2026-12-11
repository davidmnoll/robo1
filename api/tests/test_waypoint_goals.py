import base64
import unittest
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import zxingcpp
from app.landmark_sensor import marker_value, measurement, WIDTH, HEIGHT
from app.routers.navigation_routes import compare_camera, observe
from app.virtual_world import VirtualWorld, Wall


class WaypointGoals(unittest.TestCase):
    def test_detour_and_observed_arrival(self):
        world=VirtualWorld(1)
        p=world.add_player("rover",0,0,0,"#fff")
        barrier=Wall(2,0,.2,.9,.23)
        world.set_walls([barrier])
        self.assertTrue(world.plan_to("rover","rider",(4.,0.)))
        self.assertGreater(len(p.route),1)
        p.target_until=float("inf")
        for _ in range(2000):
            world.tick(.04)
            self.assertFalse(world._blocked(p.x,p.y))
            if p.navigation_status=="arrived":
                break
        self.assertEqual(p.navigation_status,"arrived")
        self.assertLess(np.hypot(p.x-4,p.y),.101)

    def test_observed_arrival_before_first_leg_finishes(self):
        world=VirtualWorld(1)
        p=world.add_player("rover",0,0,0,"#fff")
        world.set_walls([Wall(2,0,.2,1,0)])
        self.assertTrue(world.plan_to("rover","rider",(4.,0.)))
        self.assertNotEqual(p.route[0],p.target)
        p.x,p.y=4.,0.
        world.tick(.04)
        self.assertEqual(p.navigation_status,"arrived")
        self.assertFalse(p.route)

    def test_independent_sensor_predicate_and_alternate_route(self):
        task=SimpleNamespace(station_id=7,map_revision="abc",destination="Desk",state="active",
            layout={"points":{"Door":[0,0],"Hall":[1,0],"Desk":[2,0],"Side":[1,2]},
                    "links":[["Door","Hall"],["Hall","Desk"],["Door","Side"],["Side","Desk"]]},
            last_landmark="Door",localized_at=datetime.utcnow(),closed_links=[],epoch="run1",on_blocked="error")
        self.assertEqual(observe(task,"Door",90,False)[1],1)
        self.assertEqual(task.next_landmark,"Hall")
        observe(task,"Door",90,True)
        self.assertEqual(task.next_landmark,"Side")
        with self.assertRaises(ValueError):
            observe(task,"Desk",90,False)
        observe(task,"Door",90,True)
        self.assertEqual(task.state,"error")

        task.state="waiting";task.epoch=None
        val=marker_value(7,"abc","Desk")
        self.assertFalse(compare_camera(task,[(val,15),(marker_value(8,"abc","Desk"),100)]))
        img=np.full((HEIGHT,WIDTH),255,dtype=np.uint8)
        marker=np.asarray(zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(val,zxingcpp.BarcodeFormat.QRCode),scale=5))
        h,w=marker.shape
        img[:h,:w]=marker
        observations=measurement(base64.b64encode(img).decode())
        self.assertTrue(compare_camera(task,observations))
        self.assertEqual(task.state,"succeeded")
        self.assertIsNone(task.evidence["attempt"])

    def test_stitched_map_preserves_frame_and_rejects_inconsistent_anchors(self):
        from app.routers.navigation_routes import MapSegment,stitch
        layout={"points":{"Door":[10,0],"Hall":[10,2]},"links":[["Door","Hall"]]}
        segment=MapSegment(base_revision="r",points={"Door":[0,0],"Hall":[2,0],"Desk":[4,0]},links=[("Hall","Desk")])
        merged=stitch(layout,segment)
        self.assertEqual(merged.points["Desk"],(10,4))
        segment.points["Hall"]=(3,0)
        with self.assertRaises(ValueError):
            stitch(layout,segment)
