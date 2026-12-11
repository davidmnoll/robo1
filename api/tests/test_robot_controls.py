import json
import unittest
from unittest.mock import Mock

from app.driver_seat import RobotControls


class RobotSessionControls(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stop = Mock()
        self.addCleanup(RobotControls.stations.clear)
        self.rover = RobotControls("rover", self.stop)
        self.first = Mock(readyState="open")
        self.second = Mock(readyState="open")
        self.rover.attach("first", 1, "visit", self.first)
        self.rover.attach("second", 1, "visit", self.second)

    async def test_combined_claim_and_deliberate_split(self):
        self.assertTrue(self.rover.claim_both("first", []))
        old = self.rover.occupants["camera"].grant
        self.rover.release("first", "camera")
        self.assertFalse(self.rover.claim_both("second", ["rover · driver"]))
        self.assertNotIn("camera", self.rover.occupants)
        self.assertFalse(self.rover.claim("second", "camera"))
        elsewhere = json.loads(self.second.send.call_args.args[0])["elsewhere"]
        self.assertTrue(self.rover.claim("second", "camera", acknowledged=elsewhere))
        self.assertFalse(self.rover.permits("first", "camera", old))
        self.assertFalse(self.rover.permits("first", "camera", self.rover.occupants["camera"].grant))
        self.stop.assert_not_called()
        self.rover.detach("first")
        self.stop.assert_called_once_with("first")
        self.assertEqual(self.rover.occupants["camera"].session, "second")
        self.rover.occupants["driver"].timeout.cancel()

    async def test_reconnect_needs_session_credential_account_and_visit(self):
        self.rover.claim_both("first", [])
        driver = self.rover.occupants["driver"]
        old, resume = driver.grant, driver.resume
        self.rover.detach("first")
        for account, visit in ((2, "visit"), (1, "other")):
            self.rover.attach("wrong", account, visit, None)
            self.assertFalse(self.rover.claim("wrong", "driver", resume=resume))
            self.rover.detach("wrong")
        self.assertFalse(self.rover.claim("second", "driver", resume="unrelated"))
        self.assertTrue(self.rover.claim("second", "driver", resume=resume))
        self.assertFalse(self.rover.permits("second", "driver", old))
        self.assertTrue(self.rover.permits("second", "driver", driver.grant))
        self.rover.occupants["camera"].timeout.cancel()
