"""Release regression checks using an isolated SQLite database or temporary PostgreSQL schema."""
import asyncio
from datetime import datetime, timedelta
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import main as gw
from app.billing import StripeGateway
from app.routers.wallet_routes import create_wallet_router


class ReleaseChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        url = os.environ.get("RELEASE_TEST_POSTGRES_URL")
        if url:
            schema = "release_test_" + uuid4().hex
            admin = create_async_engine(url)
            async with admin.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            async def cleanup_schema():
                async with admin.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
                await admin.dispose()
            self.addAsyncCleanup(cleanup_schema)
            self.engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        else:
            self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.temp.name}/test.db")
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(patch.object(gw, "AsyncSessionLocal", self.sessions))
        gateway = StripeGateway(billing_mode="test")
        self.enterContext(patch.object(gw, "stripe_gateway", gateway))
        async with self.engine.begin() as conn:
            await conn.run_sync(gw.Base.metadata.create_all)
        async with self.sessions.begin() as db:
            self.owner = gw.User(email="owner", password_hash="unused")
            self.other = gw.User(email="guest", password_hash="unused")
            db.add_all([self.owner, self.other])
            await db.flush()
            self.lobby = gw.Lobby(owner_id=self.owner.id, name="Private", access_key="fixture", ros_host="", ros_port=0)
            db.add(self.lobby)
            await db.flush()
            db.add(gw.Bot(lobby_id=self.lobby.id, name="Rover", ros_namespace="fixture"))
            db.add(gw.LobbyBillingConfig(lobby_id=self.lobby.id, enabled=True, require_reservation_approval=False,
                rate_card_json=[{"dimension":"time_minute", "unit_price_cents":100}]))
        self.hook = next(r.endpoint for r in create_wallet_router(gw).routes if r.path == "/api/stripe/webhook")

    async def test_walking_attempt_lease_and_independent_observer(self):
        from app.landmark_sensor import marker_value
        from app.routers.navigation_routes import walking_router, host_action, end_connection, LandmarkMap, Goal
        endpoints = {r.name: r.endpoint for r in walking_router(gw).routes}
        sid = self.lobby.id
        async with self.sessions() as db:
            layout = LandmarkMap(points={"Door": (0, 0), "Desk": (2, 0)}, links=[("Door", "Desk")])
            revision = (await endpoints["publish"](sid, layout, self.owner, db))["revision"]
            goal = Goal(destination="Desk", map_revision=revision)
            submitted = await endpoints["submit"](sid, goal, "retry-key", self.owner, db)
            repeat = await endpoints["submit"](sid, goal, "retry-key", self.owner, db)
            self.assertEqual(submitted["id"], repeat["id"])
        tid = submitted["id"]

        async def act(connection, action, epoch=None, readings=None):
            async with self.sessions() as db:
                return await host_action(db, sid, connection, {"task": tid, "action": action, "epoch": epoch}, readings)

        attempts = await asyncio.gather(act("a", "accept"), act("b", "accept"), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, ValueError) for x in attempts), 1)
        winner = next(i for i, x in enumerate(attempts) if isinstance(x, dict))
        connection, epoch = ("a", "b")[winner], attempts[winner]["epoch"]
        async with self.sessions() as db:
            await end_connection(db, connection)
            paused = await endpoints["status"](sid, tid, self.owner, db)
            self.assertEqual((paused["state"], paused["outcome"], paused["attempt"]), ("paused", "open", None))
        resumed = await act(connection, "accept")
        self.assertNotEqual(epoch, resumed["epoch"])
        with self.assertRaises(ValueError):
            await act(connection, "heartbeat", epoch)
        observed = await act("observer", "verify", readings=[(marker_value(sid, revision, "Desk"), 80)])
        self.assertEqual(observed["outcome"], "succeeded")
        self.assertIsNone(observed["evidence"]["attempt"])
        with self.assertRaises(ValueError):
            await act(connection, "accept")

    async def test_replacing_waypoint_fences_attempt_and_preserves_retry_identity(self):
        from app.routers.navigation_routes import walking_router, LandmarkMap, Goal, host_action
        endpoints = {r.name: r.endpoint for r in walking_router(gw).routes}
        sid = self.lobby.id
        async with self.sessions() as db:
            layout = LandmarkMap(points={"Door": (0, 0), "Desk": (2, 0)}, links=[("Door", "Desk")])
            revision = (await endpoints["publish"](sid, layout, self.owner, db))["revision"]
            door = Goal(destination="Door", map_revision=revision)
            desk = Goal(destination="Desk", map_revision=revision)
            first = await endpoints["submit"](sid, door, "first", self.owner, db)
            request = {"task": first["id"], "action": "accept"}
            attempt = await host_action(db, sid, "phone", request)
            second = await endpoints["submit"](sid, desk, "second", self.owner, db)
            stale = await host_action(db, sid, "phone", dict(request, action="heartbeat", epoch=attempt["epoch"]))
            self.assertEqual((stale["outcome"], stale["reason"], stale["attempt"]), ("cancelled", "replaced", None))
            self.assertFalse(any(stale["axes"]))
            retry = await endpoints["submit"](sid, door, "first", self.owner, db)
            self.assertEqual(retry["id"], first["id"])
            self.assertEqual(retry["state"], "cancelled")
            pending = await endpoints["pending"](sid, self.owner, db)
            self.assertEqual([item["id"] for item in pending], [second["id"]])

    async def test_desktop_picker_requires_host_permission(self):
        async with self.sessions.begin() as db:
            lobby = await db.get(gw.Lobby, self.lobby.id)
            lobby.game_style = "remote"
            lobby.is_public = True
            await db.flush()
            expected = [{"id": lobby.id, "name": lobby.name, "game_style": "remote"}]
            self.assertEqual(await gw.desktop_lobbies(self.owner, db), expected)
            self.assertEqual(await gw.desktop_lobbies(self.other, db), [])
            member = gw.LobbyMembership(lobby_id=lobby.id, user_id=self.other.id, role="editor")
            db.add(member)
            await db.flush()
            self.assertEqual(await gw.desktop_lobbies(self.other, db), expected)
            member.role = "host"
            await db.flush()
            self.assertEqual(await gw.desktop_lobbies(self.other, db), expected)
            with self.assertRaises(HTTPException):
                await gw.require_settings_editor(db, lobby, self.other.id)
            member.role = "pilot"
            await db.flush()
            self.assertEqual(await gw.desktop_lobbies(self.other, db), [])

    async def test_server_rendering_uses_lobby_owners_membership(self):
        self.enterContext(patch.object(gw, "_cap_persist_lock", asyncio.Lock()))
        async with self.sessions.begin() as db:
            player = gw.VirtualPlayer(lobby_id=self.lobby.id, namespace="render-test", name="Camera")
            db.add(player)
            sub = gw.UserSubscription(user_id=self.other.id, plan_id="on_demand", status="active")
            db.add(sub)
        self.assertFalse(await gw.ensure_virtual_source("render-test"))
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException) as denied:
                await gw.hosting_style(db, self.owner.id, gw.SERVER_MAP)
            self.assertEqual(denied.exception.status_code, 402)
            (await db.get(gw.Lobby,self.lobby.id)).game_style = gw.SERVER_MAP
        with self.assertRaises(HTTPException) as denied:
            await gw.ensure_virtual_source("render-test")
        self.assertEqual(denied.exception.status_code, 402)
        self.assertNotIn("render-test", gw.robot_incoming_tracks)
        async with self.sessions.begin() as db:
            row = await db.get(gw.UserSubscription, sub.id)
            row.user_id = self.owner.id
            row.current_period_end = datetime.utcnow() + timedelta(hours=1)
            row.cancel_at_period_end = True
        async with self.sessions.begin() as db:
            self.assertEqual(await gw.hosting_style(db,self.owner.id,gw.SERVER_MAP),gw.SERVER_MAP)
            (await db.get(gw.Lobby,self.lobby.id)).game_style = "remote"
        self.assertFalse(await gw.ensure_virtual_source("render-test"))
        async with self.sessions.begin() as db:
            (await db.get(gw.Lobby,self.lobby.id)).game_style = gw.SERVER_MAP
        self.assertTrue(await gw.ensure_virtual_source("render-test"))
        track = gw.robot_incoming_tracks["render-test"]
        async with self.sessions.begin() as db:
            row = await db.get(gw.UserSubscription, sub.id)
            row.current_period_end = datetime.utcnow() - timedelta(seconds=1)
        await gw.expire_unsubscribed_renderers()
        self.assertNotIn("render-test", gw.virtual_ns_world)
        self.assertEqual(track.readyState, "ended")

    async def test_car_admission_combines_station_roles_and_fresh_devices(self):
        from app.models import DeviceReport, StationEntryRule, CarPassenger
        from app.routers.car_routes import occupants, station_access
        async with self.sessions.begin() as db:
            station = await db.get(gw.Lobby, self.lobby.id)
            station.is_public = True
            db.add(StationEntryRule(station_id=station.id, requirements=["pilot", "gamepad"]))
            db.add(gw.LobbyMembership(lobby_id=station.id, user_id=self.other.id, role="pilot"))
            pad = DeviceReport(user_id=self.owner.id, device_id="test", capabilities=["gamepad"], updated_at=datetime.utcnow())
            db.add(pad)
            await db.flush()
            async def allowed():
                _, ids = await occupants(db, self.other.id)
                return (await station_access(db, ids, [station]))[station.id]["allowed"]
            self.assertFalse(await allowed())
            db.add(CarPassenger(user_id=self.other.id, driver_id=self.owner.id))
            await db.flush()
            self.assertTrue(await allowed())
            self.assertEqual(await gw.lobby_role(db, station, self.other.id), "pilot")
            pad.updated_at -= timedelta(minutes=2)
            await db.flush()
            self.assertFalse(await allowed())

    async def test_only_station_editors_can_publish_the_table_workflow(self):
        from app.models import StationSeatPlan
        from app.routers.table_routes import TableRooms, create_table_router
        from app.workflow_publication import Preset
        routes = {r.name:r.endpoint for r in create_table_router(gw, TableRooms()).routes}
        body = Preset(entry="PlayTable@1")
        async with self.sessions() as db:
            station = await db.get(gw.Lobby, self.lobby.id)
            station.game_style = "remote"
            db.add(StationSeatPlan(station_id=station.id, groups=[
                {"name":n,"distinct_session":True} for n in ("Red","Blue")]))
            await db.commit()
            with self.assertRaises(HTTPException) as denied:
                await routes["publish_workflow"](station.id, body, self.other, db)
            self.assertEqual(denied.exception.status_code,403)
            db.add(gw.LobbyMembership(lobby_id=station.id, user_id=self.other.id, role="editor"))
            await db.commit()
            published = await routes["publish_workflow"](station.id, body, self.other, db)
            self.assertEqual(published, await routes["discover_workflow"](station.id,self.other,db))
            self.assertEqual(published, await routes["publish_workflow"](station.id,body,self.owner,db))

    async def test_two_sessions_one_account_fill_distinct_game_seats(self):
        from app.routers.car_routes import (car_router, DeviceInput, Requirements, SeatGroup, SessionChoice,
                                           Navigation, station_access, live_sessions)
        from app.routers.table_routes import station_car, table_player
        routes = {r.path:r.endpoint for r in car_router(gw).routes}
        sid, uid = self.lobby.id, self.owner.id
        self.enterContext(patch.dict(live_sessions,{(uid,"laptop"):True,(uid,"phone"):True}))
        async with self.sessions() as db:
            groups = [SeatGroup(name="Red",distinct_session=True),SeatGroup(name="Blue",distinct_session=True)]
            await routes["/api/stations/{sid}/entry"](sid,Requirements(requirements=[],groups=groups),self.owner,db)
            await routes["/api/car/prepare/{sid}"](sid,self.owner,db)
            for device in ("laptop","phone"):
                await routes["/api/car/devices"](DeviceInput(device_id=device,capabilities=[]),self.owner,db)
            claim = routes["/api/car/seats/{sid}"]
            await claim(sid,SessionChoice(device_id="laptop",seat="Red"),self.owner,db)
            for device in ("laptop","phone"):
                with self.assertRaises(HTTPException):
                    await claim(sid,SessionChoice(device_id=device,seat="Blue"),self.owner,db)
            await claim(sid,SessionChoice(device_id="phone",seat="Blue",acknowledge=True),self.owner,db)
            await routes["/api/car/navigation"](Navigation(driver_id=uid,station_id=sid),self.owner,db)
            car = await station_car(db,uid,sid)
            self.assertEqual([m["player"] for m in car["members"]], ["seat-Red","seat-Blue"])
            self.assertEqual(await table_player(db,car,uid,sid,"phone"),"seat-Blue")
            live_sessions.pop((uid,"phone"))
            self.assertFalse((await station_access(db,[uid],[self.lobby]))[sid]["allowed"])
            self.assertIsNone(await station_car(db,uid,sid))

    async def test_session_handlers_gate_arrival_and_remain_bound_to_the_voting_car(self):
        from app.models import CarPassenger, CarSessionClaim
        from app.routers.car_routes import car_router, DeviceInput, Navigation, live_sessions, station_access
        from app.routers.table_routes import TableRooms, station_car, table_player
        from app.table_workflow import publish
        routes = {r.path:r.endpoint for r in car_router(gw).routes}
        driver, friend = self.owner.id, self.other.id
        sid = self.lobby.id
        self.enterContext(patch.dict(live_sessions,{(driver,"main"):True,(friend,"other"):True}))
        async with self.sessions() as db:
            station = await db.get(gw.Lobby,sid)
            station.game_style = "remote"
            db.add(CarPassenger(driver_id=driver,user_id=friend))
            await publish(db,station,TableRooms())
            async def report(user, device, handlers):
                await routes["/api/car/devices"](DeviceInput(device_id=device,capabilities=[],handlers=handlers),user,db)
            async def allowed():
                return (await station_access(db,[driver,friend],[station]))[sid]["allowed"]
            await report(self.owner,"main",["TakeTurn@1"])
            await report(self.other,"other",[])
            self.assertFalse(await allowed())
            await report(self.other,"other",["TakeTurn@1"])
            self.assertTrue(await allowed())
            navigate = routes["/api/car/navigation"]
            vote = Navigation(driver_id=driver,station_id=sid)
            await navigate(vote,self.owner,db)
            self.assertIsNone(await db.get(CarSessionClaim,(driver,sid,"Red")))
            await navigate(vote,self.other,db)
            car = await station_car(db,driver,sid)
            self.assertEqual(car["workflow_handlers"], {"TakeTurn@1":car["workflow_sessions"]})
            self.assertNotEqual(car["workflow_sessions"]["red"],car["workflow_sessions"]["blue"])
            live_sessions[driver,"phone"] = True
            await report(self.owner,"phone",["TakeTurn@1"])
            self.assertIsNone(await table_player(db,car,driver,sid,"phone"))
            await report(self.other,"other",[])
            self.assertIsNone(await station_car(db,driver,sid))
            self.assertFalse(await allowed())

    async def test_optional_host_binding_follows_claim_and_release(self):
        from app.driver_seat import DRIVE
        from app.routers.car_routes import car_router, DeviceInput, Navigation, SessionChoice, live_sessions
        from app.routers.table_routes import TableRooms, station_car
        from app.table_workflow import publish, resolve_publication
        from app.workflow_publication import WorkflowBundle
        bundle = resolve_publication(WorkflowBundle.model_validate({
            k:v for k,v in DRIVE.items() if k not in ("controls", "digest")}))
        routes = {r.path:r.endpoint for r in car_router(gw).routes}
        sid, uid = self.lobby.id, self.owner.id
        self.enterContext(patch.dict(live_sessions,{(uid,"laptop"):True,(uid,"phone"):True}))
        async with self.sessions() as db:
            station = await db.get(gw.Lobby,sid)
            station.game_style = "remote"
            await publish(db, station, TableRooms(), bundle)
            await routes["/api/car/prepare/{sid}"](sid,self.owner,db)
            for device in ("laptop","phone"):
                await routes["/api/car/devices"](DeviceInput(device_id=device,capabilities=[]),self.owner,db)
            claim = routes["/api/car/seats/{sid}"]
            await claim(sid,SessionChoice(device_id="laptop",seat="Driver_session"),self.owner,db)
            await routes["/api/car/navigation"](Navigation(driver_id=uid,station_id=sid),self.owner,db)
            combined = (await station_car(db,uid,sid))["workflow_sessions"]
            self.assertEqual(combined["driver_session"], combined["camera_session"])
            selection = SessionChoice(device_id="phone",seat="Camera_session",acknowledge=True)
            await claim(sid,selection,self.owner,db)
            split = (await station_car(db,uid,sid))["workflow_sessions"]
            self.assertEqual(split["driver_session"], combined["driver_session"])
            self.assertNotEqual(split["camera_session"], combined["camera_session"])
            await claim(sid,selection.model_copy(update={"release":True}),self.owner,db)
            self.assertEqual((await station_car(db,uid,sid))["workflow_sessions"], combined)

    async def test_publishing_preserves_existing_car_admission_and_seat_claims(self):
        from app.models import CarSessionClaim
        from app.routers.car_routes import car_router, DeviceInput, Requirements, SeatGroup, SessionChoice, station_access, live_sessions
        from app.routers.table_routes import TableRooms
        from app.table_workflow import publish, station_groups
        routes = {r.path:r.endpoint for r in car_router(gw).routes}
        sid, uid = self.lobby.id, self.owner.id
        self.enterContext(patch.dict(live_sessions,{(uid,"pad"):True}))
        async with self.sessions() as db:
            station = await db.get(gw.Lobby,sid)
            station.game_style = "remote"
            original = [SeatGroup(name="Pilot", capabilities=["gamepad"], distinct_session=True),
                        SeatGroup(name="Navigator", distinct_session=True), SeatGroup(name="Observer")]
            edit = routes["/api/stations/{sid}/entry"]
            await edit(sid,Requirements(requirements=[],groups=original),self.owner,db)
            await routes["/api/car/prepare/{sid}"](sid,self.owner,db)
            await routes["/api/car/devices"](DeviceInput(device_id="pad",capabilities=["gamepad"]),self.owner,db)
            await routes["/api/car/seats/{sid}"](sid,SessionChoice(device_id="pad",seat="Pilot"),self.owner,db)
            before = await station_access(db,[uid],[station])
            await publish(db, station, TableRooms())
            self.assertEqual(before,await station_access(db,[uid],[station]))
            self.assertEqual(before[sid]["open_groups"],["Navigator"])
            effective = await station_groups(db,sid)
            self.assertEqual([g.get("workflow_input") for g in effective],["red","blue",None])
            self.assertEqual(effective[0]["capabilities"],["gamepad"])
            await edit(sid, Requirements(requirements=[],groups=original+[SeatGroup(name="Camera")]),self.owner,db)
            with self.assertRaises(HTTPException) as denied:
                await edit(sid,Requirements(requirements=[],groups=[]),self.owner,db)
            self.assertEqual(denied.exception.status_code,422)
            self.assertIsNotNone(await db.get(CarSessionClaim,(uid,sid,"Pilot")))

    async def test_car_votes_replace_and_require_every_rider(self):
        from app.models import CarPassenger, CarNavigation, CarProposal
        from app.routers.car_routes import car_router, Navigation
        from app.routers.table_routes import station_car
        routes = {r.path:r.endpoint for r in car_router(gw).routes}
        choose = routes["/api/car/navigation"]
        async with self.sessions() as db:
            station = await db.get(gw.Lobby,self.lobby.id)
            station.is_public = True
            alt = gw.Lobby(owner_id=self.owner.id, name="Other", access_key="other",
                           ros_host="", ros_port=0, is_public=True)
            third = gw.User(email="third",password_hash="unused")
            db.add_all([alt,third])
            await db.flush()
            driver = self.owner.id
            db.add_all([CarPassenger(driver_id=driver,user_id=u.id) for u in (self.other,third)])
            await db.commit()
            def vote(station_id,ballot=None):
                return Navigation(driver_id=driver,station_id=station_id,ballot=ballot)
            await choose(vote(station.id),self.owner,db)
            first = (await db.get(CarProposal,driver)).ballot
            await choose(vote(alt.id),third,db)
            proposal = await db.get(CarProposal,driver)
            self.assertEqual(proposal.approvals,[third.id])
            with self.assertRaises(HTTPException) as stale:
                await choose(vote(station.id,first),self.other,db)
            self.assertEqual(stale.exception.status_code,409)
            for _ in range(2):
                await choose(vote(alt.id,proposal.ballot),self.other,db)
            self.assertIsNone(await station_car(db,driver,alt.id))
            await choose(vote(alt.id,proposal.ballot),self.owner,db)
            self.assertIsNone(await db.get(CarProposal,driver))
            self.assertEqual((await db.get(CarNavigation,driver)).station_id,alt.id)
            self.assertEqual(await station_car(db,third.id,alt.id),await station_car(db,driver,alt.id))
            await routes["/api/car/leave"](third,db)
            self.assertIsNone(await station_car(db,third.id,alt.id))
            remaining = await station_car(db,driver,alt.id)
            self.assertEqual([m["name"] for m in remaining["members"]],[self.owner.email,self.other.email])

    async def test_station_roles_claimed_once_per_visit(self):
        from app.models import CarPassenger, StationVisit
        from app.routers.car_routes import car_router, Navigation, Requirements, RoleChoice
        routes = {r.path:r.endpoint for r in car_router(gw).routes}
        sid, driver = self.lobby.id, self.owner.id
        async with self.sessions() as db:
            db.add(CarPassenger(driver_id=driver,user_id=self.other.id))
            await db.commit()
            await routes["/api/stations/{sid}/entry"](sid,Requirements(requirements=[],roles=["Pilot","Navigator"]),self.owner,db)
            for rider in (self.owner,self.other):
                await routes["/api/car/navigation"](Navigation(driver_id=driver,station_id=sid),rider,db)
            visit = (await db.get(StationVisit,driver)).visit_id
        async def claim(rider,role):
            async with self.sessions() as db:
                await routes["/api/stations/{sid}/my-role"](sid,RoleChoice(visit=visit,role=role),rider,db)
        riders = [self.owner,self.other]
        results = await asyncio.gather(*(claim(r,"Pilot") for r in riders),return_exceptions=True)
        self.assertEqual(results.count(None),1)
        loser = 1-results.index(None)
        self.assertEqual(results[loser].status_code,409)
        await claim(riders[loser],"Navigator")
        async with self.sessions() as db:
            car = await routes["/api/car"](self.owner,db)
            self.assertTrue(car["station_roles"]["ready"])
            self.assertEqual(car["visit"],visit)
        await claim(riders[loser],None)
        async with self.sessions() as db:
            car = await routes["/api/car"](self.owner,db)
            self.assertFalse(car["station_roles"]["ready"])

    async def test_departing_rider_removes_required_station_role(self):
        from app.models import CarPassenger, CarNavigation, StationEntryRule
        from app.routers.car_routes import car_router
        async with self.sessions() as db:
            station = await db.get(gw.Lobby,self.lobby.id)
            station.is_public = True
            db.add_all([CarPassenger(driver_id=self.owner.id,user_id=self.other.id),
                        CarNavigation(driver_id=self.owner.id,station_id=station.id),
                        StationEntryRule(station_id=station.id,requirements=["pilot"]),
                        gw.LobbyMembership(lobby_id=station.id,user_id=self.other.id,role="pilot")])
            await db.commit()
            leave = next(r.endpoint for r in car_router(gw).routes if r.path=="/api/car/leave")
            await leave(self.other,db)
            self.assertIsNone(await db.get(CarNavigation,self.owner.id))

    async def test_host_as_passenger_sponsors_private_station_play_only(self):
        from app.models import CarPassenger
        from app.routers.car_routes import station_access
        async with self.sessions() as db:
            station = await db.get(gw.Lobby,self.lobby.id)
            db.add(CarPassenger(driver_id=self.other.id,user_id=self.owner.id))
            await db.commit()
            self.assertTrue((await station_access(db,[self.other.id,self.owner.id],[station]))[station.id]["allowed"])
            detail = await gw.get_lobby_detail(station.id,self.other,db)
            self.assertTrue(detail.car_access["allowed"])
            self.assertIsNone(detail.access_key)
            self.assertFalse(detail.can_edit_settings)
            self.assertIn(station.id,[s.id for s in (await gw.list_lobbies(current_user=self.other, session=db))["items"]])
            with self.assertRaises(HTTPException):
                await gw.settings_lobby(db,station.id,self.other.id)
            await db.delete(await db.get(CarPassenger,self.owner.id))
            await db.commit()
            self.assertIsNone(await gw.visible_lobby(station.id,self.other.id))
            with self.assertRaises(HTTPException):
                await gw.get_lobby_detail(station.id,self.other,db)

    async def test_authenticated_host_editor_sponsors_only_while_hosting(self):
        from app.models import CarPassenger
        from app.routers.car_routes import desktop_host_users
        async with self.sessions() as db:
            host = gw.User(email="hosting-editor",password_hash="unused")
            db.add(host)
            await db.flush()
            role = gw.LobbyMembership(lobby_id=self.lobby.id,user_id=host.id,role="editor")
            db.add_all([role,CarPassenger(user_id=host.id,driver_id=self.other.id)])
            await db.commit()
            self.assertIsNone(await gw.visible_lobby(self.lobby.id,self.other.id))
            with patch.dict(desktop_host_users,{self.lobby.id:host.id}):
                self.assertIsNotNone(await gw.visible_lobby(self.lobby.id,self.other.id))
                self.assertTrue((await gw.list_lobbies(current_user=self.other,session=db))["items"])
                role.role="viewer"
                await db.commit()
                self.assertIsNone(await gw.visible_lobby(self.lobby.id,self.other.id))
                self.assertFalse((await gw.list_lobbies(current_user=self.other,session=db))["items"])

    async def test_lobby_scope(self):
        self.assertIsNone(await gw.visible_lobby(self.lobby.id, self.other.id))
        self.assertIsNotNone(await gw.visible_lobby(self.lobby.id, self.owner.id))
        ws = AsyncMock()
        ws.receive_json.return_value = {}
        await gw.lobby_status_ws(ws)
        ws.close.assert_awaited_once_with(code=1008)
        ws.send_json.assert_not_awaited()
        with patch.object(gw, "teardown_virtual_source", new_callable=AsyncMock) as teardown:
            await gw.handle_forwarder_offer(ws, {"robot":"fixture", "sdp":"unused"}, self.lobby.id + 1)
            teardown.assert_not_awaited()
        self.assertEqual(await gw.get_lobby_id_for_robot("fixture"), self.lobby.id)

    async def test_public_lobby_pricing_and_management(self):
        async with self.sessions.begin() as db:
            lobby = await db.get(gw.Lobby, self.lobby.id)
            lobby.is_public = True
            await db.flush()
            pricing = await gw.get_lobby_billing_endpoint(lobby.id, self.other, db)
            self.assertEqual(pricing["summary"]["bot_rates"]["*"][0]["unit_price_cents"], 100)
            self.assertNotIn("rate_card", pricing)
            self.assertNotIn("approval_unlock_threshold", pricing["summary"])
            with self.assertRaises(HTTPException) as denied:
                await gw.get_lobby_billing_endpoint(lobby.id, self.other, db, management=True)
            self.assertEqual(denied.exception.status_code, 403)
            admin = await gw.get_lobby_billing_endpoint(lobby.id, self.owner, db, management=True)
            self.assertEqual(admin["rate_card"][0]["unit_price_cents"], 100)
            self.assertIn("earnings", admin)
            with self.assertRaises(HTTPException) as denied:
                await gw.publish_lobby_capability_endpoint(lobby.id, gw.LobbyServicePublishIn(service_type="inspection"), self.other, db)
            self.assertEqual(denied.exception.status_code, 403)

    async def test_capability_audience_and_editor_revocation(self):
        async with self.sessions() as db:
            lid = self.lobby.id
            # A viewer/pilot selection in a browser never grants a persisted membership.
            class_change = gw.LobbyMemberIn(email=self.other.email, role="editor")
            with self.assertRaises(HTTPException) as denied:
                await gw.assign_lobby_role(lid, class_change, self.other, db)
            self.assertEqual(denied.exception.status_code, 403)
            await gw.assign_lobby_role(lid, class_change, self.owner, db)
            self.assertIsNotNone(await gw.visible_lobby(lid, self.other.id))
            svc = await gw.publish_lobby_capability_endpoint(lid, gw.LobbyServicePublishIn(
                service_type="inspection", title="Pilot camera", audience=["pilot"]), self.other, db)
            path = gw.lobby_service_path(lid, svc["service_id"])
            self.assertNotIn(path, gw.capability_broker.facts)
            for role, count in (("editor", 1), ("pilot", 1), ("viewer", 0), ("joiner", 0)):
                self.assertEqual(len(await gw.role_services(db, lid, role)), count)
            self.assertNotIn("audience", (await gw.role_services(db, lid, "pilot"))[0])
            settings = await gw.get_lobby_billing_endpoint(lid, self.other, db, management=True)
            self.assertIn("rate_card", settings)
            self.assertNotIn("earnings", settings)
            await gw.update_lobby_billing_endpoint(lid, gw.LobbyBillingUpdateIn(enabled=False), self.other, db)
            await gw.update_lobby_capability_endpoint(lid, svc["service_id"],
                gw.LobbyServiceUpdateIn(audience=["viewer", "pilot", "joiner"]), self.other, db)
            self.assertIn(path, gw.capability_broker.facts)
            await gw.update_lobby_capability_endpoint(lid, svc["service_id"],
                gw.LobbyServiceUpdateIn(audience=[]), self.other, db)
            self.assertNotIn(path, gw.capability_broker.facts)
            await gw.revoke_lobby_role(lid, self.other.id, self.owner, db)
            self.assertIsNone(await gw.visible_lobby(lid, self.other.id))
            for write in (
                gw.delete_lobby_capability_endpoint(lid, svc["service_id"], self.other, db),
                gw.update_lobby_billing_endpoint(lid, gw.LobbyBillingUpdateIn(enabled=True), self.other, db),
            ):
                with self.assertRaises(HTTPException) as denied:
                    await write
                self.assertEqual(denied.exception.status_code, 403)
            await gw.delete_lobby_capability_endpoint(lid, svc["service_id"], self.owner, db)

    async def test_editor_guest_access_and_revocation(self):
        from app.routers.table_routes import Access, Guest, Offer, TableRooms, create_table_router
        from starlette.requests import Request
        routes = {r.name: r.endpoint for r in create_table_router(gw, TableRooms()).routes}
        request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1234)})
        async with self.sessions() as db:
            lid = self.lobby.id
            with self.assertRaises(HTTPException) as denied:
                await routes["save_access"](lid, Access(mode="public"), self.other, db)
            self.assertEqual(denied.exception.status_code, 403)
            await gw.assign_lobby_role(lid, gw.LobbyMemberIn(email=self.other.email, role="editor"), self.owner, db)
            invitation = await routes["save_access"](lid, Access(mode="password", password="join-test"), self.other, db)
            code = invitation["code"]
            with self.assertRaises(HTTPException) as denied:
                await routes["join"](code, Guest(name="Guest", password="wrong"), request, db)
            self.assertEqual(denied.exception.status_code, 403)
            joined = await routes["join"](code, Guest(name="Guest", password="join-test"), request, db)
            bearer = "Bearer " + joined["token"]
            with self.assertRaises(HTTPException):
                await gw.get_current_user(bearer, db)
            self.assertFalse((await db.get(gw.Lobby, lid)).is_public)
            await routes["save_access"](lid, Access(mode="private"), self.other, db)
            with self.assertRaises(HTTPException) as denied:
                await routes["offer"](lid, Offer(sdp="unused"), request, bearer, db)
            self.assertEqual(denied.exception.status_code, 403)

    async def test_wallet_confirmation(self):
        async with self.sessions.begin() as db:
            db.add(gw.UserWallet(user_id=self.owner.id, stripe_customer_id="cus_fixture"))
        async def deliver(**changes):
            obj = {"id":"checkout-fixture","customer":"cus_fixture","payment_status":"paid","currency":"usd","amount_total":800,
                   "metadata":{"kind":"wallet_topup","user_id":str(self.owner.id),"currency":"usd","amount_cents":"800"}}
            obj.update(changes)
            with patch.object(gw.stripe_gateway,"verify_webhook_event",return_value={
                "type":"checkout.session.completed","data":{"object":obj}
            }):
                async with self.sessions() as db:
                    return await self.hook(SimpleNamespace(body=AsyncMock(return_value=b"")), "", db)
        self.assertFalse((await deliver(payment_status="unpaid"))["credited"])
        for mismatch in ({"amount_total":900},{"currency":"eur"}):
            with self.assertRaises(HTTPException):
                await deliver(**mismatch)
        self.assertFalse((await deliver(customer="cus_other_environment"))["credited"])
        self.assertTrue((await deliver())["credited"])
        self.assertFalse((await deliver())["credited"])
        async with self.sessions() as db:
            rows = (await db.scalars(select(gw.WalletTransaction).where(gw.WalletTransaction.tx_type=="top_up"))).all()
            self.assertEqual([tx.amount_cents for tx in rows], [800])

    async def test_booking_hold(self):
        payload = gw.BillingCheckoutIn(bot_namespace="fixture", booking_type="reserved",
            scheduled_start=(datetime.utcnow()+timedelta(hours=1)).isoformat())
        async def book():
            async with self.sessions() as db:
                try:
                    return await gw.create_billing_checkout_endpoint(self.lobby.id,payload,self.owner,db)
                except HTTPException as exc:
                    return exc.status_code
        results = await asyncio.gather(book(),book())
        self.assertEqual(results.count(409),1)
        first = next(r for r in results if isinstance(r,dict))
        async with self.sessions.begin() as db:
            hold = await db.get(gw.BillingSession,first["session"]["id"])
            hold.created_at -= gw.CHECKOUT_HOLD
        second = await book()
        async with self.sessions() as db:
            hold = await db.get(gw.BillingSession,first["session"]["id"])
            await gw.confirm_booking_payment(db,hold,hold.quoted_cents,"pi_sim_old")
            self.assertEqual(hold.status,"payment_reversed")
            valid = await db.get(gw.BillingSession,second["session"]["id"])
            await gw.confirm_booking_payment(db,valid,valid.quoted_cents,"pi_sim_new")
            self.assertEqual(valid.status,"scheduled")

    async def test_guest_booking_migration_preserves_existing_reservations(self):
        from app.routers.public_bookings import migrate_guest_bookings
        if self.engine.dialect.name != "sqlite":
            self.skipTest("SQLite rebuild path")
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE billing_sessions (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)")
            await conn.exec_driver_sql("CREATE INDEX ix_booked_user ON billing_sessions(user_id)")
            await conn.exec_driver_sql("INSERT INTO billing_sessions VALUES(1, 42)")
            await migrate_guest_bookings(conn)
            await migrate_guest_bookings(conn)
            await conn.exec_driver_sql("INSERT INTO billing_sessions(id, user_id, guest_key_hash) VALUES(2, NULL, 'example')")
            self.assertEqual(await conn.scalar(text("SELECT user_id FROM billing_sessions WHERE id=1")), 42)
            self.assertTrue(await conn.scalar(text("SELECT sql FROM sqlite_master WHERE name='ix_booked_user'")))

    async def test_public_booking_link_lifecycle(self):
        from datetime import timezone
        from fastapi import Request
        from app.routers.public_bookings import Page, ReservationRequest, booking_router

        routes = {r.name: r.endpoint for r in booking_router(gw).routes}
        lid = self.lobby.id
        request = Request({"type":"http", "headers":[], "client":("127.0.0.1", 1234)})
        page = Page(enabled=True, robot="fixture", location="Test course")
        async with self.sessions.begin() as db:
            (await db.get(gw.Lobby, lid)).is_public = True
        async with self.sessions() as db:
            with self.assertRaises(HTTPException) as denied:
                await routes["configure"](lid, page, self.other, db)
            self.assertEqual(denied.exception.status_code, 403)
            await routes["configure"](lid, page, self.owner, db)
            cfg = await db.scalar(select(gw.LobbyBillingConfig).where(gw.LobbyBillingConfig.lobby_id == lid))
            cfg.require_reservation_approval = True
            await db.commit()
            slot = ReservationRequest(start=datetime.now(timezone.utc)+timedelta(minutes=2),
                                      minutes=5, total_cents=500, currency="usd")
            self.assertEqual(await routes["quote"](lid, slot, db), {"total_cents":500, "currency":"usd"})
            result = await routes["reserve"](lid, slot, request, db)
            _, sid, token = result["fragment"].split("/")
            sid = int(sid)
            bearer = "Bearer " + token
            with self.assertRaises(HTTPException) as conflict:
                await routes["reserve"](lid, slot, request, db)
            self.assertEqual(conflict.exception.status_code, 409)
            self.assertEqual(len((await routes["details"](lid, db))["busy"]), 1)
            with self.assertRaises(HTTPException):
                await routes["status"](sid, request, "Bearer invalid", db)
            self.assertFalse((await routes["status"](sid, request, bearer, db))["operate"])
            self.assertEqual((await routes["simulate"](sid, bearer, db))["status"], "pending_approval")
            await gw.approve_billing_reservation_endpoint(sid, self.owner, db)
            self.assertFalse((await routes["status"](sid, request, bearer, db))["operate"])
            bs = await db.get(gw.BillingSession, sid)
            self.assertIsNone(bs.user_id)
            bs.scheduled_start = datetime.utcnow()-timedelta(minutes=1)
            await db.commit()
            self.assertTrue((await routes["status"](sid, request, bearer, db))["operate"])
            bs.scheduled_end = datetime.utcnow()
            await db.commit()
            self.assertFalse((await routes["status"](sid, request, bearer, db))["operate"])
            (await db.get(gw.Lobby, lid)).is_public = False
            await db.commit()
            with self.assertRaises(HTTPException) as unavailable:
                await routes["details"](lid, db)
            self.assertEqual(unavailable.exception.status_code, 404)

    async def test_production_configuration(self):
        with patch.object(gw,"stripe_gateway",StripeGateway(billing_mode="production")):
            with self.assertRaises(RuntimeError):
                await gw.startup_event()
            async with self.sessions() as db:
                with self.assertRaises(HTTPException) as error:
                    await gw.health_ready(db)
                self.assertEqual(error.exception.status_code,503)


if __name__ == "__main__":
    unittest.main()
