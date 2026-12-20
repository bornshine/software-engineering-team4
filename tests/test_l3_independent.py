import json
import tempfile
import threading
import time
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from execution_plane.remote import ExecutionSpool
from execution_plane.release_contract import ReleaseContract
from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import ExecutionRequestHandler
from execution_plane.service import ExecutionService
from se_contracts.hashing import stable_json_sha256


class IndependentTests(unittest.TestCase):
    def test_engine(self):
        fields = dict(project_id="p", spec_version="v", approval_id="a", required_groups=["g"],
                      plan_sha256="a"*64, scenario_files={}, scenario_sha256=stable_json_sha256({}))
        for engine in ("HTML5-Web", " Html5-WEB ", "html5-web"):
            with self.assertRaisesRegex(ValueError, "终局"):
                ReleaseContract(engine=engine, **fields)
            step = dict(id="s", click="#go", selector="#result", before="0", after="1", outcome="win")
            contract = ReleaseContract(engine=engine, html_cases=[dict(id="c", steps=[step])], **fields)
            self.assertEqual(contract.engine, "html5-web")

    def test_spool(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = SimpleNamespace(project_id="p", spec_version="v")
            bad, good = root / "bad.json", root / "good.json"
            bad.write_text('{"mac":"bad"}')
            good.touch()
            remote = Mock(role="execution", http_bridge=False)
            remote.binding.return_value = {}
            remote.publish.return_value = 0
            remote.incoming.return_value = [bad, good]
            valid = (2, {"event_id": "good"}, {}, "digest")
            spool = ExecutionSpool.__new__(ExecutionSpool)
            spool.receive_key = b"test-key"
            remote.decode.side_effect = lambda path, key: spool.decode(path, key) if path == bad else valid
            service = ExecutionService(root)
            service.remote = remote
            service._receive_remote = Mock(side_effect=[False, True, False])
            result = service.sync_remote(session, {})
            self.assertTrue(result["degraded"])
            self.assertEqual(result["received"], 1)
            self.assertEqual(service.dead_letters(session)[0]["file"], bad.name)
            self.assertFalse(service.sync_remote(session, {})["errors"])
            self.assertEqual(remote.decode.call_count, 3)
            result = service.execute_command(session, {}, "replay_dead_letter", {"file": bad.name})
            self.assertTrue(result["degraded"])
            self.assertEqual(service.dead_letters(session)[0]["attempts"], 2)
            remote.decode.side_effect = None
            remote.decode.return_value = (1, {"event_id": "bad"}, {}, "other")
            result = service.execute_command(session, {}, "replay_dead_letter", {"file": bad.name})
            self.assertEqual(result["received"], 1)
            self.assertEqual(service.dead_letters(session), [])

    def test_http_jobs(self):
        gate = threading.Event()
        runtime = Mock()
        def group(*args, **kwargs):
            gate.wait(4)
            return {"steps": [], "errors": []}
        runtime.autorun_group.side_effect = group
        runtime.autorun_chain.return_value = {"errors": [{"error_code": "ERR_EXEC_AI_PROVIDER"}]}
        server = SimpleNamespace(runtime=runtime, autorun_jobs=AutorunJobs(), server_address=("127.0.0.1", 80))
        self.addCleanup(gate.set)

        def request(method, suffix, project="p"):
            path = f"/api/projects/{project}/execution/{suffix}"
            raw = (f"{method} {path} HTTP/1.0\r\nHost: localhost\r\n"
                   "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
            conn = Mock()
            conn.makefile.return_value = BytesIO(raw.encode())
            output = BytesIO()
            conn.sendall.side_effect = output.write
            ExecutionRequestHandler(conn, ("127.0.0.1", 1234), server)
            headers, body = output.getvalue().split(b"\r\n\r\n", 1)
            return int(headers.split()[1]), json.loads(body)

        for route, code in [("autorun", "ERR_AUTORUN_NOOP"), ("autorun_chain", "ERR_EXEC_AI_PROVIDER")]:
            status, ticket = request("POST", route)
            self.assertEqual(status, 202, ticket)
            path = "jobs/" + ticket["job_id"]
            self.assertEqual(request("GET", path, "other")[0], 404)
            if route == "autorun":
                self.assertEqual(request("POST", route)[0], 409)
                gate.set()
            for _ in range(100):
                status, job = request("GET", path)
                if job["status"] == "failed":
                    break
                time.sleep(.01)
            self.assertEqual(job["error_code"], code)

    def test_run_qa_final_http_status_matches_business_outcome(self):
        runtime = Mock()
        server = SimpleNamespace(runtime=runtime, autorun_jobs=AutorunJobs(), server_address=("127.0.0.1", 80))

        def post_qa():
            raw = ("POST /api/projects/p/execution/run_qa_final HTTP/1.0\r\nHost: localhost\r\n"
                   "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
            conn = Mock()
            conn.makefile.return_value = BytesIO(raw.encode())
            output = BytesIO()
            conn.sendall.side_effect = output.write
            ExecutionRequestHandler(conn, ("127.0.0.1", 1234), server)
            headers, body = output.getvalue().split(b"\r\n\r\n", 1)
            return int(headers.split()[1]), json.loads(body)

        runtime.apply_command.return_value = {
            "integration_action": {
                "action": "run_qa_final",
                "status": "FAILED",
                "qa_final": {"passed": False, "blocking_reasons": ["l2_qa_not_passed"], "release_blockers": ["l2_qa_not_passed"]},
            }
        }
        status, body = post_qa()
        self.assertEqual(status, 422, body)
        self.assertEqual(body["integration_action"]["status"], "FAILED")

        runtime.apply_command.return_value = {
            "integration_action": {
                "action": "run_qa_final",
                "status": "PASSED",
                "qa_final": {"passed": True, "blocking_reasons": [], "release_blockers": []},
            }
        }
        status, body = post_qa()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["integration_action"]["status"], "PASSED")
