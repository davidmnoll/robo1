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
