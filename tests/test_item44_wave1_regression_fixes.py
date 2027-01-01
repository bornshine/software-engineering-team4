"""Item44 Wave1 regression fixes:
- F1: auto-derived release contract legacy html_cases binding compatibility
  (only frozen legacy auto profile; human/explicit contracts and substantive
  drift remain rejected).
- F2a: real-entry bounded event-pumping readiness wait (no fixed 0.6s sleep
  starving Fetch.requestPaused).
- F2b: wait_ms pacing applies between repeated browser actions; AC/prompt
  explicitly require repeated game-start clicks to reach terminal state within
  <=64 real-rule steps.
- F3: legacy framework styles.css template refreshed via content-hash whitelist
  while AI/user-edited styles are never overwritten.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from execution_plane import html_release_entry
from execution_plane.html_release_entry import _browser_executable, run_html_entry
from execution_plane.release_contract import BrowserCase, ReleaseContract
from se_contracts import entry_contract
from se_contracts import integ_runtime_contract
from se_contracts import tech_scaffold
from se_contracts.hashing import stable_json_sha256


def _contract_config(**overrides):
    config = {
        "project_id": "item44-compat-fixture",
        "spec_version": "v1",
        "approval_id": "auto-g2-aaaaaaaaaaaa",
        "plan_sha256": "a" * 64,
        "scenario_files": {},
        "scenario_sha256": stable_json_sha256({}),
        "required_groups": ["TG-BOOTSTRAP-TECH"],
        "optional_groups": [],
        "engine": "web-canvas-ts",
        "html_cases": [{
            "id": "real-entry-outcome",
            "steps": [
                {
                    "id": "click-game-start",
                    "click": '[data-testid="game-start"]',
                    "selector": '[data-testid="game-state"]',
                    "attribute": "data-game-state",
                    "before": "ready",
                    "after": "playing",
                },
                {
                    "id": "repeat-game-start-outcome",
                    "click": '[data-testid="game-start"]',
                    "selector": '[data-testid="game-state"]',
                    "attribute": "data-game-state",
                    "before": "playing",
                    "after": "won",
                    "repeat": 64,
                    "stop_when_after": True,
                    "outcome": "win",
                },
            ],
        }],
        "contract_source": "auto_derived_from_approved_plan",
    }
    config.update(overrides)
    return config


class AutoContractLegacyBindingCompatTests(unittest.TestCase):
    def _legacy_binding(self, base_contract):
        dump = base_contract.model_dump(mode="json")
        dump["html_cases"] = entry_contract.default_html_cases()
        legacy_contract = ReleaseContract.model_validate(dump)
        self.assertNotEqual(
            legacy_contract.identity["contract_sha256"],
            base_contract.identity["contract_sha256"],
        )
        return legacy_contract.identity

    def test_auto_contract_accepts_frozen_legacy_html_cases_only(self):
        contract = ReleaseContract.model_validate(_contract_config())
        binding = self._legacy_binding(contract)
        self.assertTrue(contract.binding_matches(binding))
        self.assertFalse(contract.binding_matches_current(binding))
        self.assertEqual(
            contract.auto_legacy_binding_profile(binding),
            "auto_html_cases_default_single_click_v1",
        )
        # Exact current binding still reports exact (no legacy profile).
        self.assertTrue(contract.binding_matches_current(contract.identity))
        self.assertIsNone(contract.auto_legacy_binding_profile(contract.identity))

    def test_label_drift_with_legacy_html_cases_profile_still_matches(self):
        contract = ReleaseContract.model_validate(_contract_config())
        dump = contract.model_dump(mode="json")
        dump["approval_id"] = "auto-g2-old-label"
        dump["html_cases"] = entry_contract.default_html_cases()
        old_binding = ReleaseContract.model_validate(dump).identity
        self.assertTrue(contract.binding_matches(old_binding))
        self.assertEqual(
            contract.auto_legacy_binding_profile(old_binding),
            "auto_html_cases_default_single_click_v1",
        )

    def test_explicit_operator_contract_never_uses_legacy_compat(self):
        explicit = ReleaseContract.model_validate(_contract_config(contract_source=None))
        binding = self._legacy_binding(explicit)
        self.assertFalse(explicit.binding_matches(binding))
        self.assertFalse(explicit.binding_matches_current(binding))
        self.assertIsNone(explicit.auto_legacy_binding_profile(binding))

    def test_custom_html_cases_and_substantive_drift_rejected(self):
        contract = ReleaseContract.model_validate(_contract_config())
        legacy_dump = contract.model_dump(mode="json")
        legacy_dump["html_cases"] = entry_contract.default_html_cases()
        # Arbitrary custom html_cases is not the frozen legacy profile.
        custom_dump = dict(legacy_dump)
        custom_dump["html_cases"] = [{
            "id": "real-entry-outcome",
            "steps": [{
                "id": "click-game-start",
                "click": "#other",
                "selector": "#state",
                "before": "playing", "after": "won", "outcome": "win",
            }],
        }]
        custom_binding = ReleaseContract.model_validate(custom_dump).identity
        self.assertFalse(contract.binding_matches(custom_binding))
        # Substantive field drift (required groups) with a legacy binding fails.
        legacy_binding = ReleaseContract.model_validate(legacy_dump).identity
        drifted = ReleaseContract.model_validate(_contract_config(
            required_groups=["TG-BOOTSTRAP-TECH", "TG-EXTRA"]
        ))
        self.assertFalse(drifted.binding_matches(legacy_binding))
        self.assertIsNone(drifted.auto_legacy_binding_profile(legacy_binding))
        # Tampered binding hash rejected.
        forged = dict(legacy_binding)
        forged["contract_sha256"] = "0" * 64
        self.assertFalse(contract.binding_matches(forged))


class BrowserRepeatWaitAndReadinessTests(unittest.TestCase):
    def test_wait_ms_paces_every_repeat_action_not_only_after_loop(self):
        events = []

        class _FakePage:
            errors = []
            failed_requests = []
            fetched_audio_urls = []

            def wait_ready(self):
                events.append(("wait_ready",))

            def call(self, method, **params):
                events.append(("call", method))
                return {}

            def wait_runtime_settled(self):
                events.append(("settle",))

            def observe(self, step, expected):
                events.append(("observe", step.id, expected))

            def click(self, selector):
                events.append(("click", selector))

            def state_reached(self, step, timeout=0.15):
                return False

            def drain_events(self):
                events.append(("drain",))

        page = _FakePage()

        @contextmanager
        def _fake_session(*args, **kwargs):
            yield page, "http://127.0.0.1:9"

        def _fake_sleep(seconds):
            events.append(("sleep", round(float(seconds), 3)))

        case = BrowserCase.model_validate({
            "id": "paced-repeat",
            "steps": [{
                "id": "repeat-click",
                "click": "#btn",
                "selector": "#state",
                "before": "playing",
                "after": "playing",
                "repeat": 3,
                "wait_ms": 40,
            }],
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game").mkdir(parents=True)
            (root / "game" / "index.html").write_text("<html></html>", encoding="utf-8")
            with (
                patch.object(html_release_entry, "_open_html_session", _fake_session),
                patch.object(html_release_entry.time, "sleep", _fake_sleep),
            ):
                completed = run_html_entry(root, [case], browser_executable="fake")
        self.assertEqual(completed[0]["case"], "paced-repeat")
        actions = [ev[0] for ev in events]
        self.assertIn("settle", actions)
        # One click + one wait_ms sleep per repeat action, in order.
        click_sleep = [
            (ev[0], ev[1] if ev[0] != "click" else "") for ev in events
            if ev[0] in ("click", "sleep")
        ]
        self.assertEqual(
            [kind for kind, _ in click_sleep],
            ["click", "sleep", "click", "sleep", "click", "sleep"],
        )
        self.assertTrue(all(val == 0.04 for kind, val in click_sleep if kind == "sleep"))

    def test_run_html_entry_uses_bounded_settle_wait_not_fixed_sleep(self):
        import inspect

        source = inspect.getsource(html_release_entry.run_html_entry)
        self.assertIn("wait_runtime_settled()", source)
        self.assertNotIn("time.sleep(0.6)", source)
        settle_source = inspect.getsource(
            html_release_entry._BrowserPage.wait_runtime_settled
        )
        async_source = inspect.getsource(html_release_entry._BrowserPage.evaluate_async)
        self.assertIn("awaitPromise", async_source)
        self.assertIn("evaluate_async", settle_source)
        self.assertIn("evaluate", settle_source)
        self.assertIn("_pending_requests", settle_source)

    def test_async_bootstrap_click_ready_with_real_browser(self):
        try:
            browser = _browser_executable(None)
        except RuntimeError as exc:
            self.skipTest(str(exc))
        index_html = """<!doctype html>
<html><head><meta charset="utf-8" /><style>
#game-canvas { display:block; width:320px; height:180px; }
</style></head><body>
<button data-testid="game-start" type="button">开始</button>
<output data-testid="game-state" data-game-state="playing">playing</output>
<canvas id="game-canvas" width="320" height="180"></canvas>
<script>
const stateNode = document.querySelector('[data-testid="game-state"]');
fetch('./assets/config.json').then((r) => r.json()).then(() => {
  document.querySelector('[data-testid="game-start"]').addEventListener('click', () => {
    stateNode.dataset.gameState = 'won';
    stateNode.textContent = 'won';
  });
});
</script>
</body></html>
"""
        cases = [BrowserCase.model_validate(c) for c in entry_contract.default_html_cases()]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "assets").mkdir(parents=True)
            (game / "index.html").write_text(index_html, encoding="utf-8")
            (game / "assets" / "config.json").write_text('{"ok": true}', encoding="utf-8")
            # Repeated runs guard against the old fixed-sleep Fetch starvation race.
            for _ in range(3):
                completed = run_html_entry(
                    root, cases, browser_executable=browser, verify_playability=False
                )
                self.assertEqual(completed[0]["outcome"], "win")

    def test_wait_ms_between_repeats_with_real_browser(self):
        try:
            browser = _browser_executable(None)
        except RuntimeError as exc:
            self.skipTest(str(exc))
        index_html = """<!doctype html>
<html><head><meta charset="utf-8" /></head><body>
<button id="btn" type="button">开始</button>
<output id="state" data-game-state="playing">playing</output>
<script>
const btn = document.getElementById('btn');
const state = document.getElementById('state');
let last = 0, count = 0, tooFast = false;
btn.addEventListener('click', () => {
  const now = performance.now();
  if (last > 0 && now - last < 50) { tooFast = true; return; }
  last = now;
  if (tooFast) return;
  count += 1;
  if (count >= 3) {
    state.setAttribute('data-game-state', 'won');
    state.textContent = 'won';
  }
});
</script>
</body></html>
"""
        case = BrowserCase.model_validate({
            "id": "spaced-repeat",
            "steps": [{
                "id": "repeat-three",
                "click": "#btn",
                "selector": "#state",
                "attribute": "data-game-state",
                "before": "playing",
                "after": "won",
                "repeat": 3,
                "wait_ms": 80,
                "outcome": "win",
            }],
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            game.mkdir(parents=True)
            (game / "index.html").write_text(index_html, encoding="utf-8")
            completed = run_html_entry(
                root, [case], browser_executable=browser, verify_playability=False
            )
            self.assertEqual(completed[0]["outcome"], "win")


class LegacyStylesManagedRefreshTests(unittest.TestCase):
    def _legacy_styles(self) -> str:
        current = tech_scaffold._render_styles_css()
        legacy = current.replace(
            "  width: auto;\n  max-width: 100%;\n  max-height: calc(100vh - 220px);\n",
            "  width: 100%;\n  max-width: 960px;\n",
            1,
        )
        self.assertNotEqual(legacy, current)
        self.assertIn(
            tech_scaffold.template_text_sha256(legacy),
            tech_scaffold.LEGACY_STYLES_CSS_TEMPLATE_SHA256,
        )
        return legacy

    def test_legacy_styles_refreshed_and_custom_styles_preserved(self):
        legacy = self._legacy_styles()
        current = tech_scaffold._render_styles_css()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            styles = workspace / "game" / "styles.css"
            styles.parent.mkdir(parents=True, exist_ok=True)
            styles.write_text(legacy, encoding="utf-8", newline="\n")
            refreshed = tech_scaffold.refresh_managed_scaffold_files(
                workspace, initial_state="ready"
            )
            self.assertIn("game/styles.css", refreshed)
            self.assertEqual(
                tech_scaffold.normalize_template_text(styles.read_text(encoding="utf-8")),
                tech_scaffold.normalize_template_text(current),
            )
            # AI/user edited styles must never be overwritten.
            custom = current + "\n/* custom game style */\n"
            styles.write_text(custom, encoding="utf-8", newline="\n")
            refreshed_again = tech_scaffold.refresh_managed_scaffold_files(
                workspace, initial_state="ready"
            )
            self.assertNotIn("game/styles.css", refreshed_again)
            self.assertEqual(styles.read_text(encoding="utf-8"), custom)


class RepeatToTerminalContractTextTests(unittest.TestCase):
    def test_entry_prompt_and_integ_ac_carry_repeat_to_terminal_rule(self):
        self.assertIn(
            "≤64", entry_contract.HTML_REPEAT_TO_TERMINAL_REQUIREMENT
        )
        self.assertIn(
            "不得硬写", entry_contract.HTML_REPEAT_TO_TERMINAL_REQUIREMENT
        )
        prompt = entry_contract.html_entry_contract_prompt("ready")
        for token in ("≤64", "不得硬写", "won/lost", "重复点击"):
            self.assertIn(token, prompt)
        self.assertIn(
            entry_contract.HTML_REPEAT_TO_TERMINAL_REQUIREMENT,
            integ_runtime_contract.HTML_PLAYABILITY_PROBE_CONTRACT,
        )
        params = {
            "engine": "web-canvas-ts",
            "engine_family": "html",
            "engine_plugin_id": "web-canvas-ts",
            "system_req_ids": ["SYS-101"],
            "narrative_req_ids": [],
            "art_req_ids": [],
            "audio_req_ids": [],
            "event_ids": ["EVT_START"],
            "write_scope": ["game/src/main.js", "game/index.html"],
            "required_files": [
                "game/src/main.js", "game/index.html",
                "game/tests/integration/runtime_integration.test.mjs",
                "game/tests/integration/main_dom_smoke.test.mjs",
            ],
        }
        from execution_plane import integ_runtime as l3_integ

        l3_acs = l3_integ.acceptance_criteria_for(params)
        l3_rules = l3_integ.produce_rules_for(params)
        l2_acs = integ_runtime_contract.acceptance_criteria_for(params)
        self.assertEqual(l2_acs, l3_acs)
        ac3 = next(a["text"] for a in l3_acs if a["ac_id"].endswith("AC3"))
        self.assertIn("≤64", ac3)
        self.assertIn("不得硬写", ac3)
        self.assertIn("≤64", l3_rules)
        self.assertIn("不得硬写", l3_rules)


class StaticInitialStateContractTests(unittest.TestCase):
    STATE_EVENTS_READY = json.dumps({
        "states": [{
            "id": "ST_GAME_PHASE",
            "value_type": "enum(READY|PLAYING|WON|LOST)",
        }]
    })

    def _files(self, *, attrs='data-game-state="ready"', text="", main_click="won"):
        return {
            "game/index.html": (
                '<button data-testid="game-start" type="button">开始</button>'
                f"<output data-testid=\"game-state\" {attrs}>{text}</output>"
                '<script type="module" src="./src/main.js"></script>'
            ),
            "game/src/main.js": (
                "const s = document.querySelector('[data-testid=\"game-state\"]');"
                "document.querySelector('[data-testid=\"game-start\"]')"
                f".addEventListener('click', () => {{ s.dataset.gameState = '{main_click}'; }});"
            ),
            "contracts/state_events.json": self.STATE_EVENTS_READY,
        }

    def test_static_attr_matching_derived_initial_passes(self):
        errors = entry_contract.check_html_entry_contract(
            self._files(), strict_exact_state=True
        )
        self.assertEqual(errors, [])
        # Empty initial text is a legal template (filled at runtime); static
        # attribute matches the derived initial.
        errors = entry_contract.check_html_entry_contract(
            self._files(attrs='data-game-state="ready"', text=""),
            strict_exact_state=True,
        )
        self.assertEqual(errors, [])

    def test_static_attr_mismatch_with_derived_initial_rejected(self):
        errors = entry_contract.check_html_entry_contract(
            self._files(attrs='data-game-state="playing"', text="playing"),
            strict_exact_state=True,
        )
        joined = "；".join(errors)
        self.assertIn("入口静态初值与契约派生初值不一致", joined)
        self.assertIn("'playing'", joined)
        self.assertIn("'ready'", joined)
        self.assertIn("入口静态显示文本初值与契约派生初值不一致", joined)

    def test_explicit_initial_state_param_checks_static_dom(self):
        errors = entry_contract.check_html_entry_contract(
            {
                "game/index.html": (
                    '<button data-testid="game-start" type="button">开始</button>'
                    '<output data-testid="game-state" data-game-state="playing">playing</output>'
                    '<script type="module" src="./src/main.js"></script>'
                ),
                "game/src/main.js": (
                    "const s = document.querySelector('[data-testid=\"game-state\"]');"
                    "document.querySelector('[data-testid=\"game-start\"]')"
                    ".addEventListener('click', () => { s.dataset.gameState = 'won'; });"
                ),
            },
            strict_exact_state=True,
            initial_state="ready",
        )
        self.assertTrue(
            any("入口静态初值与契约派生初值不一致" in e for e in errors),
            errors,
        )

    def test_dynamic_created_state_node_and_legacy_suffix_not_misflagged(self):
        # Dynamic JS-created state node (no static node in index): no static-DOM
        # mismatch error, existing dynamic-creation contract still applies.
        dynamic_files = {
            "game/index.html": (
                '<button data-testid="game-start" type="button">开始</button>'
                '<script type="module" src="./src/main.js"></script>'
            ),
            "game/src/main.js": (
                "const s = document.createElement('output');"
                "s.setAttribute('data-testid', 'game-state');"
                "s.dataset.gameState = 'playing';"
                "document.body.appendChild(s);"
                "document.querySelector('[data-testid=\"game-start\"]')"
                ".addEventListener('click', () => { s.dataset.gameState = 'won'; });"
            ),
        }
        dynamic_errors = entry_contract.check_html_entry_contract(dynamic_files)
        self.assertFalse(
            any("入口静态初值" in e for e in dynamic_errors), dynamic_errors
        )
        # Legacy suffix on the static attr remains legal (base matches default
        # derived playing when no declarations exist) and must not add a new
        # static-mismatch error.
        suffix_errors = entry_contract.check_html_entry_contract({
            "game/index.html": (
                '<button data-testid="game-start" type="button">开始</button>'
                '<output data-testid="game-state" data-game-state="playing:day1"></output>'
                '<script type="module" src="./src/main.js"></script>'
            ),
            "game/src/main.js": (
                "const s = document.querySelector('[data-testid=\"game-state\"]');"
                "document.querySelector('[data-testid=\"game-start\"]')"
                ".addEventListener('click', () => { s.dataset.gameState = 'won:end'; });"
            ),
        })
        self.assertFalse(
            any("入口静态初值" in e or "静态显示文本" in e for e in suffix_errors),
            suffix_errors,
        )

    def test_integ_static_gate_reports_static_initial_mismatch(self):
        from execution_plane import integ_runtime

        files = [
            {
                "path": "game/index.html",
                "text": (
                    '<button data-testid="game-start" type="button">开始</button>'
                    '<output data-testid="game-state" data-game-state="playing">playing</output>'
                    '<script type="module" src="./src/main.js"></script>'
                ),
            },
            {"path": "game/src/main.js", "text": "export const x = 1;\n"},
            {"path": "game/tests/integration/runtime_integration.test.mjs", "text": ""},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs", "text": ""},
        ]
        violations = integ_runtime.static_violations(
            files,
            system_declarations=[],
            existing_declaration_texts={
                "game/src/systems/sys-001/sys-001_system.json": json.dumps(
                    {"initial_state": {"ST_GAME_PHASE": "READY"}}
                ),
            },
        )
        self.assertTrue(
            any(
                "入口静态初值与契约派生初值不一致" in v
                and "'playing'" in v and "'ready'" in v
                for v in violations
            ),
            violations,
        )


if __name__ == "__main__":
    unittest.main()
