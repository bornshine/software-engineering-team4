"""Regression tests for Item 31 Track 2:

1. StandaloneExecutionRuntime._try_pool_model_failover:
   - Truly updates project SQLite execution_ai_settings when project revision > 0
     and differs from _default_ai_roster.json (including during inflight EXECUTING lock),
     verifying the persisted slot via re-read before returning True.
   - Rejects fake failover when pool candidates collide (same source or same family)
     with the same-discipline reviewer or total_qa, preserving the slot and returning False.
2. se_contracts.context.pack_task_context / filter_compile_warnings_for_task:
   - Filters out cross-task acceptance_contract_compile_warnings noise while keeping
     current task/req warnings and global warnings (capped at 8).
3. se_llm.cli_client.serialize_cli_payload / CliLlmClient.invoke:
   - Uses compact valid JSON for large payloads (> 12 KiB), substantially shrinking
     prompt size while round-tripping 100% identically.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from execution_plane.server import StandaloneExecutionRuntime
from se_contracts.acceptance_contract import compile_contract
from se_contracts.context import (
    MAX_COMPILE_WARNINGS_PER_TASK,
    filter_compile_warnings_for_task,
    pack_task_context,
)
from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.integ_runtime_contract import TASK_ID as RUNTIME_INTEG_TASK_ID
from se_contracts.schemas import OrchestratorError, SessionState, TaskKind, TaskRecord, TechProfile
from se_llm.cli_client import (
    CLI_COMPACT_JSON_THRESHOLD_BYTES,
    CliLlmClient,
    serialize_cli_payload,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
BOOT = "TG-BOOTSTRAP-TECH"


def _pool_entry(
    mid: str,
    model: str,
    *,
    provider: str = "magpie",
    adapter: str = "api",
    enabled: bool = True,
    available: bool = True,
    probe_status: str = "ok",
    tags: list[str] | None = None,
    free_priority: bool = True,
) -> dict:
    return {
        "id": mid,
        "label": model,
        "adapter": adapter,
        "provider": provider,
        "runtime": "api" if adapter == "api" else provider,
        "model": model,
        "api_base": "http://127.0.0.1:3425/v1" if adapter == "api" and provider == "magpie" else "",
        "api_key_env": "MAGPIE_API_KEY" if provider == "magpie" else "GEMINI_API_KEY",
        "modality": "chat",
        "tags": list(tags or ["code", "review"]),
        "free_priority": free_priority,
        "enabled": enabled,
        "available": available,
        "origin": "manual",
        "probe_status": probe_status,
    }


def _write_pool(path: Path, entries: list[dict]) -> Path:
    payload = {
        "strategy": "free_diverse",
        "single_model_id": "",
        "overrides": {},
        "custom_endpoints": [],
        "models": entries,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _live_roster(
    *,
    system_producer: dict,
    other_producer_model: str = "auto/qwen3.8-max",
    system_reviewer_model: str = "auto/glm-5.4",
    total_qa_model: str = "auto/deepseek-v4.1-flash",
) -> dict:
    api_base = {
        "adapter": "api",
        "provider": "magpie",
        "api_base": "http://127.0.0.1:3425/v1",
        "api_key_env": "MAGPIE_API_KEY",
    }
    return {
        "mode": "live",
        "producers": [
            {"id": "system", "discipline": "system", **system_producer},
            {"id": "narrative", "discipline": "narrative", "model": other_producer_model, **api_base},
            {"id": "art", "discipline": "art", "model": other_producer_model, **api_base},
            {"id": "audio", "discipline": "audio", "model": other_producer_model, **api_base},
        ],
        "reviewers": {
            "system": {"model": system_reviewer_model, **api_base},
            "narrative": {"model": system_reviewer_model, **api_base},
            "art": {"model": system_reviewer_model, **api_base},
            "audio": {"model": system_reviewer_model, **api_base},
        },
        "dispatch": {"model": "auto/deepseek-v4.1-flash", **api_base},
        "merge": {"model": "auto/kimi-k2.7-code", **api_base},
        "total_qa": {"model": total_qa_model, **api_base},
    }


class TestItem31PoolModelFailover(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="se-item31-fo-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        # Dispatch/merge coordination is deterministic 0-token under lean mode;
        # keep this test hermetic without requiring a live model gateway.
        self._lean_env = patch.dict(os.environ, {"SE_EXEC_LEAN_VERIFY": "1"})
        self._lean_env.start()
        self.addCleanup(self._lean_env.stop)

    def _new_runtime(self) -> tuple[StandaloneExecutionRuntime, str]:
        cfg = {
            "state_root": str(self.tmp / f"state_{uuid4().hex[:6]}"),
            "execution_templates": [str(V2_TPL)],
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
        }
        rt = StandaloneExecutionRuntime(cfg, base_dir=ROOT, force_mock=False)
        self.addCleanup(rt.close)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", _persist=False)
        return rt, session.project_id

    def test_01_failover_updates_customized_project_sqlite_even_when_inflight_and_revision_gt_zero(self) -> None:
        rt, project_id = self._new_runtime()

        # 1) Set a distinct _default_ai_roster.json so project's roster signature differs from default.
        default_roster = _live_roster(
            system_producer={
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/qwen3.8-max",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
            },
        )
        rt.set_default_roster(default_roster, actor="test", reason="seed_default")

        # 2) Customize project's SQLite execution_ai_settings (revision > 0) to CLI gemini-4-neon-medium.
        cur = rt.ai_settings(project_id)
        custom_roster = _live_roster(
            system_producer={
                "adapter": "cli",
                "provider": "agy-cli",
                "model": "gemini-4-neon-medium",
                "api_base": "",
                "api_key_env": "GEMINI_API_KEY",
                "timeout_sec": 240,
                "max_attempts": 3,
            },
            system_reviewer_model="auto/glm-5.4",
            total_qa_model="auto/deepseek-v4.1-flash",
        )
        saved = rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": custom_roster,
                "actor": "test",
                "reason": "customize_project_to_cli",
            },
        )
        rev_before = saved["revision"]
        self.assertGreater(rev_before, 0)

        # 3) Dispatch & claim TECH-001 so an inflight EXECUTING task exists (forces lock check!).
        snap = rt.get_snapshot(project_id)
        snap = rt.apply_command(
            project_id,
            "dispatch",
            {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "plan_revision": snap["plan"]["revision_seq"],
                "command_id": str(uuid4()),
            },
            allow_live=True,
        )
        grp = snap["groups"][BOOT]
        item = grp["items"]["TECH-001"]
        rt.apply_command(
            project_id,
            "claim",
            {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "authorization_id": grp["manifest"]["authorization_id"],
                "task_id": "TECH-001",
                "expected_revision": item["state_revision"],
                "command_id": str(uuid4()),
            },
            allow_live=True,
        )
        self.assertTrue(rt.ai_settings(project_id)["roster_locked"])

        # 4) Seed isolated pool: failed CLI model + colliding reviewer/total_qa + healthy heterogeneous kimi-k3.
        pool_path = _write_pool(
            self.tmp / "pool.json",
            [
                _pool_entry("agy-cli::gemini-4-neon-medium", "gemini-4-neon-medium", provider="agy-cli", adapter="cli"),
                _pool_entry("magpie::auto/glm-5.4", "auto/glm-5.4", provider="magpie", adapter="api", tags=["code", "fast"]),
                _pool_entry("magpie::auto/glm-5.3", "auto/glm-5.3", provider="magpie", adapter="api", tags=["code", "fast"]),
                _pool_entry("magpie::auto/deepseek-v4.1-flash", "auto/deepseek-v4.1-flash", provider="magpie", adapter="api"),
                _pool_entry("magpie::auto/kimi-k3", "auto/kimi-k3", provider="magpie", adapter="api", tags=["code"]),
            ],
        )
        default_before = rt._default_roster_path.read_text(encoding="utf-8")

        exc = OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "CLI (agy-cli) 调用超时 (240s)",
            {"provider": "agy-cli", "model": "gemini-4-neon-medium", "call_role": "producer"},
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}):
            switched = rt._try_pool_model_failover(
                project_id,
                exc,
                task_id="TECH-001",
                discipline="tech",
                allow_live=True,
                group_id=BOOT,
                steps=steps,
                allow_cross_adapter_failover=True,
            )

        self.assertTrue(switched)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["action"], "auto_model_failover")
        self.assertEqual(steps[0]["discipline"], "system")
        self.assertEqual(steps[0]["to_model"], "auto/kimi-k3")

        # Verify via ai_settings re-read AND raw SQLite row.
        after = rt.ai_settings(project_id)
        self.assertEqual(after["revision"], rev_before + 1)
        sys_prod = next(p for p in after["roster"]["producers"] if p["discipline"] == "system")
        self.assertEqual(sys_prod["adapter"], "api")
        self.assertEqual(sys_prod["provider"], "magpie")
        self.assertEqual(sys_prod["model"], "auto/kimi-k3")

        with closing(sqlite3.connect(str(rt.service.database))) as db:
            row = db.execute(
                "SELECT revision, roster FROM execution_ai_settings WHERE project_id=?",
                (project_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(int(row[0]), rev_before + 1)
        persisted = json.loads(row[1])
        persisted_sys = next(p for p in persisted["producers"] if p["discipline"] == "system")
        self.assertEqual(persisted_sys["model"], "auto/kimi-k3")
        self.assertEqual(persisted_sys["provider"], "magpie")

        # _default_ai_roster.json must not have been silently overwritten.
        self.assertEqual(rt._default_roster_path.read_text(encoding="utf-8"), default_before)

    def test_01b_failover_returns_false_when_post_write_verification_sees_old_model(self) -> None:
        rt, project_id = self._new_runtime()
        cur = rt.ai_settings(project_id)
        custom_roster = _live_roster(
            system_producer={
                "adapter": "cli",
                "provider": "agy-cli",
                "model": "gemini-4-neon-medium",
                "api_base": "",
                "api_key_env": "GEMINI_API_KEY",
            },
            system_reviewer_model="auto/glm-5.4",
            total_qa_model="auto/deepseek-v4.1-flash",
        )
        rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": custom_roster,
                "actor": "test",
                "reason": "seed_verify_mismatch",
            },
        )
        pool_path = _write_pool(
            self.tmp / "pool_mismatch.json",
            [
                _pool_entry("agy-cli::gemini-4-neon-medium", "gemini-4-neon-medium", provider="agy-cli", adapter="cli"),
                _pool_entry("magpie::auto/kimi-k3", "auto/kimi-k3", provider="magpie", adapter="api"),
            ],
        )
        stale_settings = rt.ai_settings(project_id)
        real_ai_settings = rt.ai_settings

        def fake_ai_settings(pid, body=None):
            if body is not None:
                # Simulate a silent drop where write returns without actually persisting the switch.
                return stale_settings
            return real_ai_settings(pid)

        exc = OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "CLI timeout",
            {"provider": "agy-cli", "model": "gemini-4-neon-medium", "call_role": "producer"},
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}), patch.object(
            rt, "ai_settings", side_effect=fake_ai_settings
        ):
            switched = rt._try_pool_model_failover(
                project_id,
                exc,
                task_id="TECH-001",
                discipline="system",
                allow_live=True,
                group_id=BOOT,
                steps=steps,
                allow_cross_adapter_failover=True,
            )

        self.assertFalse(switched)
        self.assertEqual(steps, [])

    def test_02_failover_rejects_same_source_or_same_family_collisions_and_keeps_slot(self) -> None:
        rt, project_id = self._new_runtime()

        cur = rt.ai_settings(project_id)
        custom_roster = _live_roster(
            system_producer={
                "adapter": "cli",
                "provider": "agy-cli",
                "model": "gemini-4-neon-medium",
                "api_base": "",
                "api_key_env": "GEMINI_API_KEY",
            },
            system_reviewer_model="auto/glm-5.4",
            total_qa_model="auto/deepseek-v4.1-flash",
        )
        saved = rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": custom_roster,
                "actor": "test",
                "reason": "seed_collision_case",
            },
        )
        rev_before = saved["revision"]

        # Pool ONLY has failed model, reviewer same-source/family, total_qa same-source/family, and unprobed model.
        pool_path = _write_pool(
            self.tmp / "pool_collide.json",
            [
                _pool_entry("agy-cli::gemini-4-neon-medium", "gemini-4-neon-medium", provider="agy-cli", adapter="cli"),
                _pool_entry("magpie::auto/glm-5.4", "auto/glm-5.4", provider="magpie", adapter="api"),
                _pool_entry("magpie::glm-5.4", "glm-5.4", provider="magpie", adapter="api"),
                _pool_entry("magpie::auto/glm-5.2", "auto/glm-5.2", provider="magpie", adapter="api"),
                _pool_entry("magpie::auto/deepseek-v4.1-flash", "auto/deepseek-v4.1-flash", provider="magpie", adapter="api"),
                _pool_entry("magpie::auto/deepseek-v4.2", "auto/deepseek-v4.2", provider="magpie", adapter="api"),
                _pool_entry("magpie::auto/kimi-unprobed", "auto/kimi-unprobed", provider="magpie", adapter="api", probe_status=""),
            ],
        )

        exc = OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "CLI timeout",
            {"provider": "agy-cli", "model": "gemini-4-neon-medium", "call_role": "producer"},
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}):
            switched = rt._try_pool_model_failover(
                project_id,
                exc,
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
                allow_cross_adapter_failover=True,
            )

        self.assertFalse(switched)
        self.assertEqual(steps, [])
        after = rt.ai_settings(project_id)
        self.assertEqual(after["revision"], rev_before)
        sys_prod = next(p for p in after["roster"]["producers"] if p["discipline"] == "system")
        self.assertEqual(sys_prod["adapter"], "cli")
        self.assertEqual(sys_prod["provider"], "agy-cli")
        self.assertEqual(sys_prod["model"], "gemini-4-neon-medium")


class TestItem31CompileWarningsFilter(unittest.TestCase):
    def _make_plan_with_warnings(self, compile_warnings: list[dict]) -> dict:
        contract = {
            "schema_version": "acceptance-contract/v1",
            "version": 1,
            "handoff_version": "v1.0.0",
            "tasks": {
                "SYS-001": [
                    {
                        "ac_id": "SYS-001-AC1",
                        "source_req_id": "SYS-001",
                        "source_ac_id": "SYS-001-AC1",
                        "source_text": "状态正确流转",
                        "observable_statement": "状态正确流转",
                        "strength": "HARD",
                        "range": None,
                        "check_type": "replay",
                        "check_ref": {"check_config_sha256": "c" * 64},
                        "evidence_required": ["candidate_artifacts", "independent_qa"],
                        "translation_note": "test",
                        "uncompiled": False,
                    }
                ]
            },
            "change_log": [],
            "compile_warnings": compile_warnings,
        }
        basis = {
            "acceptance_contract": contract,
            "acceptance_contract_sha256": stable_json_sha256(contract),
        }
        return {
            "acceptance": {
                "acceptance_basis": basis,
                "acceptance_basis_sha256": stable_json_sha256(basis),
            }
        }

    def test_03_pack_task_context_filters_cross_task_compile_warnings_and_caps_global(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        se_contract, _ = build_state_events_contract(bundle)
        sys_task = TaskRecord(
            task_id="SYS-001",
            title="核心系统 SYS-001",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS",
            req_id="SYS-001",
            gdd_ref="GDD-M01",
            depends_on=["TECH-001"],
            writable_paths=["game/src/systems/sys-001/"],
        )
        integ_runtime_task = TaskRecord(
            task_id=RUNTIME_INTEG_TASK_ID,
            title="运行时联调",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_3",
            role="ROLE_SYS",
            req_id=None,
            depends_on=["SYS-001"],
            writable_paths=["game/src/main.js", "game/index.html"],
        )
        session = SessionState(
            project_id=bundle.manifest.project_id,
            spec_version=bundle.manifest.spec_version,
            canonical_sha256=bundle.manifest.canonical_sha256,
            scope_tier=bundle.manifest.scope_tier,
            handoff_dir=str(FIXTURE),
            tech_profile=TechProfile(engine_plugin_id="html5-web"),
            state_events=se_contract,
            asset_schemas=build_asset_schemas_contract(),
            tasks={sys_task.task_id: sys_task, integ_runtime_task.task_id: integ_runtime_task},
        )

        # Build 42 cross-task warnings + 2 own SYS-001 warnings + 10 global warnings + 1 ac_id-attributed other warning.
        warnings: list[dict] = [
            {
                "task_id": f"REQ-SCN00{i % 9 + 1}-AUDIO-{i:02d}",
                "ac_id": f"REQ-SCN00{i % 9 + 1}-AUDIO-{i:02d}-AC1",
                "strength": "HARD",
                "code": "UNCOMPILED_CLAUSE",
                "message": f"无关任务编译告警 #{i}",
            }
            for i in range(42)
        ]
        warnings.append({
            "task_id": "",
            "ac_id": "ART-999-AC1",
            "strength": "HARD",
            "code": "UNCOMPILED_CLAUSE",
            "message": "仅通过 ac_id 归属到其他任务",
        })
        warnings.extend([
            {
                "task_id": "SYS-001",
                "ac_id": "SYS-001-AC1",
                "strength": "HARD",
                "code": "UNCOMPILED_CLAUSE",
                "message": "本任务告警 1",
            },
            {
                "task_id": "",
                "ac_id": "SYS-001-AC2",
                "strength": "TARGET",
                "code": "UNCOMPILED_CLAUSE",
                "message": "本任务告警 2（按 ac_id 归属）",
            },
        ])
        warnings.extend([
            {
                "task_id": "",
                "ac_id": "",
                "strength": "ADVISORY",
                "code": f"GLOBAL_{i}",
                "message": f"全局级编译告警 #{i}",
            }
            for i in range(10)
        ])
        plan = self._make_plan_with_warnings(warnings)

        # Case A: SYS-001 keeps its 2 own warnings + 6 global warnings = cap 8; zero cross-task noise.
        ctx_sys = pack_task_context(session, bundle, sys_task, published_plan=plan)
        kept_sys = ctx_sys["acceptance_contract_compile_warnings"]
        self.assertEqual(len(kept_sys), MAX_COMPILE_WARNINGS_PER_TASK)
        self.assertEqual([w["ac_id"] for w in kept_sys[:2]], ["SYS-001-AC1", "SYS-001-AC2"])
        for w in kept_sys[2:]:
            self.assertEqual(w["task_id"], "")
            self.assertTrue(w["code"].startswith("GLOBAL_"))
        self.assertNotIn("REQ-SCN", json.dumps(kept_sys, ensure_ascii=False))
        self.assertNotIn("ART-999", json.dumps(kept_sys, ensure_ascii=False))

        # Case B: INTEG-RUNTIME drops all 42 cross-task warnings (and SYS-001 / ART-999); keeps only global (<=8).
        plan_no_global = self._make_plan_with_warnings(warnings[:43])
        ctx_integ = pack_task_context(session, bundle, integ_runtime_task, published_plan=plan_no_global)
        self.assertEqual(ctx_integ["acceptance_contract_compile_warnings"], [])

        # Direct helper sanity: non-list returns [].
        self.assertEqual(filter_compile_warnings_for_task(None, task_id="SYS-001"), [])


class _FakeCliProc:
    def __init__(self, stdout: str = '{"ok": true}') -> None:
        self._stdout = stdout
        self.returncode = 0
        self.pid = 42424

    def communicate(self, input=None, timeout=None):
        return self._stdout, ""


class TestItem31CliCompactJson(unittest.TestCase):
    def test_04_large_payload_uses_compact_json_and_round_trips_identically(self) -> None:
        # Realistic nested payload well over 22 KiB even after compact encoding.
        large_payload = {
            "task_id": "INTEG-RUNTIME",
            "files": [
                {
                    "path": f"game/src/mod_{i:02d}.gd",
                    "meta": {"lines": list(range(20)), "tags": ["runtime", "binding", f"m{i}"]},
                    "content": f"extends Node\nfunc step_{i}():\n    return {i}\n" * 8,
                }
                for i in range(90)
            ],
        }
        pretty = json.dumps(large_payload, ensure_ascii=False, indent=2)
        compact = serialize_cli_payload(large_payload)

        self.assertGreater(len(pretty.encode("utf-8")), CLI_COMPACT_JSON_THRESHOLD_BYTES)
        # Compact output has no pretty-print indentation bloat and is significantly smaller.
        self.assertNotIn("\n  ", compact)
        self.assertLess(len(compact.encode("utf-8")), len(pretty.encode("utf-8")) * 0.85)
        self.assertEqual(json.loads(compact), large_payload)

        # Verify CliLlmClient.invoke writes compact JSON into the agy-cli temp prompt file.
        captured_prompt: dict[str, str] = {}

        def fake_popen(cmd, **kwargs):
            idx = cmd.index("--add-dir")
            add_dir = Path(cmd[idx + 1])
            files = list(add_dir.glob("se_agy_prompt_*.txt"))
            self.assertEqual(len(files), 1)
            captured_prompt["text"] = files[0].read_text(encoding="utf-8")
            return _FakeCliProc('{"ok": true}')

        client = CliLlmClient(runtime="agy-cli", model="gemini-4-neon-medium")
        with tempfile.TemporaryDirectory() as tmp:
            with patch("se_llm.cli_client.resolve_cli_executable", return_value="agy.exe"), patch(
                "se_llm.cli_client.subprocess.Popen", side_effect=fake_popen
            ):
                res = client.invoke("produce", "SYS_PROMPT", large_payload, cwd=tmp)

        self.assertTrue(res.ok, res.error_message)
        marker = "输入载荷:\n"
        self.assertIn(marker, captured_prompt["text"])
        embedded_json = captured_prompt["text"].split(marker, 1)[1].strip()
        self.assertNotIn("\n  ", embedded_json)
        self.assertEqual(json.loads(embedded_json), large_payload)
        self.assertLess(len(embedded_json.encode("utf-8")), len(pretty.encode("utf-8")) * 0.85)

        # Medium-large payload (> 12 KiB pretty, <= 22 KiB compact) uses compact inline -p without temp file.
        mid_payload = {
            "task_id": "SYS-001",
            "records": [{"id": i, "vals": [1, 2, 3, 4, 5]} for i in range(180)],
        }
        mid_pretty = json.dumps(mid_payload, ensure_ascii=False, indent=2)
        self.assertGreater(len(mid_pretty.encode("utf-8")), CLI_COMPACT_JSON_THRESHOLD_BYTES)
        inline_captured: dict[str, object] = {}

        def fake_popen_inline(cmd, **kwargs):
            inline_captured["cmd"] = list(cmd)
            inline_captured["p"] = cmd[cmd.index("-p") + 1]
            return _FakeCliProc('{"ok": true}')

        with patch("se_llm.cli_client.resolve_cli_executable", return_value="agy.exe"), patch(
            "se_llm.cli_client.subprocess.Popen", side_effect=fake_popen_inline
        ):
            res_mid = client.invoke("produce", "SYS_PROMPT", mid_payload)
        self.assertTrue(res_mid.ok, res_mid.error_message)
        self.assertNotIn("--add-dir", inline_captured["cmd"])
        mid_embedded = str(inline_captured["p"]).split(marker, 1)[1].strip()
        self.assertNotIn("\n  ", mid_embedded)
        self.assertEqual(json.loads(mid_embedded), mid_payload)

        # Small payload still stays valid JSON and round-trips cleanly.
        small_payload = {"task_id": "SYS-001", "items": [1, 2, 3]}
        small_serialized = serialize_cli_payload(small_payload)
        self.assertEqual(json.loads(small_serialized), small_payload)


if __name__ == "__main__":
    unittest.main()
