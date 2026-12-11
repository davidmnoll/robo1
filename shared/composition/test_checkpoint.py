import tempfile
import unittest
from pathlib import Path

from checkpoint import Executor
from inspection_trial import RecordingProvider, initial


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def executor(self):
        host = Executor(self.root / "executor.db", initial("run"))
        self.addCleanup(host.db.close)
        return host

    async def test_unknown_invocation_blocks_after_restart(self):
        operations = []

        async def interrupted(op, call):
            operations.append((op, call["id"]))
            raise ConnectionError()

        async def missing(op, call):
            operations.append((op, call["id"]))
            return {"status": "missing"}

        with self.assertRaises(ConnectionError):
            await self.executor().step(interrupted, lambda *_: True)
        restored = self.executor()
        self.assertEqual(await restored.step(missing, lambda *_: True), "needs reconciliation")
        self.assertEqual(restored.run.state["phase"], "waiting")
        self.assertEqual(operations, [("invoke", "run/1"), ("lookup", "run/1")])

    async def test_stale_executor_cannot_send(self):
        old = self.executor()
        new = self.executor()
        await new.step(None, None, cancel=True)
        with self.assertRaisesRegex(RuntimeError, "Checkpoint changed"):
            await old.step(None, lambda *_: True)

    def test_provider_deduplicates_across_restart_and_fences_stopped_calls(self):
        path = self.root / "provider.db"
        provider = RecordingProvider(path)
        call = {"provider": "camera", "id": "run/2", "capability": "Capture@1",
                "args": {"target": {"id": "meter-7"}}}
        original = provider.handle("invoke", call)
        provider.db.close()
        provider = RecordingProvider(path)
        self.addCleanup(provider.db.close)
        self.assertEqual(original, provider.handle("invoke", call))
        self.assertEqual(original, provider.handle("lookup", call))
        with self.assertRaisesRegex(ValueError, "different arguments"):
            provider.handle("invoke", {**call, "args": {}})
        late = {**call, "id": "run/3"}
        provider.handle("cancel", late)
        self.assertEqual(provider.handle("invoke", late), {"status": "stopped"})
        self.assertEqual(provider.db.execute("SELECT COUNT(*) FROM photos").fetchone(), (1,))
