"""Item 44/45 行为 parity 护栏（L2/L3 冒烟作用域、入口初始状态三方口径）。

当前状态：
a) L2 ``orchestrator/e8_receiver.py`` 与 L3 ``execution_plane/total_verify.py`` 对同一
   分组合成冒烟作用域 ``smoke_req_ids`` 的传递必须一致 —— 已共享
   ``se_contracts.integration_workspace.group_smoke_req_ids`` 单一事实源，
   ``expectedFailure`` 标记已摘除，现为常驻硬门禁；
d) web-canvas-ts / html5-web 脚手架的 replay 测试、``se_contracts/entry_contract.py``
   默认初始状态、``integ_runtime`` 提示词/AC 对入口初始状态的口径必须一致 —— 现状
   三方硬编码 ``playing``/要求特定导出（Item44 A-01/A-02、Item45 INV-11，轨道 A 本波
   已修复，``expectedFailure`` 标记已摘除，现为普通回归断言）。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from se_contracts.git_sandbox import GitSandbox
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import TaskKind

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sys_session() -> SimpleNamespace:
    task = SimpleNamespace(
        task_id="SYS-001",
        title="System 001",
        kind=TaskKind.SYS,
        owner_req="SYS-001",
        req_id="SYS-001",
        writable_paths=["game/src/systems/sys-001/"],
        acceptance_criteria=[],
        depends_on=[],
    )
    return SimpleNamespace(
        project_id="parity-proj",
        spec_version="v1.0.0",
        project_name="Parity Game",
        tech_profile=SimpleNamespace(engine_plugin_id="web-canvas-ts", runtime_harness={}),
        tasks={"SYS-001": task},
        state_events=None,
    )


def _fake_bundle() -> SimpleNamespace:
    return SimpleNamespace(
        requirements={},
        gdd={},
        canon={},
        manifest=SimpleNamespace(project_name="Parity Game"),
        master_gdd_markdown="# Parity Game\n",
    )


def _l2_expected_smoke_scope(session: SimpleNamespace, group_entry: dict) -> list:
    """Preferred source: shared helper if already sunk; otherwise L2 receiver helper."""
    try:
        from se_contracts import integration_workspace as iw

        shared = getattr(iw, "group_smoke_req_ids", None)
        if callable(shared):
            return list(shared(session, group_entry))
    except Exception:
        pass
    from orchestrator.e8_receiver import _group_smoke_req_ids

    return list(_group_smoke_req_ids(session, group_entry))


def _capture_l3_smoke_scope() -> dict:
    """Run total_verify._verify_in_worktree for a SYS group and capture run_build_and_smoke kwargs."""
    from execution_plane.total_verify import VerifyOutcome, _verify_in_worktree, main_head, run_git

    with tempfile.TemporaryDirectory(prefix="inv_parity_l3_") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        git = GitSandbox(repo)
        run_git(git, ["init", "-b", "main"])
        run_git(git, ["config", "user.email", "test@example.com"])
        run_git(git, ["config", "user.name", "Test"])
        (repo / "README.md").write_text("seed\n", encoding="utf-8")
        run_git(git, ["add", "README.md"])
        run_git(git, ["commit", "-m", "init"])
        base = main_head(git)
        workdir = root / "candidate"
        assert git.create_worktree(workdir, base)

        session = _sys_session()
        bundle = _fake_bundle()
        text = json.dumps({"req_id": "SYS-001", "states": ["ST_X"]}, ensure_ascii=False) + "\n"
        rel = "game/src/systems/sys-001/sys-001_system.json"
        file_hashes = {rel: _sha256_text(text)}
        artifacts = {
            "SYS-001": {
                "artifact_id": "SYS-001",
                "version": 1,
                "sha256": stable_json_sha256(file_hashes),
                "files": [{"path": rel, "sha256": file_hashes[rel], "text": text}],
            }
        }
        group_entry = {
            "group_id": "TG-SYS-001",
            "group_kind": "production",
            "gdd_ref": "",
            "task_ids": ["SYS-001"],
            "item_policies": {
                "SYS-001": {"write_scope": ["game/src/systems/sys-001/"], "landing": "none"}
            },
        }
        captured: dict = {}

        class _FakeBuildRecord:
            result = "PASS"
            evidence = {"note": "patched in test"}

            def model_dump(self, mode: str = "json") -> dict:
                return {"check_id": "INTEG.BUILD.SMOKE", "result": "PASS", "evidence": dict(self.evidence)}

        class _FakeManager:
            def write_contracts_to_main(self, _sess, workspace):
                return None

            def regenerate_shared_generated_files(self, _sess, workspace):
                return None

            def run_build_and_smoke(self, *args, **kwargs):
                captured.update(kwargs)
                return True, _FakeBuildRecord(), "log"

        fake_l1 = SimpleNamespace(
            passed=True,
            failed_checks=[],
            model_dump=lambda mode="json": {
                "passed": True,
                "details": {"changed_files": [rel]},
            },
        )
        l2_review = {
            "reports": {"SYS-001": {"decision": "PASS"}},
            "requirement_defects": [],
            "errors": {},
            "failures": [],
        }
        outcome = VerifyOutcome(verdict="PENDING", integration_base=base)
        try:
            with patch(
                "execution_plane.total_verify.refresh_authoritative_replay_harness",
                return_value=[],
            ), patch("execution_plane.total_verify._validate_bindings"), patch(
                "execution_plane.total_verify._ensure_scenarios", return_value={}
            ), patch(
                "execution_plane.total_verify._decode_file_bytes",
                side_effect=lambda entry, _bs: entry["text"].encode("utf-8"),
            ), patch(
                "execution_plane.total_verify.run_level1_checks", return_value=fake_l1
            ), patch("execution_plane.total_verify.GENERATED_PATHS", ()), patch(
                "execution_plane.total_verify.CONTRACT_PATHS", ()
            ), patch(
                "execution_plane.total_verify._lean_verify_enabled", return_value=False
            ), patch(
                "execution_plane.total_verify.run_l2_group_reviews", return_value=l2_review
            ):
                _verify_in_worktree(
                    _FakeManager(),
                    git,
                    workdir,
                    base,
                    session,
                    bundle,
                    group_entry=group_entry,
                    artifacts=artifacts,
                    package_sha256="c" * 64,
                    candidate_id="cand-parity",
                    qa_config=None,
                    blob_store=None,
                    manifest_payload=None,
                    remove_paths=None,
                    is_mock=True,
                    outcome=outcome,
                )
        finally:
            try:
                git.remove_worktree(workdir)
            except Exception:
                pass
        return captured


def _render_scaffold(engine_id: str) -> dict[str, str]:
    from se_contracts.tech_scaffold import build_deterministic_web_tech_scaffold

    session = SimpleNamespace(
        project_id="parity-scaffold",
        spec_version="v1.0.0",
        state_events=None,
        project_name="Parity Game",
    )
    bundle = SimpleNamespace(
        manifest=SimpleNamespace(project_name="Parity Game"),
        master_gdd_markdown="# Parity Game\n",
    )
    ctx = {
        "writable_paths": ["game/"],
        "output_contract": {"engine_plugin_id": engine_id, "required_files": []},
        "state_event_contract": {
            "states": [{"id": "ST_GAME_PHASE", "value_type": "string", "default": "READY"}],
            "events": [{"id": "EVT_WON"}],
            "inputs": [{"id": "IN_START", "req_id": "SYS-001"}],
        },
        "spec_version": "v1.0.0",
    }
    out = build_deterministic_web_tech_scaffold(session, bundle, ctx)
    return {entry["path"]: entry["content"] for entry in out["files"]}


class CrossLayerParityTests(unittest.TestCase):
    def test_limits_module_names_examples_exist(self) -> None:
        # 非 expectedFailure：注册表示例名称必须可用（属于 W0 护栏自身可用性）。
        from se_contracts.limits import get_limit

        self.assertGreater(get_limit("SMOKE_FAILURE_DETAIL_CHARS"), 0)
        self.assertGreater(get_limit("L2_QA_KEY_ENTRY_EXCERPT_CHARS"), 0)
        self.assertGreater(get_limit("INTEG_REF_PER_FILE_CHARS"), 0)
        self.assertGreater(get_limit("FEEDBACK_TOTAL_REJECTION_CHARS"), 0)

    def test_l2_l3_smoke_scope_parity(self) -> None:
        """a) 同一分组合成冒烟作用域在 L2/L3 必须一致。

        Item45 Batch 1 已将 ``group_smoke_req_ids`` 下沉至
        ``se_contracts.integration_workspace``，L2/L3 共用同一实现并传入
        ``run_build_and_smoke``；本测试为常驻绿灯硬门禁。
        """
        session = _sys_session()
        group_entry = {
            "group_id": "TG-SYS-001",
            "group_kind": "production",
            "task_ids": ["SYS-001"],
            "item_policies": {
                "SYS-001": {"write_scope": ["game/src/systems/sys-001/"], "landing": "none"}
            },
        }
        l2_scope = _l2_expected_smoke_scope(session, group_entry)
        self.assertEqual(l2_scope, ["SYS-001"])
        captured = _capture_l3_smoke_scope()
        l3_scope = captured.get("smoke_req_ids")
        self.assertEqual(
            l3_scope,
            l2_scope,
            f"L2/L3 冒烟作用域不一致：L2={l2_scope!r} L3={l3_scope!r}",
        )

    def test_entry_initial_state_contract_parity(self) -> None:
        """d) 脚手架 replay 测试 / entry_contract 默认初始态 / integ_runtime 提示词/AC 同口径。

        历史违反：Item44 A-01/A-02、Item45 INV-11 —— 脚手架 replay 测试曾硬断言
        ``entryState === "playing"`` 且强制特定导出；entry_contract 提示词曾硬编码
        “初始必须精确为 playing”；integ_runtime AC 曾硬编码
        ``data-game-state="playing"``。现状：轨道 A 已在本波修复，本断言转为常驻回归。
        """
        from se_contracts import entry_contract, integ_runtime_contract
        from execution_plane import integ_runtime

        # 1) replay 测试行为：联调按提示词改写 main.js 为薄入口或真实初始 ready 后必须可过。
        self.assertTrue(NODE, "node is required for replay parity fixture")
        for engine in ("web-canvas-ts", "html5-web"):
            files = _render_scaffold(engine)
            with tempfile.TemporaryDirectory(prefix=f"inv_entry_{engine}_") as tmp:
                game = Path(tmp) / "game"
                for rel, content in files.items():
                    fp = Path(tmp) / rel
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(content, encoding="utf-8", newline="\n")

                # 薄入口（只保留一个普通导出，无 createGameHost/createRuntimeCore/startGame）
                (game / "src" / "main.js").write_text(
                    "export const booted = true;\n", encoding="utf-8", newline="\n"
                )
                proc = subprocess.run(
                    [NODE, "--test", str(game / "tests" / "replay.test.mjs")],
                    cwd=str(game),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"{engine} 薄入口 main.js 被 replay 测试拒绝:\n{proc.stdout}\n{proc.stderr}",
                )

                # 真实初始状态 ready 的 host（state_events 派生可能得出 ready）
                ready_host = (
                    "export function mountHost() { return {}; }\n"
                    "export function createGameHost() {\n"
                    "  return {\n"
                    "    store: {\n"
                    "      state: { entryState: \"ready\" },\n"
                    "      stepFrame() { return { tick: 1 }; },\n"
                    "    },\n"
                    "  };\n"
                    "}\n"
                )
                (game / "src" / "main.js").write_text(ready_host, encoding="utf-8", newline="\n")
                proc2 = subprocess.run(
                    [NODE, "--test", str(game / "tests" / "replay.test.mjs")],
                    cwd=str(game),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(
                    proc2.returncode,
                    0,
                    f"{engine} 初始 ready 的 host 被 replay 测试拒绝:\n{proc2.stdout}\n{proc2.stderr}",
                )

        # 2) entry_contract 与 integ_runtime 提示词/AC 不得再把初始状态硬编码为 playing，
        #    且必须体现从契约/声明派生初始状态的口径。
        html_prompt = entry_contract.html_entry_contract_prompt()
        self.assertNotIn("初始必须精确为 playing", html_prompt)
        ec_source = Path(entry_contract.__file__).read_text(encoding="utf-8", errors="replace")
        self.assertTrue(
            any(
                token in ec_source
                for token in ("state_events", "state_event_contract", "initial_state", "expected_initial")
            ),
            "entry_contract 未体现从 state_events/SYS 声明派生入口初始状态",
        )
        params = {
            "engine": "web-canvas-ts",
            "engine_family": "web",
            "system_req_ids": [],
            "narrative_req_ids": [],
            "art_req_ids": [],
            "audio_req_ids": [],
        }
        derive_re = re.compile(
            r"(state_event|ST_GAME_STATE|SYS|声明|派生|初始状态|entry_contract|ENTRY_|expected_initial)"
        )
        for module in (integ_runtime_contract, integ_runtime):
            acs = module.acceptance_criteria_for(params)
            ac3 = next((a["text"] for a in acs if str(a["ac_id"]).endswith("AC3")), "")
            self.assertNotIn(
                'data-game-state="playing"',
                ac3,
                f"{module.__name__} AC3 仍硬编码入口初始状态 playing",
            )
            self.assertRegex(
                ac3,
                derive_re,
                f"{module.__name__} AC3 未声明入口初始状态与契约/声明同源",
            )

        # 3) default_html_cases 的默认初始状态必须落在共享状态词表内。
        try:
            cases = entry_contract.default_html_cases()
        except TypeError:
            cases = []
        if cases:
            before = cases[0]["steps"][0]["before"]
            self.assertIn(before, entry_contract.ENTRY_STATES)

    def test_dual_web_smoke_runners_cover_replay_and_scenarios_parity(self) -> None:
        """e) web-canvas-ts 与 html5-web 冒烟测试执行器必须同时覆盖 replay.test.mjs、YAML 场景与 SE_SMOKE_REQ_IDS。"""
        wcts = (ROOT / "se_contracts" / "templates" / "web_canvas_ts_run_tests.mjs").read_text(encoding="utf-8")
        html5 = (ROOT / "se_contracts" / "templates" / "run_smoke_tests.mjs").read_text(encoding="utf-8")
        for label, src in (("web_canvas_ts_run_tests.mjs", wcts), ("run_smoke_tests.mjs", html5)):
            self.assertIn("replay.test.mjs", src, f"{label} 缺少 tests/replay.test.mjs 覆盖")
            self.assertIn("scenario_replay.mjs", src, f"{label} 缺少 scenario_replay.mjs 场景回放覆盖")
            self.assertIn("SE_SMOKE_REQ_IDS", src, f"{label} 缺少 SE_SMOKE_REQ_IDS 作用域隔离")


class LegacyRuntimeCleanupParityTests(unittest.TestCase):
    def test_integ_runtime_legacy_project_constants_and_hints_removed(self) -> None:
        """Batch 4a: 顶层西游硬编码常量/遗留 SYS 反驳/领域提示已彻底移除并保持 L2/L3 同源。"""
        from se_contracts import context, integ_runtime_contract, level2_qa
        from execution_plane import integ_runtime

        for module in (integ_runtime_contract, integ_runtime):
            for name in (
                "ACCEPTANCE_CRITERIA",
                "PRODUCE_RULES",
                "REVIEW_NOTE",
                "REAL_SYSTEM_DECLARATIONS",
                "SCOPE_OVERRIDE",
                "GUIDANCE_NOTE",
            ):
                self.assertFalse(hasattr(module, name), f"{module.__name__} 仍残留 {name}")
        self.assertEqual(integ_runtime.WRITE_SCOPE, integ_runtime_contract.WRITE_SCOPE)
        self.assertEqual(
            integ_runtime.build_task(["SYS-001"]).guidance_notes,
            integ_runtime_contract.build_runtime_integration_task(["SYS-001"]).guidance_notes,
        )
        self.assertFalse(hasattr(level2_qa, "SYS_QA_GUIDANCE"))
        self.assertFalse(hasattr(level2_qa, "get_sys_rebuttal_metrics"))
        self.assertFalse(hasattr(context, "_FRAME_PRIORITY_SEMANTICS_HINT"))
        self.assertFalse(hasattr(context, "_CONTRACT_ACTION_EVENT_MAPPING_HINTS"))
        self.assertEqual(
            context.contract_hints_for(
                {"ST_WATER_CURSE_STAGE", "ST_COURT_SUSPICION"},
                None,
            ),
            {},
        )


if __name__ == "__main__":
    unittest.main()
