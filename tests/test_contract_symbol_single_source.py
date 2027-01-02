"""L2-5 回归：契约 ID 白名单与内部符号键分开判定，提示与真实契约单一数据源。

覆盖：
1. contract_id_whitelist 是 allowed_contract_ids 与提示示例 ID 的唯一来源；
2. 真实 fixture 的所有任务提示都不出现未声明契约 ID（不再有 ST_CURSE_LOCKED 幻影状态）；
3. submittedEvidence/currentDay/phase/final_state 等合法内部键不被当成契约 ID 拒绝；
4. 真实未声明的 ST_/EVT_/IN_ 仍被识别为 unknown-contract-id（含紧贴中文的写法）；
5. 上下文提示零项目特判：不注入硬编码项目的领域提示/动作映射，只使用真实契约
   ID 与 requirement/ADR 数据；无通用提示时安全返回空映射。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from execution_plane import StandaloneExecutionRuntime
from se_contracts.context import (
    build_output_contract,
    build_symbol_rule,
    classify_contract_symbol,
    collect_unknown_contract_references,
    contract_hints_for,
    contract_id_whitelist,
    find_contract_identifiers,
    find_unknown_contract_ids,
    flatten_contract_ids,
    is_contract_identifier,
    pack_task_context,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
GHOST_IDS = (
    "ST_CURSE_LOCKED",
    "IN_EXAMPLE",
    "ST_EXAMPLE",
    "EVT_EXAMPLE_DONE",
    "IN_EXAMPLE_RESET",
    "IN_SWITCH_NARRATOR",
    "ST_CASE_OPEN",
    "EVT_CASE_OPENED",
)


class TestContractSymbolSingleSource(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="l25_contract_")
        rt = StandaloneExecutionRuntime(
            {"state_root": str(Path(cls._tmp.name) / "l3_state")},
            base_dir=ROOT,
            force_mock=False,
        )
        cls.session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        cls.bundle = rt._bundles[PROJECT]

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _pack(self, task_id: str):
        return pack_task_context(self.session, self.bundle, self.session.tasks[task_id])

    # ---- 1. 单一数据源 -------------------------------------------------
    def test_whitelist_is_read_from_real_contract(self) -> None:
        contract = self.session.state_events
        whitelist = contract_id_whitelist(contract)
        self.assertEqual(whitelist["states"], [s.id for s in contract.states])
        self.assertEqual(whitelist["events"], [e.id for e in contract.events])
        self.assertEqual(whitelist["inputs"], [i.id for i in contract.inputs])
        self.assertEqual(
            set(whitelist["states"]),
            {"ST_WATER_CURSE_STAGE", "ST_COURT_SUSPICION"},
        )
        self.assertNotIn("ST_CURSE_LOCKED", flatten_contract_ids(whitelist))

    def test_whitelist_accepts_plain_dict_and_dedupes(self) -> None:
        whitelist = contract_id_whitelist(
            {
                "states": [{"id": "ST_A"}, "ST_A", "ST_B"],
                "events": [{"id": "EVT_E"}],
                "inputs": [],
            }
        )
        self.assertEqual(
            whitelist,
            {"states": ["ST_A", "ST_B"], "events": ["EVT_E"], "inputs": []},
        )
        self.assertEqual(contract_id_whitelist(None), {"states": [], "events": [], "inputs": []})

    def test_allowed_contract_ids_equals_whitelist_in_packed_sys_prompt(self) -> None:
        ctx = self._pack("SYS-001")
        whitelist = contract_id_whitelist(self.session.state_events)
        self.assertEqual(ctx["output_contract"]["allowed_contract_ids"], whitelist)
        self.assertLessEqual(
            set(find_contract_identifiers(json.dumps(ctx["output_contract"], ensure_ascii=False))),
            flatten_contract_ids(whitelist),
        )

    # ---- 2. 提示不出现不存在的契约 ---------------------------------------
    def test_real_fixture_prompts_never_mention_undeclared_contract_ids(self) -> None:
        allowed = flatten_contract_ids(contract_id_whitelist(self.session.state_events))
        for task_id, task in self.session.tasks.items():
            ctx = pack_task_context(self.session, self.bundle, task)
            hits = collect_unknown_contract_references(ctx, allowed)
            self.assertEqual(hits, [], f"{task_id} 提示含未声明契约 ID：{hits}")
        for task_id in ("TECH-001", "SYS-001"):
            text = json.dumps(self._pack(task_id), ensure_ascii=False)
            for ghost in GHOST_IDS:
                self.assertNotIn(ghost, text, f"{task_id} 提示不应出现 {ghost}")

    def test_real_fixture_prompt_is_contract_driven_without_legacy_domain_hints(self) -> None:
        allowed = flatten_contract_ids(contract_id_whitelist(self.session.state_events))
        tech_ctx = self._pack("TECH-001")
        req = tech_ctx["requirement"]
        self.assertNotIn("frame_priority_semantics", req)
        self.assertNotIn("contract_action_event_mapping", req)
        mentioned = set(find_contract_identifiers(json.dumps(tech_ctx, ensure_ascii=False)))
        self.assertLessEqual(mentioned, set(allowed), sorted(mentioned - set(allowed)))
        # 其它工种不注入 TECH 领域提示
        for task_id in ("SYS-001", "NAR-001"):
            if task_id in self.session.tasks:
                other_req = self._pack(task_id)["requirement"]
                self.assertNotIn("contract_action_event_mapping", other_req)

    def test_hints_are_generic_zero_pollution(self) -> None:
        from se_contracts import context as context_module

        self.assertFalse(hasattr(context_module, "_FRAME_PRIORITY_SEMANTICS_HINT"))
        self.assertFalse(hasattr(context_module, "_CONTRACT_ACTION_EVENT_MAPPING_HINTS"))
        custom = {"states": ["ST_A"], "events": ["EVT_B"], "inputs": ["IN_C"]}
        self.assertEqual(contract_hints_for(custom), {})
        self.assertEqual(contract_hints_for(set()), {})
        self.assertEqual(contract_hints_for(None), {})
        allow_all = flatten_contract_ids(contract_id_whitelist(self.session.state_events))
        self.assertEqual(contract_hints_for(allow_all), {})
        self.assertEqual(contract_hints_for(["IN_ADVANCE_PHASE_SWITCH_PHASE"]), {})

    # ---- 3. 合法内部键不被误拒 ------------------------------------------
    def test_internal_symbol_keys_are_not_contract_ids(self) -> None:
        allowed = flatten_contract_ids(contract_id_whitelist(self.session.state_events))
        internal_keys = (
            "submittedEvidence",
            "currentDay",
            "phase",
            "final_state",
            "initial_state",
            "states",
            "events",
            "inputs",
            "st_lowercase",
            "ST_lowercase",
            "In_NotContract",
        )
        for key in internal_keys:
            self.assertFalse(is_contract_identifier(key), key)
            self.assertEqual(classify_contract_symbol(key, allowed), "internal-key", key)
            self.assertEqual(find_contract_identifiers(key), [], key)
            self.assertEqual(find_unknown_contract_ids(f'{{"{key}": 1}}', allowed), [], key)
        payload = {
            "state": {
                "submittedEvidence": {"genuine": True},
                "currentDay": 3,
                "phase": "curfew",
                "final_state": {"ST_WATER_CURSE_STAGE": 0, "submittedEvidence": []},
            },
            "internal": ["submittedEvidence", "currentDay", "phase", "final_state"],
        }
        self.assertEqual(collect_unknown_contract_references(payload, allowed), [])
        self.assertEqual(classify_contract_symbol("ST_WATER_CURSE_STAGE", allowed), "allowed-contract-id")

    def test_symbol_rule_separates_internal_keys_from_contract_whitelist(self) -> None:
        rule = build_symbol_rule()
        for key in ("submittedEvidence", "currentDay", "phase", "final_state"):
            self.assertIn(key, rule)
        self.assertIn("分开判定", rule)
        self.assertIn("不在 allowed_contract_ids 白名单校验范围内", rule)
        self.assertIn("严禁", rule)
        for ghost in GHOST_IDS:
            self.assertNotIn(ghost, rule)
        # 产物契约与共享函数同源（不是各写一份文案）
        sys_contract = build_output_contract(self.session.tasks["SYS-001"], "html5-web")
        self.assertEqual(sys_contract["symbol_rule"], rule)
        packed = self._pack("SYS-001")["output_contract"]
        self.assertEqual(packed["symbol_rule"], build_symbol_rule())

    # ---- 4. 真实未声明契约 ID 仍被拒 ------------------------------------
    def test_real_undeclared_contract_ids_are_still_rejected(self) -> None:
        allowed = flatten_contract_ids(contract_id_whitelist(self.session.state_events))
        for ghost in ("ST_CURSE_LOCKED", "EVT_FAKE_DONE", "IN_NOT_DECLARED", "ST_WATER"):
            self.assertTrue(is_contract_identifier(ghost), ghost)
            self.assertEqual(classify_contract_symbol(ghost, allowed), "unknown-contract-id", ghost)
            self.assertEqual(find_unknown_contract_ids(f"use({ghost})", allowed), [ghost])
        # 紧贴中文的契约 ID 也必须命中（ASCII 边界，snake 的 \b 会漏）
        self.assertEqual(
            find_unknown_contract_ids("使用ST_CURSE_LOCKED标记破咒", allowed),
            ["ST_CURSE_LOCKED"],
        )
        self.assertEqual(find_unknown_contract_ids("使用ST_WATER_CURSE_STAGE标记", allowed), [])
        hits = collect_unknown_contract_references(
            {"state": {"ghost": "使用ST_CURSE_LOCKED标记"}, "list": ["EVT_FAKE_DONE"]},
            allowed,
        )
        self.assertIn({"path": "state.ghost", "id": "ST_CURSE_LOCKED"}, hits)
        self.assertIn({"path": "list[0]", "id": "EVT_FAKE_DONE"}, hits)
        self.assertEqual(classify_contract_symbol("ST_CURSE_LOCKED", {"ST_A"}), "unknown-contract-id")

    # ---- 5. 输出契约示例与白名单同源 -------------------------------------
    def test_output_contract_examples_come_only_from_supplied_whitelist(self) -> None:
        task = self.session.tasks["SYS-001"]
        custom = {
            "states": ["ST_ALPHA"],
            "events": ["EVT_BETA", "EVT_GOLD"],
            "inputs": ["IN_ONE", "IN_TWO"],
        }
        contract = build_output_contract(task, "html5-web", allowed_contract_ids=custom)
        text = json.dumps(
            {
                "transitions_rule": contract["transitions_rule"],
                "contract_id_array_rule": contract["contract_id_array_rule"],
            },
            ensure_ascii=False,
        )
        tokens = set(find_contract_identifiers(text))
        self.assertTrue(tokens)
        self.assertLessEqual(tokens, flatten_contract_ids(custom))
        for expected in ("ST_ALPHA", "EVT_BETA", "IN_ONE", "IN_TWO"):
            self.assertIn(expected, text)
        for ghost in GHOST_IDS + ("ST_WATER_CURSE_STAGE", "ST_COURT_SUSPICION"):
            self.assertNotIn(ghost, text)
        self.assertIn('"when_state":{"ST_ALPHA":{"lt":3}}', contract["transitions_rule"])
        self.assertIn('"on_input":"IN_ONE"', contract["transitions_rule"])
        self.assertIn('"on_input":"IN_TWO"', contract["transitions_rule"])
        self.assertIn('"emit_events":["EVT_BETA"]', contract["transitions_rule"])
        self.assertIn('"states": ["ST_ALPHA"]', contract["contract_id_array_rule"])

    def test_builtin_contract_examples_are_real_declared_ids(self) -> None:
        task = self.session.tasks["SYS-001"]
        whitelist = contract_id_whitelist(self.session.state_events)
        contract = build_output_contract(task, "html5-web", allowed_contract_ids=whitelist)
        text = contract["transitions_rule"] + contract["contract_id_array_rule"]
        tokens = set(find_contract_identifiers(text))
        self.assertTrue(tokens)
        self.assertLessEqual(tokens, flatten_contract_ids(whitelist))
        for ghost in GHOST_IDS:
            self.assertNotIn(ghost, text)

    def test_without_whitelist_examples_use_non_contract_placeholders(self) -> None:
        task = self.session.tasks["SYS-001"]
        contract = build_output_contract(task, "html5-web")
        text = contract["transitions_rule"] + contract["contract_id_array_rule"]
        # 占位符不符合 ST_/EVT_/IN_ + 全大写字母数字 的契约 ID 形态，不会被误当真实契约
        self.assertEqual(find_contract_identifiers(text), [])
        self.assertIn("IN_<输入ID>", text)
        self.assertIn("ST_<状态ID>", text)
        self.assertEqual(find_unknown_contract_ids(text, {"ST_A"}), [])
        self.assertFalse(any(ghost in text for ghost in GHOST_IDS))

    def test_scenario_vocabulary_keeps_actions_and_mentions_save_load(self) -> None:
        contract = build_output_contract(self.session.tasks["SYS-001"], "html5-web")
        vocab = contract["scenario_vocabulary"]
        for needle in (
            "scenario/v1",
            "{input: 'IN_*'}",
            "{inject_event: 'EVT_*'}",
            "{op: 'save', slot: '...'}",
            "{op: 'load', slot: '...'}",
            "mode",
        ):
            self.assertIn(needle, vocab)
        # 存读档协议不引入新的契约 ID 形态，仍不产生未声明契约引用
        self.assertEqual(find_contract_identifiers(vocab), [])
        # 与 L2-3 协同：动作级 mode 语义仍由 transitions_rule 承载
        self.assertIn("mode", contract["transitions_rule"])

    # ---- 6. L1 守卫与共享识别/白名单一致 --------------------------------
    def test_l1_guard_rejects_cjk_adjacent_ghost_contract_id(self) -> None:
        from se_contracts.level1 import run_level1_checks
        from se_contracts.schemas import ArtifactManifest

        task = self.session.tasks["SYS-001"]
        rel = "game/src/systems/sys-001/sys-001_system.json"
        allowed = flatten_contract_ids(contract_id_whitelist(self.session.state_events))
        self.assertIn("ST_WATER_CURSE_STAGE", allowed)
        with tempfile.TemporaryDirectory(prefix="l25_l1_") as tmp:
            root = Path(tmp)
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)

            def closed_check(content: str):
                target.write_text(content, encoding="utf-8")
                report = run_level1_checks(
                    self.session,
                    self.bundle,
                    task,
                    ArtifactManifest(task_id=task.task_id, attempt=1),
                    root,
                    [rel],
                    is_mock_mode=True,
                )
                record = next(
                    r for r in report.check_records if r.check_id == "CONTRACT.ID.CLOSED"
                )
                return report, record

            # 旧 \b 正则会漏掉紧贴中文的幽灵 ID；共享 ASCII 边界识别必须让 L1 真正拒绝。
            report, record = closed_check(
                json.dumps({"note": "使用ST_CURSE_LOCKED标记破咒"}, ensure_ascii=False)
            )
            self.assertFalse(report.passed)
            self.assertEqual(record.result, "FAIL")
            self.assertEqual(
                record.evidence["unknown_ids"],
                [{"path": rel, "identifier": "ST_CURSE_LOCKED"}],
            )
            self.assertTrue(
                any("ST_CURSE_LOCKED" in msg for msg in report.failed_checks),
                report.failed_checks,
            )

            # 同一写法下，白名单内的真实契约 ID 不被误拒。
            _report_ok, record_ok = closed_check(
                json.dumps({"note": "使用ST_WATER_CURSE_STAGE标记"}, ensure_ascii=False)
            )
            self.assertEqual(record_ok.result, "PASS")
            self.assertEqual(record_ok.evidence["unknown_ids"], [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
