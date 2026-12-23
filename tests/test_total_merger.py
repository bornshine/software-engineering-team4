"""总任务合流器独立测试（方案 §9 八类，bornshinenew）。

独立测试者 E 主笔：不参与实现，按冻结契约 ``se_contracts/integration.py``
与协调员补充接口写。B/C/D 并行实现中，本文件用守卫式 import：

- B（``execution_plane.total_merger.TotalMerger``）未集成 -> 直调类 skip；
- C（``ExecutionService(integration_owner=..., total_merger=...)``）未集成
  -> service 全链类 skip；
- D（engine ``integration_owner`` 开关）未集成 -> 旧路径类 skip；
- 架构守卫 / 契约形状类现在即可真跑。

集成后 skip 自动转真跑；断言不写假绿：mock 证据必须如实标注
``verification_mode=mock`` / ``release_eligible=False``，坏包必须 REJECTED
且总工程 head 不动，重复提交只合流一次。

接口假设（协调员集成时对齐，见报告）：
- B ``submit_package`` 除协议五参外接受持久化载荷 kwargs
  ``group_entry/artifacts/session/bundle/plan_groups``（session/bundle 为
  对象；若 B 要 dict，本文件适配层自动重试序列化形态）；
- D 的 owner 注入走 engine config 字典键 ``integration_owner``
  （同时写顶层与 ``execution_integration.integration_owner`` 两处）；
- C 的 runtime config 同样认 ``integration_owner``，且 remote spool
  execution 角色在 owner=execution 时可本地 dispatch/produce/receive
  （总合流在本地，不再走远程角色分工）。
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
M01_CORE = "TG-GDD-M01-CORE"
M01_MEDIA = "TG-GDD-M01-MEDIA"
M02_CORE = "TG-GDD-M02-CORE"
M02_MEDIA = "TG-GDD-M02-MEDIA"


# ---------------------------------------------------------------------------
# 通用归一化 / 适配层（DTO、dict、普通对象一律可读）
# ---------------------------------------------------------------------------

def _as_dict(obj):
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if hasattr(obj, "__dict__"):
        return dict(vars(obj))
    return {"value": obj}


def _get(obj, key, default=None):
    data = _as_dict(obj)
    if key in data:
        return data[key]
    return getattr(obj, key, default)


def _status(obj) -> str:
    raw = _get(obj, "status")
    return str(getattr(raw, "value", raw) or "")


def _call_filtered(fn, candidates: dict):
    """只传目标签名认得的参数；带 **kwargs 时只传候选全集（调用方已裁剪）。"""
    params = inspect.signature(fn).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**candidates)
    return fn(**{k: v for k, v in candidates.items() if k in params})


def _error_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", "") or "")


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {out.stderr}")
    return out.stdout.strip()


# ---------------------------------------------------------------------------
# 守卫：缺件 skip 并写明缺什么，集成后自动真跑
# ---------------------------------------------------------------------------

def require_total_merger(test: unittest.TestCase):
    try:
        from execution_plane.total_merger import TotalMerger
    except Exception as exc:  # noqa: BLE001 - 缺件说明要原样报给协调员
        test.skipTest(f"B 未集成：execution_plane.total_merger.TotalMerger 不可导入（{exc}）")
    return TotalMerger


def require_service_integration(test: unittest.TestCase):
    from execution_plane.service import ExecutionService

    params = inspect.signature(ExecutionService.__init__).parameters
    if "integration_owner" not in params and "total_merger" not in params:
        test.skipTest(
            "C 未集成：ExecutionService.__init__ 尚无 integration_owner/total_merger 参数"
        )
    require_total_merger(test)


def require_engine_owner(test: unittest.TestCase):
    engine_src = (ROOT / "orchestrator" / "engine.py").read_text(encoding="utf-8")
    if "integration_owner" not in engine_src:
        test.skipTest("D 未集成：orchestrator/engine.py 尚无 integration_owner 开关")


# ---------------------------------------------------------------------------
# mock 包工厂：session/bundle/plan 来自真实 handoff + v2 模板，
# artifacts 来自真实 MockWorker（与 test_mock_e2e_flow 同搭法）
# ---------------------------------------------------------------------------

class PackageFactory:
    def __init__(self, tmp: Path):
        from execution_plane.config import load_templates
        from execution_plane.plan import build_execution_plan
        from execution_plane.server import StandaloneExecutionRuntime

        self.tmp = tmp
        rt = StandaloneExecutionRuntime(
            {"state_root": str(tmp / "factory_state"),
             "execution_templates": [str(V2_TPL)]},
            base_dir=ROOT, force_mock=True,
        )
        self.session = rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")
        self.bundle = rt._bundles[PROJECT]
        template = load_templates([str(V2_TPL)], ROOT)[(PROJECT, SPEC)]
        self.plan = build_execution_plan(self.session, self.bundle, template=template)
        self.plan_groups = self.plan["groups"]
        self._artifact_cache: dict[str, dict] = {}

    def _mock_artifact(self, tid: str) -> dict:
        if tid in self._artifact_cache:
            return copy.deepcopy(self._artifact_cache[tid])
        from execution_plane.artifacts import artifact_file
        from execution_plane.mock_producer import MockWorker
        from se_contracts.context import pack_task_context
        from se_contracts.hashing import (
            canonical_file_bytes, compute_file_sha256, stable_json_sha256,
        )

        ctx = pack_task_context(self.session, self.bundle, self.session.tasks[tid])
        ctx["attempt"] = 1
        ctx["injected_faults"] = []
        with tempfile.TemporaryDirectory(prefix="total-merger-pkg-") as work:
            root = Path(work)
            res = MockWorker(self.session.tasks[tid].role).run(ctx, root, 30)
            assert res.ok and res.manifest is not None, f"MockWorker failed {tid}: {res.error_message}"
            files, fmap = [], {}
            for af in res.manifest.files:
                raw = canonical_file_bytes(root / af.path)
                sha = compute_file_sha256(root / af.path)
                files.append(artifact_file(af.path, sha, raw))
                fmap[af.path] = sha
        artifact = {
            "artifact_id": tid, "version": 1,
            "sha256": stable_json_sha256(fmap), "files": files,
            "bindings": [], "checks": [{"check_id": "L3.ITEM.L1", "result": "PASS"}],
            "producer": "deterministic_mock", "worker_mode": "mock",
            "verification_mode": "mock",
        }
        self._artifact_cache[tid] = artifact
        return copy.deepcopy(artifact)

    def build(self, group_id: str, *, mutate=None, version: int = 1) -> dict:
        """组装一个可提交总合流器的包；mutate(artifacts) 可篡改后重算摘要。"""
        from se_contracts.hashing import stable_json_sha256

        entry = self.plan_groups[group_id]
        artifacts: dict[str, dict] = {}
        for tid in entry["task_ids"]:
            artifacts[tid] = self._mock_artifact(tid)
        for tid, policy in (entry.get("item_policies") or {}).items():
            if str((policy or {}).get("landing") or "none").lower() == "required":
                landing_tid = f"SYS-LND-{tid}"
                rel = f"game/data/landings/{tid.lower()}/landing.json"
                raw = json.dumps({tid: 1}, sort_keys=True).encode("utf-8")
                sha = hashlib.sha256(raw).hexdigest()
                from execution_plane.artifacts import artifact_file

                artifacts[landing_tid] = {
                    "artifact_id": landing_tid, "version": 1,
                    "sha256": stable_json_sha256({rel: sha}),
                    "files": [artifact_file(rel, sha, raw)],
                    "bindings": [{"source_task_id": tid, "artifact_id": landing_tid}],
                    "checks": [{"check_id": "L3.LANDING", "result": "PASS"}],
                    "producer": "deterministic_mock", "worker_mode": "mock",
                    "verification_mode": "mock",
                }
        if mutate is not None:
            mutate(artifacts)
        items_index = {}
        for tid, artifact in artifacts.items():
            artifact["version"] = version
            fmap = {f["path"]: f["sha256"] for f in artifact["files"]}
            artifact["sha256"] = stable_json_sha256(fmap)
            items_index[tid] = {
                "artifact_version": version, "sha256": artifact["sha256"],
                "files": fmap, "verification_mode": "mock",
            }
        package = {
            "items": items_index, "bindings": [],
            "baseline": "total-merger-test-baseline",
            "manifest_sha256": stable_json_sha256({"items": items_index}),
        }
        package_sha = stable_json_sha256(package)
        return {
            "group_id": group_id, "group_entry": entry, "artifacts": artifacts,
            "items": items_index, "bindings": [], "baseline": package["baseline"],
            "manifest_sha256": package["manifest_sha256"],
            "package_sha256": package_sha,
            "candidate_id": f"cand-{group_id}-{package_sha[:8]}",
            "delivery_payload": {
                "group_id": group_id, "candidate_id": f"cand-{group_id}-{package_sha[:8]}",
                "package_sha256": package_sha, "items": items_index,
                "bindings": [], "baseline": package["baseline"],
                "manifest_sha256": package["manifest_sha256"], "status": "DELIVERED",
            },
        }


def _rewrite_file(artifact: dict, path_substr: str, new_text: str) -> str:
    """改一个文件内容并同步 sha（模拟合法改版/内容损坏但摘要自洽）。"""
    for entry in artifact["files"]:
        if path_substr in entry["path"]:
            raw = new_text.encode("utf-8")
            entry["text"] = new_text
            entry.pop("content_b64", None)
            entry.pop("base64", None)
            entry["bytes"] = len(raw)
            entry["sha256"] = hashlib.sha256(raw).hexdigest()
            return entry["path"]
    raise AssertionError(f"no file matching {path_substr} in {artifact['artifact_id']}")


# ---------------------------------------------------------------------------
# 直调 TotalMerger 的适配层
# ---------------------------------------------------------------------------

class MergerDriver:
    def __init__(self, test: unittest.TestCase, state_root: Path, factory: PackageFactory,
                 **merger_kwargs):
        TotalMerger = require_total_merger(test)
        self.test = test
        self.state_root = state_root
        self.factory = factory
        self.merger = _call_filtered(
            TotalMerger, {"state_root": state_root, **merger_kwargs}
        ) if merger_kwargs else TotalMerger(state_root)

    def submit(self, pkg: dict):
        base = {
            "project_id": PROJECT, "spec_version": SPEC,
            "group_id": pkg["group_id"], "package_sha256": pkg["package_sha256"],
            "candidate_id": pkg["candidate_id"], "submitted_by": "execution",
            "group_entry": pkg["group_entry"], "artifacts": pkg["artifacts"],
            "session": self.factory.session, "bundle": self.factory.bundle,
            "plan_groups": self.factory.plan_groups,
            "delivery_payload": pkg["delivery_payload"],
            "items": pkg["items"], "bindings": pkg["bindings"],
        }
        try:
            return _call_filtered(self.merger.submit_package, base)
        except (TypeError, ValueError, AttributeError):
            # B 若要求 session/bundle 为序列化 dict，换形态重试一次；
            # 两次都失败则原样抛出（接口疑点，见报告）。
            retry = dict(base)
            retry["session"] = self.factory.session.model_dump(mode="json")
            retry["bundle"] = self.factory.bundle.model_dump(mode="json")
            return _call_filtered(self.merger.submit_package, retry)

    def run_merge(self, pkg: dict):
        return _call_filtered(self.merger.run_merge, {
            "project_id": PROJECT, "spec_version": SPEC,
            "group_id": pkg["group_id"], "package_sha256": pkg["package_sha256"],
        })

    def merge(self, pkg: dict):
        self.submit(pkg)
        return self.run_merge(pkg)

    def approve_merge(self, pkg: dict):
        return _call_filtered(self.merger.approve_merge, {
            "project_id": PROJECT, "spec_version": SPEC,
            "group_id": pkg["group_id"], "package_sha256": pkg["package_sha256"],
            "approved_by": "human_director", "actor": "human_director",
            "audit_id": f"audit-{uuid4().hex[:8]}",
        })

    def snapshot(self) -> dict:
        return _as_dict(self.merger.snapshot_projection(PROJECT, SPEC))

    def head(self):
        fn = getattr(self.merger, "head_commit", None)
        if callable(fn):
            value = _call_filtered(fn, {"project_id": PROJECT, "spec_version": SPEC})
            if value:
                return str(value)
        return self.snapshot().get("head_commit")

    def repo(self) -> Path:
        fn = getattr(self.merger, "repo_path", None)
        if callable(fn):
            value = _call_filtered(fn, {"project_id": PROJECT, "spec_version": SPEC})
            if value:
                return Path(str(value))
        manifests = sorted(
            self.state_root.rglob(".se-total.json"),
            key=lambda p: len(p.parts),
        )
        self.test.assertTrue(manifests, f"总工程 .se-total.json 未找到于 {self.state_root}")
        return manifests[0].parent

    def manifest(self) -> dict:
        return json.loads((self.repo() / ".se-total.json").read_text(encoding="utf-8"))

    def counts(self) -> dict:
        return self.snapshot().get("counts") or {}


def _manifest_group_ids(manifest: dict) -> set:
    text = json.dumps(manifest, ensure_ascii=False)
    return {gid for gid in (BOOT, M01_CORE, M01_MEDIA, M02_CORE, M02_MEDIA) if gid in text}


# ---------------------------------------------------------------------------
# §9.1 主线（service 全链）+ §9.3/§9.5 的 service 面
# ---------------------------------------------------------------------------

class ServiceChainFixture(unittest.TestCase):
    """StandaloneExecutionRuntime 全链：dispatch→produce→approve→
    candidate→deliver→receive（总合流），mock roster。"""

    def setUp(self) -> None:
        require_service_integration(self)
        temp = tempfile.TemporaryDirectory(prefix="se-total-service-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state_root = self.root / "state"
        self.rt = self._new_runtime()
        self.rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")

    def _new_runtime(self, extra_config: dict | None = None):
        from execution_plane.server import StandaloneExecutionRuntime

        config = {
            "state_root": str(self.state_root),
            "execution_templates": [str(V2_TPL)],
            "integration_owner": "execution",
        }
        config.update(extra_config or {})
        return StandaloneExecutionRuntime(config, base_dir=ROOT, force_mock=True)

    def snapshot(self) -> dict:
        return self.rt.get_snapshot(PROJECT)

    def group(self, gid: str) -> dict | None:
        return self.snapshot()["groups"].get(gid)

    def plan_entry(self, gid: str) -> dict:
        return {g["group_id"]: g for g in self.snapshot()["plan"]["groups"]}[gid]

    def integration(self) -> dict:
        snap = self.snapshot()
        self.assertIn("integration", snap, "snapshot 缺 integration 投影（C）")
        return snap["integration"] or {}

    def cmd_body(self, gid: str | None = None, *, command_id: str | None = None,
                 **values) -> dict:
        body: dict = {"command_id": command_id or str(uuid4()), "spec_version": SPEC}
        if gid:
            body["group_id"] = gid
            grp = self.group(gid)
            if grp:
                body["authorization_id"] = grp["manifest"]["authorization_id"]
                body.setdefault("expected_revision", grp["state_revision"])
                if grp.get("candidate"):
                    body.setdefault("candidate_id", grp["candidate"]["candidate_id"])
                    body.setdefault("package_sha256", grp["candidate"]["package_sha256"])
                delivery = grp.get("delivery") or {}
                if delivery.get("candidate_commit"):
                    body.setdefault("integration_commit", delivery["candidate_commit"])
                    body.setdefault("integration_base", delivery.get("integration_base"))
        body.update(values)
        return body

    def cmd(self, action: str, gid: str | None = None, *, command_id: str | None = None,
            **values) -> dict:
        return self.rt.apply_command(
            PROJECT, action, self.cmd_body(gid, command_id=command_id, **values))

    def produce_all(self, gid: str) -> None:
        for _ in range(40):
            items = self.group(gid)["items"]
            if all(i["state"] == "APPROVED" for i in items.values()):
                return
            progressed = False
            for tid, item in items.items():
                if item["state"] == "PENDING_GOD":
                    art = item["artifact"]
                    self.cmd("approve", gid, task_id=tid,
                             expected_revision=item["state_revision"],
                             artifact_version=art["version"], sha256=art["sha256"])
                    progressed = True
                elif item.get("can_claim"):
                    self.cmd("claim", gid, task_id=tid,
                             expected_revision=item["state_revision"])
                    item = self.group(gid)["items"][tid]
                    self.cmd("submit", gid, task_id=tid,
                             expected_revision=item["state_revision"],
                             generation=item["claim"]["generation"],
                             claim_token=item["claim"]["token"])
                    progressed = True
                if progressed:
                    break
            self.assertTrue(progressed, f"{gid} 生产停滞: "
                            f"{ {t: i['state'] for t, i in items.items()} }")
        self.fail(f"{gid} 生产未在 40 步内完成")

    def merge_group(self, gid: str) -> dict:
        """dispatch→produce→candidate→deliver→receive，断言已并入总工程。"""
        self.cmd("dispatch", gid)
        self.produce_all(gid)
        self.cmd("candidate", gid)
        self.assertIsNotNone(self.group(gid)["candidate"])
        self.cmd("deliver", gid)
        self.assertEqual(self.group(gid)["delivery"]["status"], "DELIVERED",
                         "deliver 后应为已提交总合流器（DELIVERED）")
        self.cmd("receive", gid)
        delivery = self.group(gid)["delivery"]
        if delivery["status"] == "TECH_ACCEPTED":
            # 人工批准开关打开时才允许停在这里；默认自动快进不应走到这步，
            # 但走到就按 activate 完成，不掩盖状态。
            self.cmd("activate", gid, approved_by="human_director",
                     audit_id=f"audit-{uuid4().hex[:8]}")
            delivery = self.group(gid)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE",
                         f"{gid} receive 后应已并入总工程: {delivery}")
        return delivery

    def total_repo(self) -> Path:
        manifests = sorted(self.state_root.rglob(".se-total.json"),
                           key=lambda p: len(p.parts))
        self.assertTrue(manifests, "总工程 .se-total.json 未找到")
        return manifests[0].parent


class TestIncrementalMergeMainline(ServiceChainFixture):
    """§9.1 增量合流主线：BOOTSTRAP + 两个 production 模块包。"""

    def test_bootstrap_and_two_production_groups_merge_incrementally(self):
        from execution_plane.service import dispatch_blocker

        # 前置未合流：下游被 plan blockers 挡住、不可派发
        entry = self.plan_entry(M01_CORE)
        self.assertIn(BOOT, entry.get("blockers") or [],
                      f"M01-CORE 应被 BOOTSTRAP 挡住: {entry}")
        self.assertFalse(entry.get("can_dispatch"))

        heads = []
        boot_delivery = self.merge_group(BOOT)
        heads.append(self.integration().get("head_commit"))
        self.assertTrue(heads[-1], "BOOTSTRAP 合流后 integration.head_commit 应非空")
        self.assertEqual(boot_delivery.get("verification_mode"), "mock",
                         "mock 合流回执必须如实标注 verification_mode=mock")

        # 下游解锁：plan blockers 清空 + dispatch_blocker 放行（TECH-001 门槛
        # 必须由总合流结果满足，而不是靠编排层回写 session）
        entry = self.plan_entry(M01_CORE)
        self.assertNotIn(BOOT, entry.get("blockers") or [])
        self.assertTrue(entry.get("can_dispatch"), f"BOOT 合流后 M01-CORE 应可派发: {entry}")
        session = self.rt._sessions[PROJECT]
        self.assertIsNone(dispatch_blocker(session),
                          "BOOTSTRAP 并入总工程后 dispatch_blocker 应放行")

        self.merge_group(M01_CORE)
        heads.append(self.integration().get("head_commit"))
        self.merge_group(M02_CORE)
        heads.append(self.integration().get("head_commit"))

        self.assertEqual(len(set(heads)), 3, f"总工程 head 应逐包前进: {heads}")
        counts = self.integration().get("counts") or {}
        self.assertEqual(counts.get("merged"), 3, f"counts.merged 应为 3: {counts}")

        repo = self.total_repo()
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), heads[-1],
                         "integration.head_commit 应与总工程 main HEAD 一致")
        manifest = json.loads((repo / ".se-total.json").read_text(encoding="utf-8"))
        self.assertTrue({BOOT, M01_CORE, M02_CORE} <= _manifest_group_ids(manifest),
                        f".se-total.json 清单应含三包: {manifest}")
        for module in ("gdd-m01", "gdd-m02"):
            binding = repo / "game" / "src" / "modules" / module / "module_binding.json"
            self.assertTrue(binding.is_file(), f"module_binding 缺失: {binding}")
        generated_text = ""
        for path in sorted((repo / "game" / "src" / "generated").glob("*.json")):
            generated_text += path.read_text(encoding="utf-8")
        self.assertIn("GDD-M01", generated_text, "generated 索引应含 M01 模块")
        self.assertIn("GDD-M02", generated_text, "generated 索引应含 M02 模块")
        self.assertTrue((repo / "game" / "tools" / "scenario_replay.mjs").is_file(),
                        "BOOTSTRAP 应注入权威回放 harness")

        # screen 精简投影：有 integration 摘要、无路径/回执全文
        screen = self.rt.get_screen(PROJECT)
        self.assertIn("integration", screen, "screen_snapshot 缺 integration 精简投影（C）")
        screen_text = json.dumps(screen["integration"], ensure_ascii=False)
        self.assertNotIn("repo_path", screen_text, "大屏投影不得露总工程路径")
        self.assertNotIn(str(repo), screen_text, "大屏投影不得露总工程路径")


class TestServiceFailureAdjudication(ServiceChainFixture):
    """§9.2 service 面：坏包退回、head 不动、判责落到正确 item。"""

    def test_tampered_artifact_rejected_and_adjudicated_to_item(self):
        self.merge_group(BOOT)
        head_before = self.integration().get("head_commit")

        self.cmd("dispatch", M01_CORE)
        self.produce_all(M01_CORE)
        self.cmd("candidate", M01_CORE)
        # candidate 后篡改 SYS-001 产物正文（sha 不变，package_index 不变）：
        # deliver 持久化的载荷带坏正文，总合流哈希校验必须抓到。
        db_path = self.state_root / "execution.sqlite3"
        # sqlite3.Connection 的上下文管理器只提交/回滚，不关闭连接；Windows
        # 下未关闭的连接会持有 DB 句柄，导致 teardown 删除临时目录 WinError 32。
        with closing(sqlite3.connect(db_path)) as db:
            row = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                (PROJECT, SPEC),
            ).fetchone()
            plan = json.loads(row[0])
            item = plan["dispatched"][M01_CORE]["items"]["SYS-001"]
            version = item["versions"][-1]
            target = next(f for f in version["files"] if f["path"].endswith(".json"))
            target["text"] = '{"tampered": true}\n'
            target.pop("content_b64", None)
            db.execute(
                "UPDATE execution_plans SET state=? WHERE project_id=? AND spec_version=?",
                (json.dumps(plan, ensure_ascii=False), PROJECT, SPEC),
            )
            db.commit()
        self.cmd("deliver", M01_CORE)
        self.cmd("receive", M01_CORE)

        grp = self.group(M01_CORE)
        delivery = grp.get("delivery") or {}
        rejection = grp.get("last_total_rejection") or {}
        self.assertTrue(
            delivery.get("status") == "TECH_REJECTED"
            or rejection.get("status") == "REJECTED",
            f"坏包应被总合流器退回: delivery={delivery} rejection={rejection}")
        self.assertEqual(self.integration().get("head_commit"), head_before,
                         "坏包不得污染总工程 head")
        # 判责：自动判责（item 被打回/重开）或 pending_review 等上帝裁决，
        # 二者必居其一，且指向 SYS-001 而不是无差别全组。
        pending = grp.get("pending_review")
        sys_state = grp["items"]["SYS-001"]["state"]
        adjudicated = bool(pending) or sys_state in {
            "REJECTED_BY_GOD", "QUEUED", "WAITING_DISPOSITION", "SCREEN_REJECTED",
        }
        self.assertTrue(
            adjudicated,
            f"判责未落到 SYS-001：pending_review={pending} SYS-001 state={sys_state}",
        )
        if pending:
            self.assertIn("SYS-001", json.dumps(pending, ensure_ascii=False),
                          f"pending_review 应指向 SYS-001: {pending}")


class TestServiceIdempotencyAndCompletion(ServiceChainFixture):
    """§9.3 幂等 + §9.5 完成/终检/总验收（service command 面）。"""

    def test_repeat_deliver_receive_and_command_id_merge_once(self):
        self.merge_group(BOOT)
        head_after_boot = self.integration().get("head_commit")
        delivery_before = copy.deepcopy(self.group(BOOT)["delivery"])

        # 重复 receive（新 command_id）：返回既有状态，不重复合流
        self.cmd("receive", BOOT)
        self.assertEqual(self.integration().get("head_commit"), head_after_boot)
        self.assertEqual(self.group(BOOT)["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertEqual(
            self.group(BOOT)["delivery"].get("candidate_commit"),
            delivery_before.get("candidate_commit"),
            "重复 receive 回执 candidate_commit 不得变化",
        )
        # 重复 deliver（同包）：只合流一次、回执不变（不得抛错或改状态）
        self.cmd("deliver", BOOT)
        self.assertEqual(self.integration().get("head_commit"), head_after_boot)
        self.assertEqual((self.integration().get("counts") or {}).get("merged"), 1)

        # 重复 command_id：同一命令重放返回 replayed 且不产生新合流
        self.cmd("dispatch", M01_CORE)
        self.produce_all(M01_CORE)
        self.cmd("candidate", M01_CORE)
        self.cmd("deliver", M01_CORE)
        receive_body = self.cmd_body(M01_CORE)
        first = self.rt.apply_command(PROJECT, "receive", dict(receive_body))
        self.assertFalse(first.get("replayed"))
        head_after_core = self.integration().get("head_commit")
        self.assertNotEqual(head_after_core, head_after_boot)
        # 同 command_id 同 body 原样重放：replayed=True 且不产生新合流
        replayed = self.rt.apply_command(PROJECT, "receive", dict(receive_body))
        self.assertTrue(replayed.get("replayed"),
                        f"同 command_id 重放应标记 replayed: {replayed.get('replayed')}")
        self.assertEqual(self.integration().get("head_commit"), head_after_core)
        # 新 command_id 重复 receive 同样只合流一次
        self.cmd("receive", M01_CORE)
        self.assertEqual(self.integration().get("head_commit"), head_after_core)
        self.assertEqual((self.integration().get("counts") or {}).get("merged"), 2)

    def _switch_to_two_group_plan(self):
        tpl = self.root / "two_groups_v2.yaml"
        tpl.write_text(
            "schema_version: execution-template/v2\n"
            "project_id: xiyou-nverguo\n"
            "spec_versions: [v1.0.0, v1.1.0]\n"
            "example: true\n"
            "groups:\n"
            "  - group_id: TG-BOOTSTRAP-TECH\n"
            "    group_kind: bootstrap\n"
            "    checkpoint: TG-BOOTSTRAP-TECH-M0\n"
            "    items:\n"
            "      - {task_id: TECH-001, rigidity: AUTO}\n"
            "  - group_id: TG-GDD-M01-CORE\n"
            "    group_kind: production\n"
            "    checkpoint: TG-GDD-M01-CORE-M1\n"
            "    depends_on: [TG-BOOTSTRAP-TECH]\n"
            "    items:\n"
            "      - {task_id: SYS-001, rigidity: AUTO}\n"
            "      - {task_id: NAR-001, rigidity: RIGID, landing: required}\n",
            encoding="utf-8",
        )
        self.state_root = self.root / "state_two_groups"
        self.rt = self._new_runtime({"execution_templates": [str(tpl)]})
        self.rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")

    def test_expected_manifest_qa_final_and_accept_total(self):
        self._switch_to_two_group_plan()
        self.cmd("set_expected_groups", expected_groups=[BOOT, M01_CORE])
        self.merge_group(BOOT)
        integration = self.integration()
        self.assertNotEqual(
            (integration.get("completion") or {}).get("mode"), "manifest",
            "清单未齐不得自动完成",
        )
        self.merge_group(M01_CORE)
        integration = self.integration()
        self.assertEqual(integration.get("expected_merged"), 2, integration)
        self.assertEqual(integration.get("expected_total"), 2, integration)
        completion = integration.get("completion") or {}
        self.assertEqual(completion.get("mode"), "manifest",
                         f"expected 清单齐应自动完成（mode=manifest）: {integration}")

        self.cmd("run_qa_final", triggered_by="human_director", actor="human_director")
        integration = self.integration()
        qa = integration.get("qa_final") or {}
        self.assertTrue(qa.get("passed"), f"mock QA-FINAL 应可调试通过: {qa}")
        self.assertIs(qa.get("release_eligible"), False,
                      "mock QA-FINAL 必须 release_eligible=False（防假绿）")
        self.assertEqual(qa.get("verification_mode"), "mock")
        self.assertEqual(integration.get("state"), "AWAITING_TOTAL_ACCEPTANCE")

        # mock 证据不可发布：accept 必须被结构化拒绝，状态停在
        # AWAITING_TOTAL_ACCEPTANCE 且不打 release tag（真 API QA-FINAL
        # 才可发布；RELEASED 路径在直调类用真实报告对象覆盖）。
        with self.assertRaises(Exception) as ctx:
            self.cmd("accept_total", approved_by="human_director", actor="human_director",
                     audit_id=f"audit-{uuid4().hex[:8]}")
        details = getattr(ctx.exception, "details", {}) or {}
        self.assertEqual(details.get("code"), "TOTAL_MOCK_NOT_RELEASABLE",
                         f"mock accept 拒绝码应为 TOTAL_MOCK_NOT_RELEASABLE: {ctx.exception} {details}")
        self.assertIn("mock", str(ctx.exception))
        integration = self.integration()
        self.assertEqual(integration.get("state"), "AWAITING_TOTAL_ACCEPTANCE", integration)
        repo = self.total_repo()
        tags = _git(repo, "tag", "--list").splitlines()
        self.assertNotIn(f"release/{SPEC}", tags,
                         f"mock accept 被拒不得打 tag release/{SPEC}: {tags}")
        final = integration.get("final_delivery") or {}
        self.assertFalse(final.get("release_tag"), final)


    def test_reject_total_scoped_rework_then_revision_and_qa_rerun(self):
        """AWAITING 总验收打回叶子任务：只重开所属组，改版合入后 QA 重跑。

        正式返工通道（service command 面）：reject_total 带
        rejected_task_ids 精确判责 -> reject_release 只重开 M01_CORE
        （BOOT 不动）；改版合入前 run_qa_final 必须拒绝（旧包仍 MERGED
        也不得自动完成于旧 head）；重产->候选->deliver->receive 改版
        合入后 QA-FINAL 重跑回 AWAITING，不自动 accept。
        """
        self._switch_to_two_group_plan()
        self.cmd("set_expected_groups", expected_groups=[BOOT, M01_CORE])
        self.merge_group(BOOT)
        self.merge_group(M01_CORE)
        self.cmd("run_qa_final", triggered_by="human_director", actor="human_director")
        self.assertEqual(self.integration().get("state"), "AWAITING_TOTAL_ACCEPTANCE")

        result = self.cmd(
            "reject_total", rejected_by="human_director", actor="human_director",
            audit_id="audit-revise-sys001", rejected_task_ids=["SYS-001"],
            reason="集成测试期望写错：70+25=95 不暴露，再提交才 100 暴露")
        self.assertEqual((result.get("integration_action") or {}).get("status"),
                         "REWORK", result.get("integration_action"))
        self.assertEqual(self.integration().get("state"), "REWORK")
        # 精确判责：上游 BOOT 不动，所属组 delivery 撤销、任务带反馈重开
        self.assertEqual(self.group(BOOT)["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertIsNone(self.group(M01_CORE)["delivery"])
        item = self.group(M01_CORE)["items"]["SYS-001"]
        self.assertEqual(item["state"], "QUEUED", item)
        self.assertIn("70+25=95", json.dumps(item.get("feedback"), ensure_ascii=False))
        # 改版合入前 QA 必须拒绝，不得在旧 head 自动完成
        with self.assertRaises(Exception) as ctx:
            self.cmd("run_qa_final", triggered_by="human_director",
                     actor="human_director")
        details = getattr(ctx.exception, "details", {}) or {}
        self.assertEqual(details.get("code"), "TOTAL_NOT_COMPLETE",
                         f"{ctx.exception} {details}")
        self.assertEqual(self.integration().get("state"), "REWORK")

        # 改版重产合入（mock 确定性产物可能与旧包同 sha，不断言 head 前进）
        self.produce_all(M01_CORE)
        self.cmd("candidate", M01_CORE)
        self.cmd("deliver", M01_CORE)
        self.cmd("receive", M01_CORE)
        self.assertEqual(self.group(M01_CORE)["delivery"]["status"],
                         "MILESTONE_ACTIVE")
        counts = self.integration().get("counts") or {}
        self.assertEqual(counts.get("merged"), 2, counts)
        self.assertEqual(counts.get("dirty", 0), 0, counts)
        # QA-FINAL 重跑回待总验收（不自动 accept）
        self.cmd("run_qa_final", triggered_by="human_director", actor="human_director")
        integration = self.integration()
        self.assertEqual(integration.get("state"), "AWAITING_TOTAL_ACCEPTANCE")
        self.assertTrue((integration.get("qa_final") or {}).get("passed"))

    def test_reject_total_scoped_root_group_keeps_downstream(self):
        """显式判责打回根组 BOOT：下游 M01 不得被闭包推倒。

        2026-12-21 实证：reject TECH+INTEG 经 task_edges 下游闭包
        把全部 8 组打回 QUEUED。scoped 后只重开命名组，下游保留
        delivery，待改版合入时标 DIRTY 复验。
        """
        self._switch_to_two_group_plan()
        self.cmd("set_expected_groups", expected_groups=[BOOT, M01_CORE])
        self.merge_group(BOOT)
        self.merge_group(M01_CORE)
        result = self.cmd(
            "reject_total", rejected_by="human_director", actor="human_director",
            audit_id="audit-revise-boot", rejected_group_ids=[BOOT],
            reason="TECH 骨架注册表须修正")
        rework = (result.get("integration_action") or {}).get("rework") or {}
        self.assertEqual(rework.get("affected_groups"), [BOOT], rework)
        self.assertIsNone(self.group(BOOT)["delivery"])
        self.assertEqual(self.group(BOOT)["items"]["TECH-001"]["state"], "QUEUED")
        self.assertEqual(self.group(M01_CORE)["delivery"]["status"],
                         "MILESTONE_ACTIVE")
        self.assertEqual(self.integration().get("state"), "REWORK")

    def test_dirty_downstream_reverified_via_receive_command(self):
        """DIRTY 下游包经 service receive 复验清脏（不重产）。

        上游改版合入把下游已合流包标 DIRTY 后，组 delivery 仍
        MILESTONE_ACTIVE；receive 不得被 already_merged 短路，必须走
        run_merge 复验。此处直接置 DIRTY 模拟上游改版 bookkeeping
        （标脏本身在直调类 TestRevisionReplacement 覆盖）。
        """
        self.merge_group(BOOT)
        self.merge_group(M01_CORE)
        db = sqlite3.connect(self.state_root / "execution.sqlite3")
        try:
            db.execute(
                "UPDATE total_packages SET status='DIRTY' WHERE group_id=?",
                (M01_CORE,))
            db.commit()
        finally:
            db.close()
        counts = self.integration().get("counts") or {}
        self.assertEqual(counts.get("dirty"), 1, counts)
        self.cmd("receive", M01_CORE)
        counts = self.integration().get("counts") or {}
        self.assertEqual(counts.get("dirty", 0), 0, counts)
        self.assertEqual(counts.get("merged"), 2, counts)
        self.assertEqual(self.group(M01_CORE)["delivery"]["status"],
                         "MILESTONE_ACTIVE")


# ---------------------------------------------------------------------------
# §9.2/§9.3/§9.4/§9.5/§9.6 直调 TotalMerger
# ---------------------------------------------------------------------------

class DirectMergerFixture(unittest.TestCase):
    def setUp(self) -> None:
        require_total_merger(self)
        temp = tempfile.TemporaryDirectory(prefix="se-total-direct-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.factory = PackageFactory(self.root)
        self.state_root = self.root / "exec_state"
        self.driver = MergerDriver(self, self.state_root, self.factory)

    def assert_merged(self, receipt, group_id: str):
        self.assertEqual(_status(receipt), "MERGED",
                         f"{group_id} 应 MERGED: {_as_dict(receipt)}")
        self.assertEqual(_get(receipt, "verdict"), "TECH_ACCEPTED")
        self.assertEqual(_get(receipt, "verification_mode"), "mock",
                         "mock 合流回执必须如实标注")
        self.assertTrue(_get(receipt, "candidate_commit"))
        self.assertTrue(_get(receipt, "merged_at"))


class TestDirectIncrementalMerge(DirectMergerFixture):
    """§9.1 直调面：mock_producer 产物增量合流成完整游戏骨架。"""

    def test_three_packages_advance_head_and_manifest(self):
        heads = []
        for gid in (BOOT, M01_CORE, M02_CORE):
            receipt = self.driver.merge(self.factory.build(gid))
            self.assert_merged(receipt, gid)
            heads.append(self.driver.head())
        self.assertEqual(len(set(heads)), 3, f"head 应逐包前进: {heads}")
        self.assertTrue({BOOT, M01_CORE, M02_CORE}
                        <= _manifest_group_ids(self.driver.manifest()))
        # 补充接口面：is_merged / merged_groups / recent_events
        merger = self.driver.merger
        for name in ("approve_merge", "merged_groups", "is_merged",
                     "head_commit", "repo_path", "final_delivery", "recent_events"):
            self.assertTrue(callable(getattr(merger, name, None)),
                            f"TotalMerger 缺补充接口 {name}")
        self.assertTrue(_call_filtered(merger.is_merged, {
            "project_id": PROJECT, "spec_version": SPEC, "group_id": M02_CORE}))
        merged = _call_filtered(merger.merged_groups,
                                {"project_id": PROJECT, "spec_version": SPEC})
        self.assertTrue({BOOT, M01_CORE, M02_CORE} <= set(merged or []),
                        f"merged_groups 不全: {merged}")
        events = _call_filtered(merger.recent_events,
                                {"project_id": PROJECT, "spec_version": SPEC})
        self.assertIn("total_package_merged",
                      json.dumps(events, ensure_ascii=False, default=str),
                      "recent_events 应含 total_package_merged")


class TestFailureDoesNotPollute(DirectMergerFixture):
    """§9.2 坏文件三例：哈希不符 / 写域越界 / L1 失败。"""

    def test_three_bad_packages_rejected_then_rework_merges(self):
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        head_before = self.driver.head()
        repo = self.driver.repo()
        commits_before = _git(repo, "rev-list", "--count", "HEAD")

        def hash_mismatch(artifacts):
            entry = artifacts["SYS-001"]["files"][0]
            entry["sha256"] = "0" * 64  # 正文与声明哈希不符

        def scope_violation(artifacts):
            from execution_plane.artifacts import artifact_file

            raw = b"rogue\n"
            sha = hashlib.sha256(raw).hexdigest()
            artifacts["SYS-001"]["files"].append(
                artifact_file("game/src/rogue_outside.txt", sha, raw))

        def l1_failure(artifacts):
            _rewrite_file(artifacts["SYS-001"], "sys-001_system.json",
                          "not json {{{\n")

        for label, mutate in (("哈希不符", hash_mismatch),
                              ("写域越界", scope_violation),
                              ("L1 失败", l1_failure)):
            with self.subTest(case=label):
                pkg = self.factory.build(M01_CORE, mutate=mutate)
                receipt = self.driver.merge(pkg)
                self.assertEqual(_status(receipt), "REJECTED",
                                 f"{label} 应带内 REJECTED（产物失败不抛错）: "
                                 f"{_as_dict(receipt)}")
                self.assertEqual(_get(receipt, "verdict"), "TECH_REJECTED")
                failure = _as_dict(_get(receipt, "failure"))
                self.assertTrue(failure.get("code"), f"{label} 应带 failure.code")
                self.assertFalse(failure.get("machine_failure"),
                                 f"{label} 是产物类失败，不得记机器类: {failure}")
                evidence_text = json.dumps(_as_dict(receipt), ensure_ascii=False)
                self.assertTrue(
                    "SYS-001" in evidence_text or "sys-001" in evidence_text
                    or "rogue_outside" in evidence_text,
                    f"{label} 失败证据应能定位到 SYS-001/坏文件: {evidence_text[:800]}",
                )
                self.assertEqual(self.driver.head(), head_before,
                                 f"{label} 不得污染总工程 head")
                self.assertEqual(_git(repo, "rev-list", "--count", "HEAD"),
                                 commits_before, f"{label} 不得产生新提交")
                self.assertFalse((repo / "game" / "src" / "rogue_outside.txt").exists())

        # 返工新包（好包）重新提交后 MERGED，旧 REJECTED 记录保留审计
        receipt = self.driver.merge(self.factory.build(M01_CORE, version=2))
        self.assert_merged(receipt, M01_CORE)
        self.assertNotEqual(self.driver.head(), head_before)
        counts = self.driver.counts()
        self.assertGreaterEqual(counts.get("rejected", 0), 3,
                                f"旧 REJECTED 记录应保留: {counts}")
        self.assertEqual(counts.get("merged"), 2, counts)

    def test_requirement_defect_suspends_without_cr(self):
        """需求缺陷 -> SUSPENDED_REQ_DEFECT 挂起报上帝，不发 G3 CR。"""
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        head_before = self.driver.head()
        from se_contracts.schemas import Level2Report, VerifyFinding

        fake = Level2Report(
            task_id="SYS-001", attempt=1, decision="FAIL",
            findings=[VerifyFinding(
                ac_id="SYS-001-AC1", result="FAIL",
                defect_type="REQUIREMENT_DEFECT", note="需求文档存在矛盾定义",
                requirement_quote="女儿国",
            )],
            summary="发现需求缺陷",
        )
        patched = []
        for target in ("execution_plane.total_verify.run_level2_qa",
                       "execution_plane.total_merger.run_level2_qa",
                       "se_contracts.level2_qa.run_level2_qa"):
            module_name, _, attr = target.rpartition(".")
            try:
                module = __import__(module_name, fromlist=[attr])
            except Exception:
                continue
            if hasattr(module, attr):
                patched.append(patch(target, return_value=fake))
        if not patched:
            self.skipTest("B 未暴露 run_level2_qa 注入点，需求缺陷无法在 mock 下触发")
        for ctx in patched:
            ctx.start()
            self.addCleanup(ctx.stop)
        receipt = self.driver.merge(self.factory.build(M01_CORE))
        self.assertEqual(_status(receipt), "SUSPENDED_REQ_DEFECT",
                         f"需求缺陷应挂起: {_as_dict(receipt)}")
        self.assertEqual(_as_dict(_get(receipt, "failure")).get("code"),
                         "REQUIREMENT_DEFECT")
        self.assertEqual(self.driver.head(), head_before,
                         "需求缺陷挂起不得污染总工程 head")


class TestDirectIdempotency(DirectMergerFixture):
    """§9.3 包层幂等：同 (group, package_sha256) 只合流一次。"""

    def test_resubmit_and_rerun_return_same_receipt(self):
        pkg = self.factory.build(BOOT)
        first_ref = self.driver.submit(pkg)
        second_ref = self.driver.submit(pkg)
        self.assertEqual(_status(second_ref), _status(first_ref))
        receipt = self.driver.run_merge(pkg)
        self.assert_merged(receipt, BOOT)
        head = self.driver.head()
        commits = _git(self.driver.repo(), "rev-list", "--count", "HEAD")

        again_ref = self.driver.submit(pkg)
        self.assertEqual(_status(again_ref), "MERGED",
                         "已 MERGED 包重复提交应返回 MERGED 既有记录")
        again = self.driver.run_merge(pkg)
        self.assert_merged(again, BOOT)
        self.assertEqual(_get(again, "candidate_commit"),
                         _get(receipt, "candidate_commit"))
        self.assertEqual(_get(again, "merged_at"), _get(receipt, "merged_at"),
                         "重复 run_merge 回执 merged_at 不得变化")
        self.assertEqual(self.driver.head(), head)
        self.assertEqual(_git(self.driver.repo(), "rev-list", "--count", "HEAD"),
                         commits, "重复合流不得产生新提交")
        self.assertEqual(self.driver.counts().get("merged"), 1)

    def test_unknown_package_raises_not_found(self):
        from se_contracts.integration import IntegrationError

        with self.assertRaises(IntegrationError) as ctx:
            _call_filtered(self.driver.merger.run_merge, {
                "project_id": PROJECT, "spec_version": SPEC,
                "group_id": M01_CORE, "package_sha256": "f" * 64,
            })
        self.assertEqual(_error_code(ctx.exception), "TOTAL_PACKAGE_NOT_FOUND")


class TestRevisionReplacement(DirectMergerFixture):
    """§9.4 改版替换：删一文件改一文件、旧包 SUPERSEDED、下游 DIRTY 复验。"""

    def test_revision_replaces_and_downstream_reverifies(self):
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assert_merged(self.driver.merge(self.factory.build(M01_MEDIA)), M01_MEDIA)
        downstream_pkg = self.factory.build(M02_MEDIA)
        self.assert_merged(self.driver.merge(downstream_pkg), M02_MEDIA)
        repo = self.driver.repo()
        art_dir = repo / "game" / "assets" / "art" / "art-001"
        svgs_before = sorted(p.name for p in art_dir.glob("*.svg"))
        self.assertGreaterEqual(len(svgs_before), 2, svgs_before)
        head_before = self.driver.head()

        def revise(artifacts):
            files = artifacts["ART-001"]["files"]
            drop = next(f for f in files if f["path"].endswith("_02.svg"))
            files.remove(drop)  # 删一文件
            _rewrite_file(artifacts["ART-001"], "_01.svg",
                          (next(f for f in files if f["path"].endswith("_01.svg"))
                           .get("text") or "<svg/>\n") + "<!-- revised -->\n")  # 改一文件
            index_file = next(f for f in files if f["path"].endswith("index.yaml"))
            index_text = index_file.get("text") or ""
            cut = index_text.find("- asset_id:")
            second = index_text.find("- asset_id:", cut + 1)
            if second > 0:
                index_text = index_text[:second]
            _rewrite_file(artifacts["ART-001"], "index.yaml",
                          index_text)  # 索引同步删第二项引用

        revised = self.factory.build(M01_MEDIA, mutate=revise, version=2)
        receipt = self.driver.merge(revised)
        self.assert_merged(receipt, M01_MEDIA)
        self.assertNotEqual(self.driver.head(), head_before,
                            "改版替换应产生新提交（不重写历史）")
        counts = self.driver.counts()
        self.assertGreaterEqual(counts.get("superseded", 0), 1,
                                f"旧包应 SUPERSEDED: {counts}")
        self.assertFalse((art_dir / svgs_before[-1]).exists()
                         if svgs_before[-1].endswith("_02.svg") else False,
                         "被删文件应从总工程消失")
        kept = next(art_dir.glob("*_01.svg"))
        self.assertIn("revised", kept.read_text(encoding="utf-8"),
                      "改版文件内容应进入总工程")

        # 下游已合流包标 DIRTY，复验（不重产）后清脏
        self.assertGreaterEqual(counts.get("dirty", 0), 1,
                                f"下游 {M02_MEDIA} 应标 DIRTY: {counts}")
        reverify = self.driver.run_merge(downstream_pkg)
        self.assertEqual(_status(reverify), "MERGED",
                         f"下游复验应回 MERGED: {_as_dict(reverify)}")
        self.assertEqual(self.driver.counts().get("dirty", 0), 0,
                         "复验后 DIRTY 应清零")


class TestCompletionAndQaFinal(DirectMergerFixture):
    """§9.5 完成双通道 + QA-FINAL + accept/reject。"""

    def setUp(self) -> None:
        super().setUp()
        self.driver.merger.release_plan_provider = (
            lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
        )

    def test_declare_complete_preconditions_and_reject_rework_cycle(self):
        from se_contracts.integration import IntegrationError

        merger = self.driver.merger
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        core_pkg = self.factory.build(M01_CORE)
        self.driver.submit(core_pkg)
        # 有 QUEUED 未处置包：declare_complete 必须拒绝且状态不变
        with self.assertRaises(IntegrationError) as ctx:
            merger.declare_complete(PROJECT, SPEC, declared_by="human_director")
        self.assertIn(_error_code(ctx.exception),
                      {"TOTAL_NOT_COMPLETE", "TOTAL_DIRTY_PACKAGES"})
        self.assert_merged(self.driver.run_merge(core_pkg), M01_CORE)

        snap = _as_dict(merger.declare_complete(PROJECT, SPEC,
                                                declared_by="human_director"))
        self.assertEqual((snap.get("completion") or {}).get("mode"), "declared", snap)
        # 重复 declare 幂等
        snap2 = _as_dict(merger.declare_complete(PROJECT, SPEC,
                                                 declared_by="human_director"))
        self.assertEqual((snap2.get("completion") or {}).get("mode"), "declared")

        report = merger.run_qa_final(PROJECT, SPEC, triggered_by="human_director")
        self.assertTrue(_get(report, "passed"), _as_dict(report))
        self.assertIs(_get(report, "release_eligible"), False,
                      "mock QA-FINAL release_eligible 必须为 False")
        self.assertEqual(_get(report, "verification_mode"), "mock")
        self.assertEqual(_get(report, "head_commit"), self.driver.head(),
                         "QA-FINAL 报告应绑定当前 head")
        self.assertEqual(self.driver.snapshot().get("state"),
                         "AWAITING_TOTAL_ACCEPTANCE")

        # 上帝打回 -> REWORK，改版包重新合流 -> 再次调试终检。
        snap = _as_dict(merger.reject_total(
            PROJECT, SPEC, rejected_by="human_director", reason="总验收打回"))
        self.assertEqual(snap.get("state"), "REWORK", snap)

        def revise(artifacts):
            _rewrite_file(
                artifacts["NAR-001"], "index.yaml",
                (artifacts["NAR-001"]["files"][0].get("text") or "")
                + "\n# rework after total reject\n")

        revised = self.factory.build(M01_CORE, mutate=revise, version=2)
        self.assert_merged(self.driver.merge(revised), M01_CORE)
        merger.declare_complete(PROJECT, SPEC, declared_by="human_director")
        report = merger.run_qa_final(PROJECT, SPEC, triggered_by="human_director")
        self.assertTrue(_get(report, "passed"), _as_dict(report))
        self.assertEqual(_get(report, "verification_mode"), "mock")
        # mock 终检通过也不可发布：accept 结构化拒绝、状态停在待总验收、无 tag
        with self.assertRaises(IntegrationError) as ctx:
            merger.accept_total(PROJECT, SPEC, approved_by="human_director",
                                audit_id=f"audit-{uuid4().hex[:8]}")
        self.assertEqual(_error_code(ctx.exception), "TOTAL_MOCK_NOT_RELEASABLE")
        self.assertIn("mock", str(ctx.exception))
        self.assertEqual(self.driver.snapshot().get("state"),
                         "AWAITING_TOTAL_ACCEPTANCE")
        self.assertNotIn(f"release/{SPEC}",
                         _git(self.driver.repo(), "tag", "--list").splitlines())
        # 只把报告标成 real，仍缺正式计划、回执与入口证据。
        from se_contracts.integration import QaFinalReport

        real_report = QaFinalReport(
            project_id=PROJECT, spec_version=SPEC,
            head_commit=self.driver.head(), passed=True,
            release_eligible=True, verification_mode="real",
            # fix412 item 6: a real QA-FINAL report carries the rework
            # generation it ran under (reject_total above bumped it).
            rework_generation=int(
                merger.store.get_integration(PROJECT, SPEC)["rework_generation"]),
            blocking_reasons=[], release_blockers=[], upstream_mock_groups=[],
            triggered_by="human_director",
        )
        merger.store.update_integration(
            PROJECT, SPEC,
            qa_final_report=real_report.model_dump(mode="json"),
            state="AWAITING_TOTAL_ACCEPTANCE",
        )
        with self.assertRaises(IntegrationError) as ctx:
            merger.accept_total(PROJECT, SPEC, approved_by="human_director",
                                audit_id=f"audit-{uuid4().hex[:8]}")
        self.assertEqual(_error_code(ctx.exception), "TOTAL_QA_FINAL_NOT_PASSED")
        self.assertEqual(self.driver.snapshot().get("state"), "AWAITING_TOTAL_ACCEPTANCE")
        self.assertNotIn(f"release/{SPEC}", _git(self.driver.repo(), "tag", "--list").splitlines())

    def test_reject_total_blocks_auto_complete_until_revision_merges(self):
        """AWAITING 打回后旧包仍 MERGED：QA 不得在旧 head 自动完成重跑。

        回归：reject_total 只清 completion 置 REWORK，旧包改版合入时才
        SUPERSEDED；若 _maybe_auto_complete 不拦 REWORK，run_qa_final /
        reconcile 会在改版合入前于旧 head 重组 completion 并重跑 QA，
        静默跳过返工。改版合入后（REWORK->COLLECTING）自动完成恢复。
        """
        from se_contracts.integration import IntegrationError

        merger = self.driver.merger
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assert_merged(self.driver.merge(self.factory.build(M01_CORE)), M01_CORE)
        merger.set_expected_groups(PROJECT, SPEC, [BOOT, M01_CORE])
        report = merger.run_qa_final(PROJECT, SPEC, triggered_by="human_director")
        self.assertTrue(_get(report, "passed"), _as_dict(report))
        self.assertEqual(self.driver.snapshot().get("state"),
                         "AWAITING_TOTAL_ACCEPTANCE")
        head_before = self.driver.head()

        snap = _as_dict(merger.reject_total(
            PROJECT, SPEC, rejected_by="human_director",
            reason="集成测试期望写错，改版后重验", audit_id="audit-revise-1"))
        self.assertEqual(snap.get("state"), "REWORK", snap)
        # 改版合入前：run_qa_final 必须拒绝（不得自动完成于旧 head），
        # 状态保持 REWORK、head 不动。
        with self.assertRaises(IntegrationError) as ctx:
            merger.run_qa_final(PROJECT, SPEC, triggered_by="human_director")
        self.assertEqual(_error_code(ctx.exception), "TOTAL_NOT_COMPLETE")
        self.assertEqual(self.driver.snapshot().get("state"), "REWORK")
        self.assertEqual(self.driver.head(), head_before)

        def revise(artifacts):
            _rewrite_file(
                artifacts["NAR-001"], "index.yaml",
                (artifacts["NAR-001"]["files"][0].get("text") or "")
                + "\n# revised after total reject\n")

        revised = self.factory.build(M01_CORE, mutate=revise, version=2)
        self.assert_merged(self.driver.merge(revised), M01_CORE)
        self.assertNotEqual(self.driver.head(), head_before)
        # 改版合入后自动完成恢复：无需再 declare 即可重跑 QA-FINAL。
        report = merger.run_qa_final(PROJECT, SPEC, triggered_by="human_director")
        self.assertTrue(_get(report, "passed"), _as_dict(report))
        self.assertEqual(_get(report, "head_commit"), self.driver.head())
        self.assertEqual(self.driver.snapshot().get("state"),
                         "AWAITING_TOTAL_ACCEPTANCE")

    def test_accept_without_qa_final_refused(self):
        from se_contracts.integration import IntegrationError

        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        with self.assertRaises(IntegrationError) as ctx:
            self.driver.merger.accept_total(PROJECT, SPEC,
                                            approved_by="human_director")
        self.assertIn(_error_code(ctx.exception),
                      {"TOTAL_STATE_CONFLICT", "TOTAL_QA_FINAL_NOT_PASSED",
                       "TOTAL_NOT_COMPLETE"})

    def test_live_pool_mock_total_qa_refused_not_silent_fallback(self):
        """live 池 + mock total_qa：合流/QA 配置被拒绝，不产生 mock 证据。"""
        from execution_plane.ai import Roster
        from execution_plane.total_verify import is_mock_qa_config
        from se_contracts.integration import IntegrationError

        # 真实模型名不得洗白 mock adapter/provider/pool 标记
        self.assertTrue(is_mock_qa_config(
            {"adapter": "api", "provider": "mock", "model": "qwen4-max"}))
        self.assertTrue(is_mock_qa_config(
            {"adapter": "api", "provider": "compatible",
             "model": "qwen4-max", "pool_mode": "mock"}))
        self.assertFalse(is_mock_qa_config(
            {"adapter": "api", "provider": "compatible",
             "model": "qwen4-max", "pool_mode": "live",
             "effective_mode": "live", "mode": "api"}))

        live_cfg = Roster.defaults().total_qa_config()
        self.assertTrue(live_cfg.get("mock_blocked_in_live"), live_cfg)
        driver = MergerDriver(self, self.root / "live_blocked_state", self.factory,
                              qa_config=live_cfg)
        pkg = self.factory.build(BOOT)
        driver.submit(pkg)
        with self.assertRaises(IntegrationError) as ctx:
            driver.run_merge(pkg)
        self.assertEqual(_error_code(ctx.exception), "TOTAL_QA_CONFIG_UNAVAILABLE")
        self.assertIn("mock", str(ctx.exception))
        # 包未被 mock 验证合入：无 MERGED、head 不前进到候选
        self.assertFalse(driver.counts().get("merged"), driver.counts())


class TestHumanApprovalHold(DirectMergerFixture):
    """补充接口：人工批准扣留 promotion_pending，approve_merge 后快进。"""

    def test_require_human_approval_holds_then_approves(self):
        driver = MergerDriver(self, self.root / "approval_state", self.factory,
                              require_human_approval=True)
        pkg = self.factory.build(BOOT)
        receipt = driver.merge(pkg)
        self.assertTrue(_get(receipt, "promotion_pending"),
                        f"人工批准开关下应扣留 promotion_pending: {_as_dict(receipt)}")
        self.assertNotEqual(_status(receipt), "MERGED")
        self.assertTrue(_get(receipt, "candidate_commit"),
                        "扣留时 candidate_commit 应已冻结")
        self.assertFalse(driver.counts().get("merged"),
                         "扣留期间不得计 MERGED")
        approved = driver.approve_merge(pkg)
        self.assertEqual(_status(approved), "MERGED",
                         f"approve_merge 后应 MERGED: {_as_dict(approved)}")
        self.assertEqual(driver.counts().get("merged"), 1)
        self.assertEqual(driver.head(), _get(approved, "candidate_commit"))


class TestRestartRecovery(DirectMergerFixture):
    """§9.6 重启恢复三点：直接改 DB 状态模拟崩溃。"""

    def _total_db(self) -> Path:
        for path in sorted(self.state_root.rglob("*.sqlite3")):
            with closing(sqlite3.connect(path)) as db:
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
            if "total_packages" in tables:
                return path
        self.fail(f"total_packages 表未找到于 {self.state_root}（B 持久化缺失）")

    def _set_package_status(self, group_id: str, status: str) -> None:
        with closing(sqlite3.connect(self._total_db())) as db:
            cur = db.execute(
                "UPDATE total_packages SET status=? "
                "WHERE project_id=? AND spec_version=? AND group_id=?",
                (status, PROJECT, SPEC, group_id),
            )
            self.assertGreaterEqual(cur.rowcount, 1,
                                    f"total_packages 无 {group_id} 行可改")
            db.commit()

    def _fresh_driver(self) -> MergerDriver:
        return MergerDriver(self, self.state_root, self.factory)

    def test_crash_points_reconcile_to_consistent_state(self):
        # 点 1：VERIFYING 中途崩溃 -> reconcile 回退 QUEUED，随后可合流
        boot_pkg = self.factory.build(BOOT)
        self.driver.submit(boot_pkg)
        self._set_package_status(BOOT, "VERIFYING")
        driver = self._fresh_driver()
        snap = _as_dict(driver.merger.reconcile(PROJECT, SPEC))
        counts = snap.get("counts") or {}
        self.assertEqual(counts.get("verifying", 0), 0,
                         f"VERIFYING 崩溃后应回退，不得卡死: {counts}")
        self.assert_merged(driver.run_merge(boot_pkg), BOOT)
        head_after_boot = driver.head()
        commits_after_boot = _git(driver.repo(), "rev-list", "--count", "HEAD")

        # 点 2：ff 后未落库（head 已前进、DB 仍 VERIFYING）-> reconcile 补记
        # MERGED，不重复提交、不回滚 head
        self._set_package_status(BOOT, "VERIFYING")
        driver = self._fresh_driver()
        snap = _as_dict(driver.merger.reconcile(PROJECT, SPEC))
        counts = snap.get("counts") or {}
        self.assertEqual(counts.get("merged"), 1,
                         f"ff 后未落库应补记 MERGED: {counts}")
        self.assertEqual(driver.head(), head_after_boot)
        self.assertEqual(_git(driver.repo(), "rev-list", "--count", "HEAD"),
                         commits_after_boot, "恢复不得重复合流产生新提交")
        # reconcile 幂等：再跑一次状态不变
        snap2 = _as_dict(driver.merger.reconcile(PROJECT, SPEC))
        self.assertEqual((snap2.get("counts") or {}).get("merged"), 1)

        # 点 3：已验证未 ff（人工扣留形态）重启后不得擅自快进，
        # 仍可经 approve_merge 完成
        approval_root = self.root / "approval_state"
        held = MergerDriver(self, approval_root, self.factory,
                            require_human_approval=True)
        core_boot = self.factory.build(BOOT)
        receipt = held.merge(core_boot)
        self.assertTrue(_get(receipt, "promotion_pending"))
        head_held = held.head()
        restarted = MergerDriver(self, approval_root, self.factory,
                                 require_human_approval=True)
        restarted.merger.reconcile(PROJECT, SPEC)
        self.assertEqual(restarted.counts().get("merged", 0), 0,
                         "人工扣留的包重启 reconcile 不得擅自快进")
        self.assertEqual(restarted.head(), head_held)
        approved = restarted.approve_merge(core_boot)
        self.assertEqual(_status(approved), "MERGED")


# ---------------------------------------------------------------------------
# §9.7 旧路径禁用 / legacy 回滚
# ---------------------------------------------------------------------------

class TestLegacyOrchestratorPath(unittest.TestCase):
    def setUp(self) -> None:
        require_engine_owner(self)
        temp = tempfile.TemporaryDirectory(prefix="se-total-legacy-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _engine(self, owner: str, root: Path):
        from orchestrator.engine import OrchestratorEngine
        from orchestrator.execution_channel import InMemoryExecutionChannel

        config = {
            "state_root": str(root / "state"),
            "workspace_root": str(root / "workspace"),
            "ingest": {"auxiliary_files": "compat"},
            "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 60},
            "policy": {"max_attempts": 3, "human_spot_check": [],
                       "oversized_task_hours": 16},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000,
                       "per_attempt_call_cap": 40},
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            # 假设注入方式：config 字典键 integration_owner（顶层 + 嵌套双写，
            # D 报告为准，协调员集成时对齐）
            "integration_owner": owner,
            "execution_integration": {
                "integration_owner": owner,
                "checks": {"require_real_e8": True,
                           "deliverable_audit_at_e8": True},
            },
        }
        channel = InMemoryExecutionChannel(blob_root=root / "blobs")
        engine = OrchestratorEngine(config, base_dir=ROOT, force_mock=True,
                                    channel=channel)
        engine.load_project(FIXTURE, engine_plugin_id="html5-web",
                            force_new_project=True)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return engine, channel

    def _assert_disabled(self, label: str, fn) -> None:
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - 结构化错误码才是断言对象
            self.assertEqual(
                _error_code(exc), "INTEGRATION_OWNER_DISABLED",
                f"{label} 在 owner=execution 时应抛 INTEGRATION_OWNER_DISABLED，"
                f"实际 {_error_code(exc)}: {exc}",
            )
            return
        code = _get(result, "code") or _get(result, "error_code") \
            or (_as_dict(result).get("error") or {}).get("code")
        self.assertEqual(
            code, "INTEGRATION_OWNER_DISABLED",
            f"{label} 在 owner=execution 时应返回结构化禁用错误，实际: {result}",
        )

    def test_owner_execution_disables_legacy_e8_path(self):
        # 1) 默认 delegated 模式下：无已同步委托回执的 receive_e8_package 报告未收件冲突，
        #    activate_milestone / run_qa_final 仍拒绝旧路径。
        engine, _ = self._engine("execution", self.root / "exec_owner")
        engine.dispatch_ready_groups(PROJECT)
        with self.assertRaises(Exception) as recv_ctx:
            engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(_error_code(recv_ctx.exception), "ERR_EXEC_CONFLICT")
        self._assert_disabled("activate_milestone",
                              lambda: engine.activate_milestone(PROJECT, BOOT))
        self._assert_disabled("run_qa_final",
                              lambda: engine.run_qa_final(PROJECT))

        # 2) 显式 legacy 委托模式下：三条旧路径全部抛 INTEGRATION_OWNER_DISABLED。
        legacy_engine, _ = self._engine("execution", self.root / "exec_owner_legacy")
        legacy_engine.config["delegation"] = {"mode": "legacy"}
        legacy_engine.dispatch_ready_groups(PROJECT)
        self._assert_disabled("receive_e8_package",
                              lambda: legacy_engine.receive_e8_package(PROJECT, BOOT))
        self._assert_disabled("activate_milestone",
                              lambda: legacy_engine.activate_milestone(PROJECT, BOOT))
        self._assert_disabled("run_qa_final",
                              lambda: legacy_engine.run_qa_final(PROJECT))

    def test_owner_orchestrator_legacy_receive_still_works(self):
        """legacy 回滚证据：owner=orchestrator 时旧 mock e2e 关键断言仍过。"""
        # 复用 test_mock_e2e_flow 的包工厂（存量测试模块，只引用不改）
        from tests.test_mock_e2e_flow import _produce_group_artifacts_with_mock_worker

        engine, channel = self._engine("orchestrator", self.root / "orch_owner")
        dispatched = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(dispatched["dispatched_groups"], [BOOT])
        payload, artifacts = _produce_group_artifacts_with_mock_worker(
            engine, PROJECT, BOOT, blob_store=channel.blob_store)
        channel.push_from_execution(PROJECT, SPEC, "task_package_delivered",
                                    payload, attachment={"artifacts": artifacts})
        synced = engine.sync_execution(PROJECT)
        self.assertEqual(synced["received_deliveries"], [BOOT], synced)
        receipt = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(receipt.get("verification_mode"), "mock", receipt)
        milestone = engine.activate_milestone(PROJECT, BOOT)
        self.assertEqual(milestone["status"], "MILESTONE_ACTIVE", milestone)


# ---------------------------------------------------------------------------
# §9.8 架构守卫
# ---------------------------------------------------------------------------

class TestArchitectureGuards(unittest.TestCase):
    """现在即可真跑：零跨层导入、契约形状、事件常量。"""

    def test_execution_plane_never_imports_orchestrator(self):
        offenders = []
        for path in sorted((ROOT / "execution_plane").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r"^\s*(from|import)\s+(orchestrator|deliberation)\b",
                         text, re.M):
                offenders.append(str(path.relative_to(ROOT)))
        self.assertEqual(offenders, [],
                         f"execution_plane 禁止 import orchestrator/deliberation: {offenders}")

    def test_integration_contract_shape(self):
        from se_contracts import integration as contract

        self.assertEqual(contract.DEFAULT_INTEGRATION_OWNER, "execution")
        self.assertEqual(contract.ERR_INTEGRATION_OWNER_DISABLED,
                         "INTEGRATION_OWNER_DISABLED")
        self.assertEqual(contract.TOTAL_MANIFEST_FILENAME, ".se-total.json")
        self.assertEqual(contract.candidate_ref_for("TG-X", "a" * 64),
                         "refs/total-candidates/TG-X/aaaaaaaaaaaa")
        self.assertEqual(contract.release_tag_for(SPEC), f"release/{SPEC}")
        projection = contract.IntegrationSnapshot().to_projection()
        for key in ("check_version", "owner", "state", "head_commit",
                    "head_commit_short", "head_tree", "counts",
                    "expected_groups", "expected_merged", "expected_total",
                    "completion", "qa_final", "final_delivery"):
            self.assertIn(key, projection, f"IntegrationSnapshot 投影缺 {key}")
        self.assertEqual(projection["state"], "COLLECTING")
        self.assertEqual(projection["counts"]["merged"], 0)
        # 总合流事件 source 恒 execution，且不在 remote 路由里外发
        self.assertEqual(contract.TOTAL_EVENT_SOURCE, "execution")
        from se_contracts.protocol import ROUTES_V2

        routed = {event for events in ROUTES_V2.values() for event in events}
        leaked = routed & set(contract.TOTAL_INTEGRATION_EVENTS)
        self.assertEqual(leaked, set(),
                         f"总合流事件不得进 remote 路由: {leaked}")

    def test_total_qa_roster_role_and_independence(self):
        from execution_plane.ai import Roster, validated_roster

        if "total_qa" not in Roster.model_fields:
            self.skipTest("C 未集成：Roster 尚无 total_qa 角色")
        defaults = Roster.defaults()
        self.assertEqual(defaults.total_qa.adapter, "mock",
                         "total_qa 默认是 mock 占位（未配置，不擅自启用付费调用）")
        # live 模式下 mock 占位不得静默回落为 QA 证据：配置被标记拒绝，
        # 总合流器据此拒绝合流/终检；显式 mock（force_mock）才放行替身。
        live_cfg = defaults.total_qa_config()
        self.assertTrue(live_cfg.get("mock_blocked_in_live"), live_cfg)
        self.assertEqual(live_cfg.get("pool_mode"), "live", live_cfg)
        mock_cfg = defaults.total_qa_config(force_mock=True)
        self.assertFalse(mock_cfg.get("mock_blocked_in_live"), mock_cfg)
        self.assertEqual(mock_cfg.get("pool_mode"), "mock", mock_cfg)
        models = defaults.models()
        self.assertIn("total_qa", models, "Roster.models() 应含 total_qa（共 11 角色）")
        self.assertEqual(len(models), 11,
                         f"Roster 应为 11 角色（4+4+dispatch+merge+total_qa）: {sorted(models)}")
        self.assertIn("total_qa", defaults.public_settings(),
                      "public_settings 应暴露 total_qa 供前端配置")
        # 存量 roster JSON（无 total_qa）必须仍可加载并补默认，
        # public_settings 原样回传也必须可用（前端回传口径）
        legacy = defaults.model_dump(mode="json")
        legacy.pop("total_qa", None)
        self.assertEqual(validated_roster(legacy).total_qa.adapter, "mock")
        validated_roster(defaults.public_settings())

        def live_roster(merge_model: str, qa_model: str) -> dict:
            roster = Roster.defaults().model_dump(mode="json")
            roster["mode"] = "live"
            roster.pop("pool_mode", None)
            counter = [0]

            def make_live(agent: dict, model: str | None = None) -> dict:
                counter[0] += 1
                agent.update(adapter="api", provider="compatible",
                             model=model or f"model-{counter[0]}",
                             api_base="https://example.invalid/v1")
                return agent

            roster["producers"] = [make_live(a) for a in roster["producers"]]
            roster["reviewers"] = {k: make_live(a) for k, a in roster["reviewers"].items()}
            roster["dispatch"] = make_live(roster["dispatch"])
            roster["merge"] = make_live(roster["merge"], merge_model)
            roster["total_qa"] = make_live(roster["total_qa"], qa_model)
            return roster

        # 同 provider+model 保存必须被硬拦截（独立验收不得与合流同模型）
        with self.assertRaises(Exception) as ctx:
            validated_roster(live_roster("qwen4-max", "qwen4-max"))
        self.assertTrue(
            "total_qa" in str(ctx.exception) or "merge" in str(ctx.exception),
            f"拦截错误应点名 total_qa/merge: {ctx.exception}",
        )
        # 不同模型可保存（对照组，证明拦截只针对同模型；即默认 merge/total_qa 组合）
        validated_roster(live_roster("kimi-k2.7-code", "qwen4-max"))


class TestTotalEventsNotInRemoteOutbox(ServiceChainFixture):
    """§9.8：带 remote spool 跑 deliver/receive，总合流事件不进 outbox。"""

    def test_deliver_receive_keep_total_events_local(self):
        send_key, recv_key = "aa" * 32, "bb" * 32
        with patch.dict(os.environ, {
            "SE_TOTAL_TEST_SEND_KEY": send_key,
            "SE_TOTAL_TEST_RECV_KEY": recv_key,
        }):
            # dispatch 授权是编排侧动作：先在本地 runtime 派发，再切
            # remote execution 角色生产+总合流（角色表不放行 execution 自派发）。
            self.cmd("dispatch", BOOT)
            # HTTP bridge remote (execution role, same outbox semantics as
            # spool; spool pilot requires a fresh state dir, bridge is the
            # additive transport for an existing local project).
            self.rt = self._new_runtime({"execution_http_bridge": True})
            self.rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")
            self.produce_all(BOOT)
            self.cmd("candidate", BOOT)
            self.cmd("deliver", BOOT)
            self.cmd("receive", BOOT)
            self.assertEqual(self.group(BOOT)["delivery"]["status"],
                             "MILESTONE_ACTIVE")

        db_path = self.state_root / "execution.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("execution_remote_outbox", tables,
                          "remote spool 应建 outbox 表（否则本例没测到东西）")
            outbox_types = [
                json.loads(row[0]).get("event_type")
                for row in db.execute(
                    "SELECT event FROM execution_remote_outbox "
                    "WHERE project_id=? AND spec_version=?", (PROJECT, SPEC))
            ]
            local_events = [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT event FROM execution_events "
                    "WHERE project_id=? AND spec_version=?", (PROJECT, SPEC))
            ]
        from se_contracts.integration import TOTAL_INTEGRATION_EVENTS

        forbidden = {"task_package_delivered", *TOTAL_INTEGRATION_EVENTS}
        leaked = [t for t in outbox_types if t in forbidden]
        self.assertEqual(leaked, [],
                         f"总合流/delivered 事件不得进 remote outbox: {outbox_types}")
        merged_events = [e for e in local_events
                         if e.get("event_type") == "total_package_merged"]
        self.assertTrue(merged_events,
                        "本地 execution_events 应记录 total_package_merged")
        self.assertTrue(all(e.get("source") == "execution" for e in merged_events),
                        f"总合流事件 source 恒 execution: {merged_events}")


if __name__ == "__main__":
    unittest.main()


class TestDirtyPayloadImmutability(unittest.TestCase):
    """DIRTY 复验不得被不可变检查拦死（波41）；MERGED 仍不可变。"""

    def _merger(self):
        from execution_plane.total_merger import TotalMerger
        return TotalMerger.__new__(TotalMerger)

    def _row(self, status):
        return {"group_id": "TG-M02", "package_sha256": "a" * 64,
                "status": status,
                "receipt": {"release_receipt": {"task_evidence_sha256": "b" * 64}},
                "payload": {"group_entry": {"authorization_id": "old"},
                            "artifacts": {"T1": {"version": 1}}}}

    def test_dirty_uses_stored_payload(self):
        row = self._merger()._merge_payload(
            self._row("DIRTY"),
            {"group_entry": {"authorization_id": "new"},
             "artifacts": {"T1": {"version": 2}}})
        self.assertEqual(row["payload"]["group_entry"]["authorization_id"], "old")
        self.assertEqual(row["payload"]["artifacts"]["T1"]["version"], 1)

    def test_merged_still_immutable(self):
        from se_contracts.protocol import IntegrationError
        with self.assertRaises(IntegrationError):
            self._merger()._merge_payload(
                self._row("MERGED"),
                {"group_entry": {"authorization_id": "new"}})
