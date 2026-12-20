import hashlib
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane.service import artifact_bytes, artifact_file, stable_json_sha256
from execution_plane.total_merger import TotalMerger
from tests.test_scenario_prompt_injection import FIXTURE, PROJECT, _runtime, _item


class TestSysInputRepack(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runtime = _runtime(tmp.name)
        self.service = runtime.service
        self.session = runtime.load_handoff(FIXTURE, engine_plugin_id="godot4-2d", selection_source="test")
        self.bundle = runtime._bundles[PROJECT]
        self.task = self.session.tasks["SYS-002"]
        req = next(r for r in self.bundle.system_requirements.stage_deliverables
                   if r.req_id == self.task.req_id)
        req.inputs = ["IN_PRESS", "se_drive"]
        self.path = "game/src/systems/sys-002/sys-002_system.json"
        raw = b'{"inputs":["IN_IN_PRESS_2"],"other":1}'
        sha = hashlib.sha256(raw).hexdigest()
        self.old = dict(version=1, files=[artifact_file(self.path, sha, raw)],
                        sha256=stable_json_sha256({self.path: sha}), checks=[], bindings=[])

    def assert_corrected(self, artifact):
        raw = artifact_bytes(artifact["files"][0])
        self.assertEqual(json.loads(raw), {"inputs": ["IN_PRESS", "se_drive"], "other": 1})
        sha = hashlib.sha256(raw).hexdigest()
        self.assertEqual(artifact["files"][0]["sha256"], sha)
        self.assertEqual(artifact["sha256"], stable_json_sha256({self.path: sha}))
        self.assertIn(b"IN_IN_PRESS_2", artifact_bytes(self.old["files"][0]))

    def test_repack_before_candidate_review(self):
        item = _item(self.task, "system", self.task.writable_paths)
        item.update(state="APPROVED", versions=[self.old], state_revision=1)
        group = dict(items={"SYS-002": item}, candidate=None, delivery=None, state_revision=1,
                     baseline={}, manifest={})
        with patch.object(self.service, "_restore_deterministic_checks", return_value=[]) as checks, \
                patch.object(self.service, "_capacity", return_value={"budget": {}}):
            result = self.service._group_action(None, None, {}, group, self.session, self.bundle,
                "candidate", {"expected_revision": 1}, prepare_e8=False, checked_e8=None, roster={})
        self.assert_corrected(item["versions"][1])
        self.assertEqual(checks.call_args.args[4], item["versions"][1]["files"])
        self.assertEqual(result["prepared_ai"]["package"]["items"]["SYS-002"]["sha256"],
                         item["versions"][1]["sha256"])

    def test_candidate_rechecks_normalized_inputs_with_stale_session(self):
        req = next(r for r in self.bundle.system_requirements.stage_deliverables
                   if r.req_id == self.task.req_id)
        req.inputs = ["IN_PRESS", "IN_RELEASE", "se_drive"]
        legacy = ["IN_IN_PRESS_2", "IN_IN_RELEASE_2", "IN_SE_DRIVE_2"]
        template = self.session.state_events.inputs[0]
        self.session.state_events.inputs = [
            template.model_copy(update=dict(req_id=self.task.req_id, id=old, source_text=new))
            for old, new in zip(legacy, req.inputs)]
        self._check_candidate_migration(req, legacy)

    def test_candidate_after_handoff_contract_rebuild(self):
        from se_contracts.contracts_builder import build_state_events_contract

        first, req = self.bundle.system_requirements.stage_deliverables[:2]
        self.assertEqual(req.req_id, self.task.req_id)
        first.inputs = req.inputs = ["IN_PRESS", "IN_RELEASE", "se_drive"]
        self.session.state_events, _ = build_state_events_contract(self.bundle)
        legacy = ["IN_IN_PRESS_2", "IN_IN_RELEASE_2", "IN_SE_DRIVE_2"]
        self.assertTrue(set(legacy).isdisjoint(a.id for a in self.session.state_events.inputs))
        self._check_candidate_migration(req, legacy, already_repacked=True)

    def _check_candidate_migration(self, req, legacy, already_repacked=False):
        raw = json.dumps(dict(inputs=req.inputs if already_repacked else legacy, transitions=[
            dict(on_input=action) for action in legacy])).encode()
        sha = hashlib.sha256(raw).hexdigest()
        self.old.update(files=[artifact_file(self.path, sha, raw)],
                        sha256=stable_json_sha256({self.path: sha}))
        item = _item(self.task, "system", self.task.writable_paths)
        item.update(state="APPROVED", versions=[self.old], state_revision=1)
        group = dict(items={"SYS-002": item}, candidate=None, delivery=None, state_revision=1,
                     baseline={}, manifest={})
        # Isolate game behavior while exercising the actual restore, manifest and ID checks.
        with patch("se_contracts.level1.run_scenarios_replay_with_evidence",
                   return_value=(True, [], {"run_mode": "REAL"})) as replay, \
                patch.object(self.service, "_capacity", return_value={"budget": {}}):
            self.service._group_action(None, None, {}, group, self.session, self.bundle,
                "candidate", {"expected_revision": 1}, prepare_e8=False, checked_e8=None, roster={})
        self.assertTrue(replay.call_args.args[0])
        updated = item["versions"][1]
        doc = json.loads(artifact_bytes(updated["files"][0]))
        self.assertEqual(doc["inputs"], req.inputs)
        self.assertEqual([r["on_input"] for r in doc["transitions"]], req.inputs)
        self.assertEqual(artifact_bytes(self.old["files"][0]), raw)
        records = updated["checks"][0]["evidence"]["check_records"]
        self.assertEqual(next(r["result"] for r in records if r["check_id"] == "CONTRACT.ID.CLOSED"), "PASS")

    def test_queued_package_and_dirty_retry(self):
        row = dict(group_id="G", payload=dict(session=self.session, bundle=self.bundle,
                                             artifacts={"SYS-002": self.old}))
        merger = SimpleNamespace(blob_store=None)
        for _ in range(2):
            artifacts = TotalMerger._package_context(merger, PROJECT, "v1.0.0", row)[1]
            self.assert_corrected(artifacts["SYS-002"])
        self.old["files"][0]["text"] += " "
        artifacts = TotalMerger._package_context(merger, PROJECT, "v1.0.0", row)[1]
        self.assertEqual(artifacts["SYS-002"], self.old)

    def test_materialized_mock_before_l1(self):
        def worker(ctx, root, timeout):
            file = root / self.path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(artifact_bytes(self.old["files"][0]))
            entry = SimpleNamespace(path=self.path, sha256=self.old["files"][0]["sha256"])
            return SimpleNamespace(ok=True, manifest=SimpleNamespace(files=[entry]))

        def check(session, bundle, task, manifest, root, *args, **kwargs):
            raw = (root / self.path).read_bytes()
            self.assertEqual(json.loads(raw)["inputs"], ["IN_PRESS", "se_drive"])
            self.assertEqual(manifest.files[0].sha256, hashlib.sha256(raw).hexdigest())
            return SimpleNamespace(passed=True, manual_required=[], model_dump=lambda mode: {})

        with patch("execution_plane.service.MockWorker.run", side_effect=worker), \
                patch("execution_plane.service.run_level1_checks_guarded", side_effect=check):
            result = self.service._produce(self.session, self.bundle, {"items": {}},
                _item(self.task, "system", self.task.writable_paths), {"per_attempt_call_cap": 20})
        self.assert_corrected(result)

    def test_existing_candidate_before_submit_and_merge(self):
        group = {"items": {"SYS-002": {"versions": [self.old]}}}
        first = self.service._total_artifacts(group, self.session, self.bundle)
        self.assert_corrected(first["SYS-002"])
        group["items"]["SYS-002"]["versions"].append(first["SYS-002"])
        self.assertEqual(first, self.service._total_artifacts(group, self.session, self.bundle))
