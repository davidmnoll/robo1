import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import language_tasks as tasks
from app.models import LanguageTask
from app.routers.table_routes import HostSeat, TableRooms


class StationTasks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(LanguageTask.__table__.create)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.rooms = TableRooms()
        self.host = AsyncMock()
        self.rooms.activate(1, self.host, "tasks", None, HostSeat("car", "session", (tasks.CAPABILITY,)))
        self.uid = str(uuid4())
        self.alice = self.join("alice")

    def join(self, name):
        peer = SimpleNamespace(lid=1, voter=name, attached=True, channel=Mock(readyState="open"))
        self.rooms.peers[name] = peer
        return peer

    async def send(self, actor, action, **fields):
        async with self.sessions() as db:
            await tasks.exchange(db, self.rooms, 1, {"action":action, "id":self.uid, **fields},
                                 **({"host":self.host} if actor is self.host else {"peer":actor}))
        if actor is self.host:
            return self.host.send_json.await_args.args[0]
        return json.loads(actor.channel.send.call_args.args[0])

    async def test_solo_assignment_and_confirmation(self):
        frame = await self.send(self.alice, "propose", description="Read the sign")
        self.assertEqual(frame["tasks"][0]["phase"], "assigned")
        invalid = await self.send(self.alice, "assert", revision=1)
        self.assertIn("error", invalid)
        await self.send(self.host, "assert", revision=1)
        frame = await self.send(self.alice, "approve", revision=2)
        self.assertEqual(frame["tasks"][0]["phase"], "completed")

    async def test_original_voters_and_reopened_assertion(self):
        bob = self.join("bob")
        frame = await self.send(self.alice, "propose", description="Read the sign")
        self.assertEqual(frame["tasks"][0]["phase"], "proposed")
        bob.attached = False
        self.assertEqual((await self.send(self.host, "sync"))["tasks"][0]["required"], 2)
        late = self.join("late")
        self.assertEqual((await self.send(late, "sync"))["tasks"], [])
        self.assertIn("error", await self.send(late, "approve", revision=1))
        bob.attached = True
        await self.send(bob, "approve", revision=1)
        await self.send(self.host, "assert", revision=2)
        await self.send(self.alice, "approve", revision=3)
        self.assertIn("error", await self.send(bob, "approve", revision=3))
        frame = await self.send(bob, "reject", revision=4)
        self.assertEqual(frame["tasks"][0]["phase"], "assigned")
        await self.send(self.host, "assert", revision=5)
        await self.send(bob, "approve", revision=6)
        frame = await self.send(self.alice, "approve", revision=7)
        self.assertEqual(frame["tasks"][0]["phase"], "completed")
