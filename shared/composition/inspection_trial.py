"""Exercise Inspect@1 against the dev broker with an isolated recording station host."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import uuid
from urllib.request import Request, urlopen

from checkpoint import Executor
from reference import Run, load

DEV = "https://dev.robo1.app/api"
SLOTS = {"rover": "Navigate@1", "camera": "Capture@1", "reviewer": "Review@1"}


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def digest(wire):
    return hashlib.sha256(wire.encode()).hexdigest()


def resource(kind, identity, *indices):
    return {"type": kind, "id": identity, "indices": list(indices)}


def initial(run_id):
    return Run.start(load("inspection.json"), load("../../api/app/workflows/contracts.json"), run_id,
                     {"target": resource("Target", "meter-7")}, {slot: slot for slot in SLOTS})


class RecordingProvider:
    def __init__(self, db):
        self.db = sqlite3.connect(db)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, call TEXT, reply TEXT);
            CREATE TABLE IF NOT EXISTS photos (id TEXT PRIMARY KEY, pixels BLOB NOT NULL);
        """)

    def handle(self, op, call, hold=False):
        invocation = call["id"]
        if SLOTS.get(call["provider"]) != call["capability"]:
            raise ValueError("Invalid slot")
        with self.db:
            # Serialize lookup, effect and outcome, including cancellation before invocation.
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT call,reply FROM calls WHERE id=?", (invocation,)).fetchone()
            if row and row[0] != encode(call):
                raise ValueError("Invocation reused with different arguments")
            cached = json.loads(row[1]) if row else {"status": "missing"}
            if op == "lookup" or (op == "invoke" and row):
                return cached
            if op == "cancel":
                # This fixture has no ongoing physical effect. A stopped record fences late invokes.
                result = {"status": "stopped"}
            elif op != "invoke":
                raise ValueError("Unknown operation")
            elif hold:
                result = {"status": "running"}
            else:
                slot = call["provider"]
                tag, name, kind = {"rover": ("arrived", "arrival", "Arrival"),
                                   "camera": ("captured", "photo", "Photo"),
                                   "reviewer": ("accepted", "approval", "Approval")}[slot]
                index = call["args"]["photo" if slot == "reviewer" else "target"]["id"]
                if slot == "camera":
                    self.db.execute("INSERT INTO photos VALUES (?,?)", (invocation, b"P5\n1 1\n255\n\x80"))
                result = {"status": "completed", "tag": tag,
                          "fields": {name: resource(kind, invocation, index)}}
            self.db.execute("INSERT OR REPLACE INTO calls VALUES (?,?,?)",
                            (invocation, encode(call), encode(result)))
            return result


class Peer:
    def __init__(self, socket, station, trial):
        self.socket, self.station = socket, station
        self.prefix = f"lobby:{station}/world/inspection-trial/{trial}/"

    async def send(self, slot, verb, body):
        wire = encode({"path": self.prefix + slot, "verb": verb, "body": body, "prev": ""})
        await self.socket.send(encode({"type": "cap", "lobby_id": self.station, "message": wire}))
        return digest(wire)

    async def receive(self):
        while True:
            msg = json.loads(await self.socket.recv())
            if msg.get("type") == "error":
                raise RuntimeError(msg["error"])
            if msg.get("type") != "cap" or msg["lobby_id"] != self.station:
                continue
            wire = msg["message"]
            event = json.loads(wire)
            if event["path"].startswith(self.prefix):
                return event["path"][len(self.prefix):], event["verb"], event["body"], digest(wire)


@asynccontextmanager
async def connect(station, trial):
    import websockets
    async with websockets.connect("wss://dev.robo1.app/api/ws/lobby-status") as ws:
        await ws.send(encode({"type": "authenticate", "token": os.environ["ROBO1_TRIAL_TOKEN"]}))
        await ws.send(encode({"type": "subscribe_lobby_caps", "role": "viewer", "lobby_id": station}))
        yield Peer(ws, station, trial)


async def worker(folder, station, trial, run_id, mode):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    public = Ed25519PublicKey.from_public_bytes((folder / "provider.pub").read_bytes())
    host = Executor(folder / "executor.db", initial(run_id))
    async with connect(station, trial) as peer:
        async def exchange(op, call):
            slot = call["provider"]
            request = {"op": op, "call": call, "nonce": uuid.uuid4().hex}
            goal = await peer.send(slot, "goal", request)
            while True:
                source, verb, body, _ = await peer.receive()
                if source != slot or verb != "proof" or body.get("provenance", {}).get("goal") != goal:
                    continue
                result = body["value"]
                public.verify(bytes.fromhex(body["signature"]), encode([peer.prefix + slot, goal, result]).encode())
                return result

        while True:
            state = await host.step(exchange, lambda p, c, _: SLOTS.get(p) == c, cancel=mode == "cancel")
            if state != "ready":
                return state


async def trial(folder, station):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    (folder / "provider.pub").write_bytes(key.public_key().public_bytes_raw())
    trial_id = uuid.uuid4().hex
    inspect_id, cancel_id = trial_id + "-inspect", trial_id + "-stop"
    journal = RecordingProvider(folder / "provider.db")
    counts = {}
    recorded = asyncio.Event()
    held = asyncio.Event()
    cancel_received = asyncio.Event()
    allow_stop_ack = asyncio.Event()
    children = []
    async with connect(station, trial_id) as provider:
        for slot in SLOTS:
            goal = await provider.send(slot, "proof", {"manifest": {"mode": "LINEAR", "key": "FRESH",
                                       "schema": {"type": "STRUCT"}, "grants": ["lobby_owner"]}})
            while (await provider.receive())[3] != goal:
                pass

        async def serve():
            while True:
                slot, verb, body, goal = await provider.receive()
                if verb != "goal":
                    continue
                call, op = body["call"], body["op"]
                if call["provider"] != slot or call["id"].split("/")[0] not in (inspect_id, cancel_id):
                    continue
                count_key = (call["id"], op)
                counts[count_key] = counts.get(count_key, 0) + 1
                holding = call["id"] == cancel_id + "/1"
                result = journal.handle(op, call, hold=holding)
                if slot == "camera" and op == "invoke":
                    recorded.set()
                    continue
                if holding and op == "invoke":
                    held.set()
                    continue
                if holding and op == "cancel":
                    cancel_received.set()
                    await allow_stop_ack.wait()
                signature = key.sign(encode([provider.prefix + slot, goal, result]).encode()).hex()
                await provider.send(slot, "proof", {"value": result, "signature": signature,
                                                    "provenance": {"goal": goal}})

        async def launch(run_id, mode="advance"):
            child = await asyncio.create_subprocess_exec(sys.executable, __file__, "--worker",
                                                        str(folder), str(station), trial_id, run_id, mode)
            children.append(child)
            return child

        async def kill(child):
            child.kill()
            await child.wait()

        def checkpoint(run_id):
            with sqlite3.connect(folder / "executor.db") as db:
                return json.loads(db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()[0])

        async def exercise():
            child = await launch(inspect_id)
            await recorded.wait()
            await kill(child)
            capture = inspect_id + "/2"
            if checkpoint(inspect_id)["pending"]["id"] != capture:
                raise RuntimeError("Capture checkpoint missing")
            if await (await launch(inspect_id)).wait() != 0:
                raise RuntimeError("Recovery worker failed")
            result = checkpoint(inspect_id)["result"]
            photo, = journal.db.execute("SELECT id FROM photos").fetchall()
            if (photo[0] != capture or result["tag"] != "inspected" or result["values"]["photo"]["id"] != capture
                    or counts[capture, "invoke"] != 1 or counts[capture, "lookup"] != 1):
                raise RuntimeError("Capture recovery mismatch")
            child = await launch(cancel_id)
            await held.wait()
            await kill(child)
            child = await launch(cancel_id, "cancel")
            await cancel_received.wait()
            if checkpoint(cancel_id)["phase"] != "stopping":
                raise RuntimeError("Run advanced before stop acknowledgement")
            allow_stop_ack.set()
            if await child.wait() != 0 or checkpoint(cancel_id)["phase"] != "cancelled":
                raise RuntimeError("Stop acknowledgement missing")
            print(f"Dev station {station}, trial {trial_id}: one capture, one lookup, one photo; stop acknowledged.")

        server = asyncio.create_task(serve())
        test = asyncio.create_task(exercise())
        try:
            done, _ = await asyncio.wait([server, test], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (server, test):
                task.cancel()
            await asyncio.gather(server, test, return_exceptions=True)
            for child in children:
                if child.returncode is None:
                    await kill(child)
            for slot in SLOTS:
                await provider.send(slot, "proof", {"tombstone": True})


def run_dev():
    credentials = {"email": os.environ["ROBO1_USERNAME"], "password": os.environ["ROBO1_PASSWORD"]}
    request = Request(DEV + "/auth/login", data=encode(credentials).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=15) as response:
        token = json.load(response)["access_token"]
    station = int(os.environ["LOBBY_ID"])
    with urlopen(Request(DEV + "/lobbies", headers={"Authorization": "Bearer " + token}), timeout=15) as response:
        stations = json.load(response)["items"]
    if not any(s["id"] == station and s.get("is_owner") and not s["is_public"] for s in stations):
        raise ValueError("Select a private dev station owned by the recording account")
    os.environ["ROBO1_TRIAL_TOKEN"] = token
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(asyncio.wait_for(trial(Path(directory), station), timeout=90))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        directory, station, trial_id, run_id, mode = sys.argv[2:]
        result = asyncio.run(asyncio.wait_for(worker(Path(directory), int(station), trial_id, run_id, mode), 45))
        sys.exit(0 if result in ("finished", "cancelled") else 1)
    run_dev()
