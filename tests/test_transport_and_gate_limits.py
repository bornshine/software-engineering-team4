import io
import threading
import time
import unittest
from unittest.mock import Mock

from orchestrator.delegation_contract import normalize_delegation_config
from orchestrator.engine import OrchestratorEngine
from se_llm.http_limits import gateway_slot, read_body


class TransportLimitsTests(unittest.TestCase):
    def test_slow_drip_exceeds_total_deadline(self):
        class Drip:
            def read(self, size):
                time.sleep(0.005)
                return b"x"

        with self.assertRaises(TimeoutError):
            read_body(Drip(), 0.02, 100)

    def test_limit_includes_all_chunks(self):
        body = b"x" * 65537
        self.assertEqual(read_body(io.BytesIO(body), 1, len(body)), body)
        with self.assertRaises(ConnectionError):
            read_body(io.BytesIO(body), 1, len(body) - 1)

    def test_slot_timeout_and_replacement(self):
        busy = threading.Semaphore(0)
        with self.assertRaises(TimeoutError):
            with gateway_slot(lambda: busy, 0.01):
                self.fail("occupied slot acquired")
        available = threading.Semaphore(1)
        get = Mock(side_effect=[busy, available, available])
        with gateway_slot(get, 1):
            self.assertFalse(available.acquire(blocking=False))
        self.assertTrue(available.acquire(blocking=False))


class GateLimitsTests(unittest.TestCase):
    def test_unreadable_e1_never_activates(self):
        engine = Mock()
        engine._acceptance_governance_config.return_value = {"executable_xinteg_enabled": True}
        path = engine._e1_e8_state_path.return_value
        path.read_text.side_effect = [OSError(), "{bad", "{}"]
        for _ in range(3):
            with self.assertLogs("orchestrator.engine", "WARNING"):
                self.assertEqual(OrchestratorEngine._activate_xintegr_locked(engine, Mock()), [])
        engine._get_architecture.assert_not_called()

    def test_delegation_branch_and_warnings(self):
        self.assertEqual(normalize_delegation_config()["target_branch"], "main")
        with self.assertLogs(level="WARNING") as log:
            config = normalize_delegation_config({"delegation": {
                "target_branch": "feature/new-SE", "mode": "bad", "other": True,
            }})
        self.assertEqual(config["target_branch"], "feature/new-SE")
        self.assertEqual(len(log.output), 2)
        for value in ("", " ", None, False, 1, "-x", "a..b", "a/b.lock", "x:y", "a\\b"):
            with self.subTest(value=value), self.assertLogs(level="WARNING"), self.assertRaises(ValueError):
                normalize_delegation_config({"delegation": {"target_branch": value}})
