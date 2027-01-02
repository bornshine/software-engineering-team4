from __future__ import annotations

import hashlib
import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple

import yaml

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationError, Step0FormInput
from deliberation.server import DeliberationHTTPServer
from deliberation.step5_handoff import freeze_handoff_bundle
from deliberation.state_store import DeliberationStateStore
from orchestrator.contract_validator import validate_handoff_bundle
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.state_store import StateStore
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.contract_validator import (
    REQUIRED_HANDOFF_FILES,
    validate_handoff_for_execution,
)
from se_contracts.handoff import (
    compute_canonical_sha256,
    compute_file_sha256,
    load_handoff_bundle,
)
from se_contracts.schemas import (
    Manifest,
    ManifestFileEntry,
    OrchestratorError,
    SessionState,
    validate_safe_identifier,
)
from se_contracts.state_owner import force_rmtree

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _rehash_manifest(handoff_dir: Path) -> Dict[str, Any]:
    mpath = handoff_dir / "manifest.json"
    mdata = json.loads(mpath.read_text(encoding="utf-8"))
    entries = []
    for item in mdata["files"]:
        item["sha256"] = compute_file_sha256(handoff_dir / item["path"])
        entries.append(ManifestFileEntry.model_validate(item))
    mdata["canonical_sha256"] = compute_canonical_sha256(entries)
    mpath.write_text(json.dumps(mdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return mdata


def _recompute_canonical(handoff_dir: Path) -> None:
    mpath = handoff_dir / "manifest.json"
    mdata = json.loads(mpath.read_text(encoding="utf-8"))
    entries = [ManifestFileEntry.model_validate(item) for item in mdata["files"]]
    mdata["canonical_sha256"] = compute_canonical_sha256(entries)
    mpath.write_text(json.dumps(mdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _copy_fixture(tmp: Path, name: str = "handoff") -> Path:
    dst = tmp / name
    shutil.copytree(FIXTURE_V1, dst)
    return dst


def _make_orch_engine(tmp: Path) -> OrchestratorEngine:
    cfg = {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
    }
    return OrchestratorEngine(
        cfg,
        base_dir=REPO_ROOT,
        force_mock=True,
        channel=InMemoryExecutionChannel(blob_root=tmp / "blobs"),
    )


def _make_delib_engine(tmp: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp / ".deliberation")
    cfg["memory_root"] = str(tmp / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _run_to_frozen_v1(eng: DeliberationEngine, project_id: str = "xiyou-nverguo") -> Tuple[Any, Path, str]:
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            input_mode="form",
            seed_idea="西游记·女儿国：误饮子母河水的七日朝堂问心局，在冷静国主与保守太师间借礼法破局",
            negatives=["禁写实3D重资产", "禁低俗猎奇笑料"],
            scope_tier="indie_stylized_2d",
            lead_pillars=["narrative", "gameplay"],
            ideation_mode="diverge",
        )
    )
    for _ in range(2):
        ps = sess.pillar_states[sess.active_pillar_index]
        greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
        sess, res = eng.step1_check_fusion(
            project_id,
            main_card_id=greens[0].card_id,
            sub_card_ids=[greens[1].card_id],
        )
        assert res.overall == "COMPATIBLE"
        sess = eng.step1_confirm_pillar(project_id)
    for p in list(sess.step2.pile_a_proposals):
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action="ACCEPT")
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
    sess = eng.step2_merge_and_verify(project_id)
    sess = eng.step3_run_tree_fill(project_id)
    sess, report = eng.step4_run_audit(project_id)
    assert report.passed
    sess, out_dir, sha = eng.step5_freeze_handoff(project_id, approved_by="human_director", note="first freeze")
    return sess, out_dir, sha


class TestSup05HandoffIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="handoff_integrity_sup05_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def test_required_file_unlisted_from_manifest_rejected_by_l2(self) -> None:
        hd = _copy_fixture(self._tmp)
        mpath = hd / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["files"] = [f for f in m["files"] if f["path"] != "MASTER_GDD.md"]
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        _recompute_canonical(hd)
        (hd / "MASTER_GDD.md").write_text(
            (hd / "MASTER_GDD.md").read_text(encoding="utf-8") + "\n# INJECTED UNLISTED CONTENT\n",
            encoding="utf-8",
        )

        with self.assertRaises(OrchestratorError) as ctx:
            load_handoff_bundle(hd)
        self.assertEqual(ctx.exception.code, "ERR_REQUIRED_FILE_UNLISTED")

        eng = _make_orch_engine(self._tmp)
        with self.assertRaises(OrchestratorError) as ctx2:
            eng.load_project(hd)
        self.assertEqual(ctx2.exception.code, "ERR_REQUIRED_FILE_UNLISTED")
        self.assertFalse((self._tmp / "state" / "xiyou-nverguo").exists())

    def test_tampered_listed_file_rejected_at_load_and_l3_validator(self) -> None:
        hd = _copy_fixture(self._tmp)
        gdd = hd / "MASTER_GDD.md"
        gdd.write_text(gdd.read_text(encoding="utf-8") + "\nTAMPERED\n", encoding="utf-8")

        with self.assertRaises(OrchestratorError) as ctx:
            load_handoff_bundle(hd)
        self.assertEqual(ctx.exception.code, "ERR_FILE_HASH_MISMATCH")
        # L3 复用入口同样拒绝篡改包
        with self.assertRaises(OrchestratorError) as ctx2:
            validate_handoff_for_execution(hd, auxiliary_mode="compat")
        self.assertEqual(ctx2.exception.code, "ERR_FILE_HASH_MISMATCH")

    def test_canonical_tamper_rejected(self) -> None:
        hd = _copy_fixture(self._tmp)
        mpath = hd / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["canonical_sha256"] = "0" * 64
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        with self.assertRaises(OrchestratorError) as ctx:
            load_handoff_bundle(hd)
        self.assertEqual(ctx.exception.code, "ERR_CANONICAL_HASH_MISMATCH")

    def test_unlisted_suspicious_file_and_duplicate_manifest_rejected(self) -> None:
        hd = _copy_fixture(self._tmp)
        (hd / "requirements" / "injected.yaml").write_text("evil: true\n", encoding="utf-8")
        with self.assertRaises(OrchestratorError) as ctx:
            load_handoff_bundle(hd)
        self.assertEqual(ctx.exception.code, "ERR_UNLISTED_HANDOFF_FILE")

        hd2 = _copy_fixture(self._tmp, "handoff_dup")
        mpath = hd2 / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["files"].append(dict(m["files"][0]))
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        with self.assertRaises(OrchestratorError) as ctx2:
            load_handoff_bundle(hd2)
        self.assertEqual(ctx2.exception.code, "ERR_MANIFEST_DUPLICATE_ENTRY")

    def test_compat_does_not_load_unlisted_adr_but_loads_listed_adr(self) -> None:
        # 夹具中 ADR-001.yaml / references 未列入 manifest：compat 仅记录审计，不进入业务模型
        bundle = load_handoff_bundle(FIXTURE_V1, auxiliary_mode="compat")
        self.assertEqual(bundle.adr_records, [])
        self.assertEqual(bundle.reference_images, [])
        adr_aux = [a for a in bundle.auxiliary_files if a.kind == "adr"]
        self.assertTrue(adr_aux and all(not a.listed_in_manifest for a in adr_aux))

        # 把 ADR 与参考图正式列入 manifest 后，compat 正常加载且 strict 校验零告警
        hd = _copy_fixture(self._tmp)
        mpath = hd / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        for rel, role in (
            ("memory/adr/ADR-001.yaml", "adr"),
            ("references/style_ref_01.png", "reference_image"),
        ):
            m["files"].append(
                {
                    "path": rel,
                    "role": role,
                    "sha256": compute_file_sha256(hd / rel),
                    "item_count": 1,
                }
            )
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        _rehash_manifest(hd)

        bundle2 = load_handoff_bundle(hd, auxiliary_mode="compat")
        self.assertEqual([a.adr_id for a in bundle2.adr_records], ["ADR-001"])
        self.assertEqual(bundle2.reference_images, ["references/style_ref_01.png"])

        validation = validate_handoff_bundle(bundle2, auxiliary_mode="strict")
        self.assertTrue(validation.passed)
        self.assertEqual(validation.warnings, [])
        # L3 可复用统一校验入口（strict 通过）
        l3_bundle = validate_handoff_for_execution(hd, auxiliary_mode="strict")
        self.assertEqual([a.adr_id for a in l3_bundle.adr_records], ["ADR-001"])

    def test_strict_rejects_unlisted_auxiliary_and_execution_rejects_unsigned(self) -> None:
        bundle = load_handoff_bundle(FIXTURE_V1, auxiliary_mode="compat")
        with self.assertRaises(OrchestratorError) as ctx:
            validate_handoff_bundle(bundle, auxiliary_mode="strict")
        self.assertEqual(ctx.exception.code, "ERR_UNHASHED_AUXILIARY_FILE")

        hd = _copy_fixture(self._tmp)
        mpath = hd / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["approval_signature"]["status"] = "PENDING"
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        with self.assertRaises(OrchestratorError) as ctx2:
            validate_handoff_for_execution(hd, auxiliary_mode="compat")
        self.assertEqual(ctx2.exception.code, "ERR_HANDOFF_NOT_APPROVED")


class TestSup06PathTraversal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="handoff_integrity_sup06_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def test_schema_identifier_rejects_traversal_characters(self) -> None:
        for bad in ("../escaped", "a/b", "a\\b", "C:foo", "a..b", "a\x00b", "", ".hidden", "a b"):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                validate_safe_identifier(bad)
        for ok in ("xiyou-nverguo", "proj-cc59fe", "v1.0.0", "SYS-001", "GDD-M01"):
            self.assertEqual(validate_safe_identifier(ok), ok)

        m = json.loads((FIXTURE_V1 / "manifest.json").read_text(encoding="utf-8"))
        m["project_id"] = "../escaped-current"
        with self.assertRaises(Exception):
            Manifest.model_validate(m)

    def test_manifest_project_id_and_spec_version_traversal_rejected(self) -> None:
        for field, value in (("project_id", "../escaped-current"), ("spec_version", "..\\escaped")):
            hd = _copy_fixture(self._tmp, f"handoff_{field}")
            mpath = hd / "manifest.json"
            m = json.loads(mpath.read_text(encoding="utf-8"))
            m[field] = value
            mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(OrchestratorError) as ctx:
                load_handoff_bundle(hd)
            self.assertEqual(ctx.exception.code, "ERR_SCHEMA_INVALID")

        hd = _copy_fixture(self._tmp, "handoff_engine")
        mpath = hd / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["project_id"] = "../escaped-current"
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        eng = _make_orch_engine(self._tmp)
        with self.assertRaises(OrchestratorError) as ctx2:
            eng.load_project(hd)
        self.assertEqual(ctx2.exception.code, "ERR_SCHEMA_INVALID")
        self.assertFalse((self._tmp / "escaped-current").exists())
        self.assertFalse((self._tmp / "state" / "escaped-current").exists())

    def test_req_id_gdd_ref_and_manifest_path_traversal_rejected(self) -> None:
        for field, value in (("req_id", "../evil"), ("linked_gdd_ref", "../evil")):
            hd = _copy_fixture(self._tmp, f"handoff_{field}")
            req_path = hd / "requirements" / "system_requirements.yaml"
            data = yaml.safe_load(req_path.read_text(encoding="utf-8"))
            data["stage_deliverables"][0][field] = value
            req_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
            _rehash_manifest(hd)
            with self.assertRaises(OrchestratorError) as ctx:
                load_handoff_bundle(hd)
            self.assertEqual(ctx.exception.code, "ERR_SCHEMA_INVALID")

        hd = _copy_fixture(self._tmp, "handoff_path")
        mpath = hd / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["files"][0]["path"] = "../MASTER_GDD.md"
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        with self.assertRaises(OrchestratorError) as ctx2:
            load_handoff_bundle(hd)
        self.assertEqual(ctx2.exception.code, "ERR_SCHEMA_INVALID")

    def test_workspace_manager_containment(self) -> None:
        store = StateStore(self._tmp / "state")
        wm = WorkspaceManager(self._tmp / "workspace", self._tmp / "state", store.write_evidence_log)
        self.assertEqual(wm.main_workspace("proj-ok"), (self._tmp / "workspace").resolve() / "proj-ok")
        for bad in ("../escape", "..\\escape", "a/b", "C:foo", "a..b"):
            with self.assertRaises(OrchestratorError) as ctx:
                wm.main_workspace(bad)
            self.assertEqual(ctx.exception.code, "ERR_PATH_TRAVERSAL")
            with self.assertRaises(OrchestratorError) as ctx2:
                wm.verification_root(bad)
            self.assertEqual(ctx2.exception.code, "ERR_PATH_TRAVERSAL")

        with self.assertRaises(OrchestratorError) as ctx3:
            wm.sync_scenarios_to_main("proj-ok", "../evil", self._tmp)
        self.assertEqual(ctx3.exception.code, "ERR_PATH_TRAVERSAL")

        session = SessionState(
            project_id="proj-ok",
            spec_version="v1.0.0",
            canonical_sha256="0" * 64,
            scope_tier="micro_2d",
            handoff_dir=str(self._tmp),
        )
        with self.assertRaises(OrchestratorError) as ctx4:
            wm.archive_deprecated_task(session, "SYS-001", ["../escape"], "v1.0.0")
        self.assertEqual(ctx4.exception.code, "ERR_PATH_TRAVERSAL")
        with self.assertRaises(OrchestratorError) as ctx5:
            wm.archive_deprecated_task(session, "SYS-001", ["game/src/x"], "../v2")
        self.assertEqual(ctx5.exception.code, "ERR_PATH_TRAVERSAL")
        with self.assertRaises(OrchestratorError) as ctx6:
            wm.write_deterministic_module_binding(session, "../evil")
        self.assertEqual(ctx6.exception.code, "ERR_PATH_TRAVERSAL")

    def test_deliberation_http_rejects_encoded_backslash_and_dotdot_paths(self) -> None:
        srv = DeliberationHTTPServer(("127.0.0.1", 0), object(), REPO_ROOT / "deliberation_frontend")  # type: ignore[arg-type]
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            bad_requests = [
                ("GET", "/api/projects/..%5C..%5Csoftware-engineering%5C.deliberation%5Cproj-cc59fe", None),
                ("GET", "/api/projects/..%2F..%2Fetc", None),
                ("GET", "/api/projects/C:%5Cwindows", None),
                ("GET", "/api/projects/%2e%2e", None),
                ("POST", "/api/projects/..%5C..%5Csoftware-engineering%5C.deliberation%5Cproj-cc59fe/step5/freeze", b"{}"),
            ]
            for method, path, body in bad_requests:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                conn.close()
                self.assertEqual(resp.status, 400, f"{method} {path} -> {resp.status} {raw[:120]}")
                self.assertIn(json.loads(raw)["error_code"], ("ERR_INVALID_PATH", "ERR_INVALID_PROJECT_ID"))

            # 正常静态路径仍可访问，确认校验不误伤合法请求
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/index.html")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)

    def test_step5_freeze_rejects_traversal_identifiers(self) -> None:
        eng = _make_delib_engine(self._tmp)
        sess, out_dir, _ = _run_to_frozen_v1(eng)
        bad_proj = sess.model_copy(update={"project_id": "../escaped-proj"})
        store = DeliberationStateStore(self._tmp / ".deliberation", self._tmp / ".deliberation" / "memory")
        new_root = self._tmp / "new_handoff"
        with self.assertRaises(DeliberationError) as ctx:
            freeze_handoff_bundle(bad_proj, handoff_root=new_root, store=store, note="bad")
        self.assertEqual(ctx.exception.code, "ERR_STEP5_INVALID_PATH")
        self.assertFalse((self._tmp / "escaped-proj").exists())

        bad_ver = sess.model_copy(update={"spec_version": "..\\escaped-ver"})
        with self.assertRaises(DeliberationError) as ctx2:
            freeze_handoff_bundle(bad_ver, handoff_root=new_root, store=store, note="bad")
        self.assertEqual(ctx2.exception.code, "ERR_STEP5_INVALID_PATH")
        self.assertFalse((self._tmp / "escaped-ver").exists())


class TestSup07RefreezeAndStaleAdr(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="handoff_integrity_sup07_"))
        self.eng = _make_delib_engine(self._tmp)
        self.sess, self.out_dir, self.sha1 = _run_to_frozen_v1(self.eng)
        self.store = self.eng.store

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _manifest(self, directory: Path) -> Dict[str, Any]:
        return json.loads((directory / "manifest.json").read_text(encoding="utf-8"))

    def test_refreeze_same_version_rejected_and_manifest_preserved(self) -> None:
        m1 = self._manifest(self.out_dir)
        self.assertEqual(m1["approval_signature"]["approved_by"], "human_director")
        self.assertEqual(m1["approval_signature"]["note"], "first freeze")
        self.assertEqual(m1["canonical_sha256"], self.sha1)

        stale = self.out_dir / "memory" / "adr" / "ADR-999.yaml"
        stale.write_text(
            "schema_version: adr/v1\nadr_id: ADR-999\ncreated_at: '2026-12-17T00:00:00Z'\nstatus: ACCEPTED\n"
            "trigger: stale\ncontext: stale\ndecision: stale\nrationale: stale\nimpacted_refs: []\n",
            encoding="utf-8",
        )

        with self.assertRaises(DeliberationError) as ctx:
            freeze_handoff_bundle(
                self.sess,
                handoff_root=self._tmp / "handoff",
                store=self.store,
                approved_by="ai_monitor",
                note="overwritten by non-human",
            )
        self.assertEqual(ctx.exception.code, "ERR_HANDOFF_VERSION_FROZEN")

        m2 = self._manifest(self.out_dir)
        self.assertEqual(m2["approval_signature"]["approved_by"], "human_director")
        self.assertEqual(m2["approval_signature"]["note"], "first freeze")
        self.assertEqual(m2["canonical_sha256"], self.sha1)
        self.assertFalse(any(f["path"].endswith("ADR-999.yaml") for f in m2["files"]))

        # 陈旧未列 ADR 不会被 L2 compat 加载进业务模型
        bundle = load_handoff_bundle(self.out_dir, auxiliary_mode="compat")
        self.assertNotIn("ADR-999", [a.adr_id for a in bundle.adr_records])
        aux_999 = [a for a in bundle.auxiliary_files if a.path.endswith("ADR-999.yaml")]
        self.assertTrue(aux_999 and not aux_999[0].listed_in_manifest)

    def test_force_refreeze_preserves_old_bundle_and_ignores_stale_adr(self) -> None:
        m1 = self._manifest(self.out_dir)
        stale = self.out_dir / "memory" / "adr" / "ADR-999.yaml"
        stale.write_text(
            "schema_version: adr/v1\nadr_id: ADR-999\ncreated_at: '2026-12-17T00:00:00Z'\nstatus: ACCEPTED\n"
            "trigger: stale\ncontext: stale\ndecision: stale\nrationale: stale\nimpacted_refs: []\n",
            encoding="utf-8",
        )

        out2, sha2 = freeze_handoff_bundle(
            self.sess,
            handoff_root=self._tmp / "handoff",
            store=self.store,
            approved_by="human_director",
            note="force resign",
            force=True,
        )
        self.assertEqual(out2, self.out_dir)
        m2 = self._manifest(out2)
        self.assertIn("FORCE", m2["approval_signature"]["note"])
        self.assertFalse(any(f["path"].endswith("ADR-999.yaml") for f in m2["files"]))
        self.assertFalse((out2 / "memory" / "adr" / "ADR-999.yaml").exists())

        # 旧冻结包被保留在 superseded 备份目录，签字/哈希保持原样
        backups = sorted(out2.parent.glob("v1.0.0.superseded-*"))
        self.assertEqual(len(backups), 1)
        old_manifest = self._manifest(backups[0])
        self.assertEqual(old_manifest["approval_signature"]["note"], "first freeze")
        self.assertEqual(old_manifest["canonical_sha256"], self.sha1)
        self.assertEqual(old_manifest["approval_signature"]["approved_by"], "human_director")
        self.assertTrue(backups[0].joinpath("memory", "adr", "ADR-999.yaml").exists())

        # 新包仅包含本版本 session.adr_entries，不吸收陈旧 ADR
        bundle = load_handoff_bundle(out2, auxiliary_mode="compat")
        loaded_ids = [a.adr_id for a in bundle.adr_records]
        self.assertNotIn("ADR-999", loaded_ids)
        self.assertEqual(loaded_ids, [a.adr_id for a in self.sess.adr_entries])
        validation = validate_handoff_bundle(bundle, auxiliary_mode="strict")
        self.assertTrue(validation.passed)
        self.assertEqual(validation.warnings, [])
        # 重签只变更签字信息，受管文件内容一致时 canonical sha 保持确定性
        self.assertEqual(sha2, self.sha1)


if __name__ == "__main__":
    unittest.main()
