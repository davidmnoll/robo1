"""Single-host SQLite checkpoints for the composition interpreter."""
import json
import sqlite3

from reference import Run


class Executor:
    def __init__(self, file, initial):
        self.db = sqlite3.connect(file)
        self.db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        self.run = initial
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO runs VALUES (?, ?)",
                            (initial.state["run"], json.dumps(initial.state)))
        self.snapshot = self.db.execute("SELECT state FROM runs WHERE id=?",
                                        (initial.state["run"],)).fetchone()[0]
        self.run = Run.restore(initial.program, initial.contracts, json.loads(self.snapshot))

    def save(self):
        updated = json.dumps(self.run.state)
        with self.db:
            rows = self.db.execute("UPDATE runs SET state=? WHERE id=? AND state=?",
                                   (updated, self.run.state["run"], self.snapshot))
            if rows.rowcount != 1:
                raise RuntimeError("Checkpoint changed. Reopen the run.")
        self.snapshot = updated

    async def step(self, exchange, authorized, cancel=False):
        phase = self.run.state["phase"]
        if phase in ("finished", "cancelled"):
            return phase
        if cancel and phase != "stopping":
            self.run.cancel()
            self.save()
            phase = self.run.state["phase"]
            if phase == "cancelled":
                return phase
        if phase == "ready":
            call = self.run.dispatch(authorized)
            self.save()
            operation = "invoke"
        else:
            call = self.run.state["pending"]
            operation = "cancel" if phase == "stopping" else "lookup"
        reply = await exchange(operation, call)
        if operation == "cancel" and reply["status"] == "stopped":
            accepted = self.run.stopped(call["provider"], call["id"])
        elif operation != "cancel" and reply["status"] == "completed":
            accepted = self.run.accept(call["provider"], call["id"], reply["tag"], reply["fields"])
        else:
            return "stop unconfirmed" if phase == "stopping" else "needs reconciliation"
        if not accepted:
            raise ValueError("Unexpected outcome")
        self.save()
        return self.run.state["phase"]
