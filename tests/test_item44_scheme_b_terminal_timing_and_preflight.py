"""Item 44 Scheme B regression tests:

- Multi-step browser cases accept any terminal state declared by
  state_events/SYS transitions (won/lost) while still failing non-terminal
  loops within the repeat budget.
- Explicit entry playback timing (G2 frozen scenario bundle ``entry_playback``
  or release contract step fields) plus a generic default per-click pacing;
  runner executes wait_before_ms/wait_ms with CDP event pumping.
- Legacy auto-derived multi-step contract bindings remain compatible via the
  frozen timing/terminal downgrade profile (explicit contracts excluded).
- Anti-cheat strict entry checks still reject direct terminal state writes.
- INTEG preflight build+smoke runs the same WorkspaceManager helper before
  approval, records precise build/test failures, and produces reusable
  evidence keyed by base commit + candidate files + commands + scenarios.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from execution_plane.html_release_entry import (
    _browser_case_timeout_seconds,
    _browser_executable,
    run_html_entry,
)
from execution_plane.release_contract import (
    AUTO_RELEASE_CONTRACT_SOURCE,
    BrowserCase,
    BrowserStep,
    ReleaseContract,
)
from execution_plane.service import ExecutionService
from execution_plane.total_merger import (
    TotalMerger,
    derive_auto_release_contract,
)
from execution_plane.total_verify import (
    PREFLIGHT_BUILD_SMOKE_CHECK_ID,
    _reusable_preflight_build_smoke,
    ensure_session,
    ensure_task,
    run_integ_preflight_build_smoke,
)
from se_contracts.entry_contract import (
    DEFAULT_BROWSER_REPEAT_WAIT_MS,
    HTML_STATE_ATTRIBUTE,
    HTML_STATE_SELECTOR,
    HTML_START_SELECTOR,
    check_html_entry_contract,
    derive_entry_playback,
    derive_entry_terminal_states,
    derive_html_entry_cases,
    normalize_entry_playback,
)
from se_contracts.git_sandbox import GitSandbox
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.limits import (
    MAX_BROWSER_CASE_TIMEOUT_SEC,
    MAX_BROWSER_STEP_REPEAT,
)
from se_contracts.write_scope import get_scenario_dir

ROOT = Path(__file__).resolve().parents[1]


def _state_events_both() -> dict:
    return {
        "states": [
            {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|WON|LOST)"}
        ]
    }


class TerminalSetAndPlaybackDerivationTests(unittest.TestCase):
    def test_derive_terminal_states_from_state_events_and_sys_transitions(self) -> None:
        self.assertEqual(
            derive_entry_terminal_states(state_events=_state_events_both()),
            ["won", "lost"],
        )
        self.assertEqual(
            derive_entry_terminal_states(
                state_events={"states": [
                    {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|LOST)"}
                ]}
            ),
            ["lost"],
        )
        self.assertEqual(
            derive_entry_terminal_states(system_declarations=[{
                "initial_state": {"ST_GAME_PHASE": "READY"},
                "transitions": [
                    {"on_input": "IN_GO", "set_state": {"ST_GAME_PHASE": "WON"}},
                    {"on_input": "IN_GO", "set_state": {"ST_GAME_PHASE": "LOST"}},
                ],
            }]),
            ["won", "lost"],
        )
        self.assertEqual(derive_entry_terminal_states(), [])

    def test_derived_cases_accept_declared_won_lost_and_use_generic_default_pacing(self) -> None:
        cases = derive_html_entry_cases(
            state_events=_state_events_both(),
            initial_state="ready",
            terminal_state="won",
            intermediate_state="playing",
        )
        steps = cases[0]["steps"]
        self.assertEqual(steps[-1]["after"], "won")
        self.assertEqual(steps[-1]["after_any"], ["won", "lost"])
        self.assertEqual(steps[-1]["outcome"], "win")
        self.assertEqual(steps[-1]["repeat"], MAX_BROWSER_STEP_REPEAT)
        self.assertTrue(steps[-1]["stop_when_after"])
        self.assertEqual(steps[-1]["wait_ms"], DEFAULT_BROWSER_REPEAT_WAIT_MS)
        parsed = BrowserCase.model_validate(cases[0])
        self.assertEqual(parsed.steps[-1].after_any, ["won", "lost"])
        self.assertEqual(parsed.steps[-1].wait_ms, DEFAULT_BROWSER_REPEAT_WAIT_MS)

        lost_only = derive_html_entry_cases(
            state_events={"states": [
                {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|LOST)"}
            ]},
            initial_state="ready",
        )
        lost_step = lost_only[0]["steps"][-1]
        self.assertEqual(lost_step["after"], "lost")
        self.assertEqual(lost_step["outcome"], "loss")
        self.assertNotIn("after_any", lost_step)

    def test_explicit_entry_playback_overrides_and_validates(self) -> None:
        cases = derive_html_entry_cases(
            state_events=_state_events_both(),
            initial_state="ready",
            terminal_state="won",
            intermediate_state="playing",
            playback={
                "wait_ms": 0,
                "wait_before_ms": 25,
                "initial_wait_before_ms": 15,
                "max_repeat": 12,
            },
        )
        first, repeat_step = cases[0]["steps"]
        self.assertEqual(first["wait_before_ms"], 15)
        self.assertEqual(repeat_step["repeat"], 12)
        self.assertEqual(repeat_step["wait_before_ms"], 25)
        self.assertNotIn("wait_ms", repeat_step)  # explicit 0 honored
        self.assertEqual(
            derive_entry_playback(
                state_events={
                    **_state_events_both(),
                    "entry_playback": {"repeat_wait_ms": 120, "repeat": 8},
                }
            ),
            {"wait_ms": 120, "max_repeat": 8},
        )
        with self.assertRaises(ValueError):
            normalize_entry_playback({"wait_ms": 999999})
        with self.assertRaises(ValueError):
            normalize_entry_playback({"max_repeat": 0})
        with self.assertRaises(ValueError):
            derive_entry_playback(
                state_events={
                    **_state_events_both(),
                    "entry_playback": {"wait_ms": 10},
                },
                scenario_playbacks=[{"wait_ms": 20}],
            )

    def test_browser_step_schema_validates_after_any_and_wait_before(self) -> None:
        step = BrowserStep.model_validate({
            "id": "repeat-terminal",
            "click": HTML_START_SELECTOR,
            "selector": HTML_STATE_SELECTOR,
            "attribute": HTML_STATE_ATTRIBUTE,
            "before": "playing",
            "after": "won",
            "after_any": ["won", "lost"],
            "repeat": 4,
            "wait_before_ms": 30,
            "wait_ms": 120,
            "stop_when_after": True,
            "outcome": "win",
        })
        self.assertEqual(step.after_any, ["won", "lost"])
        self.assertEqual(step.wait_before_ms, 30)
        with self.assertRaises(Exception):
            BrowserStep.model_validate({
                "id": "bad-after-any",
                "click": "#btn",
                "selector": "#state",
                "before": "playing",
                "after": "won",
                "after_any": ["lost"],
            })
        with self.assertRaises(Exception):
            BrowserStep.model_validate({
                "id": "duplicate-after-any",
                "click": "#btn",
                "selector": "#state",
                "before": "playing",
                "after": "won",
                "after_any": ["won", "won"],
            })


class ReleaseContractAutoCompatAndPlaybackTests(unittest.TestCase):
    @staticmethod
    def _scenario_text(*, playback: str = "") -> str:
        return (
            "schema_version: scenario_bundle/v2\n"
            "req_id: SYS-001\n"
            + playback
            + "scenarios:\n"
            "- schema_version: scenario/v1\n"
            "  scenario_id: SC-01\n"
            "  initial_state:\n"
            "    ST_GAME_PHASE: READY\n"
            "  steps:\n"
            "  - frame: 1\n"
            "    actions:\n"
            "    - input: IN_START\n"
            "      mode: start\n"
            "  expect:\n"
            "    final_state:\n"
            "      ST_GAME_PHASE: PLAYING\n"
        )

    def test_auto_contract_reads_g2_entry_playback_and_keeps_legacy_binding_compat(self) -> None:
        from tests.test_release_contract_autoderive_core import _make_approved_plan

        rel = f"{get_scenario_dir('SYS-001')}index.yaml"
        playback = (
            "entry_playback:\n"
            "  wait_ms: 120\n"
            "  wait_before_ms: 30\n"
            "  max_repeat: 12\n"
        )
        published, plan = _make_approved_plan(
            engine="html5-web",
            include_approval=True,
            scenario_files={rel: self._scenario_text(playback=playback)},
            with_sys_task=True,
        )
        contract = derive_auto_release_contract(
            "auto-contract-fixture",
            "v1",
            plan,
            state_events=_state_events_both(),
            system_declarations=[{"initial_state": {"ST_GAME_PHASE": "READY"}}],
        )
        self.assertIsNotNone(contract)
        step = contract.html_cases[0].steps[-1]
        self.assertEqual(step.after, "won")
        self.assertEqual(step.after_any, ["won", "lost"])
        self.assertEqual(step.wait_ms, 120)
        self.assertEqual(step.wait_before_ms, 30)
        self.assertEqual(step.repeat, 12)

        # Old auto-derived shape (without after_any/wait_before_ms/wait_ms)
        # produced before this upgrade must still match its frozen receipt.
        old_dump = contract.model_dump(mode="json")
        for case in old_dump["html_cases"]:
            for raw_step in case.get("steps") or []:
                for key in ("after_any", "wait_before_ms", "wait_ms"):
                    raw_step.pop(key, None)
        old_dump["contract_source"] = AUTO_RELEASE_CONTRACT_SOURCE
        old_binding = {
            "approval_id": old_dump["approval_id"],
            "plan_sha256": old_dump["plan_sha256"],
            "scenario_sha256": old_dump["scenario_sha256"],
            "contract_sha256": stable_json_sha256(old_dump),
        }
        self.assertTrue(contract.binding_matches(old_binding))
        self.assertEqual(
            contract.auto_legacy_binding_profile(old_binding),
            "auto_html_cases_pre_timing_terminal_v1",
        )
        # Explicit / operator contracts never get auto-derivation downgrade compatibility.
        explicit = ReleaseContract.model_validate({**old_dump, "contract_source": None})
        self.assertFalse(explicit.binding_matches(old_binding))
        self.assertIsNone(explicit.auto_legacy_binding_profile(old_binding))
        _ = published

    def test_invalid_scenario_entry_playback_fails_contract_derivation_closed(self) -> None:
        from tests.test_release_contract_autoderive_core import _make_approved_plan

        rel = f"{get_scenario_dir('SYS-001')}index.yaml"
        _, plan = _make_approved_plan(
            engine="html5-web",
            include_approval=True,
            scenario_files={rel: self._scenario_text(
                playback="entry_playback:\n  wait_ms: 999999\n"
            )},
            with_sys_task=True,
        )
        contract = derive_auto_release_contract(
            "auto-contract-fixture", "v1", plan, state_events=_state_events_both()
        )
        self.assertIsNone(contract)


class _FakeHtmlPage:
    """Minimal page double for terminal-set and wait-pumping semantics."""

    def __init__(self, states_after_clicks):
        self.errors = []
        self.failed_requests = []
        self.fetched_audio_urls = []
        self.states = list(states_after_clicks)
        self.current = ""
        self.clicks = 0
        self.events = []
        self.pumps = []
        self.observations = []

    def call(self, method, **params):
        return {}

    def wait_ready(self):
        self.events.append(("wait_ready",))

    def wait_runtime_settled(self):
        self.events.append(("settle",))

    def drain_events(self):
        self.events.append(("drain",))

    def observe(self, step, expected):
        self.observations.append((step.id, expected))
        accepted = (
            list(expected)
            if isinstance(expected, (list, tuple, set))
            else [expected]
        )
        if self.current and self.current not in accepted:
            raise AssertionError(
                f"observe {step.id} expected {accepted}, got {self.current!r}"
            )

    def click(self, selector):
        self.clicks += 1
        self.events.append(("click", selector))
        if self.states:
            self.current = self.states.pop(0)

    def state_reached(self, step, timeout=0.15):
        accepted = [step.after, *list(getattr(step, "after_any", None) or [])]
        return self.current in accepted

    def pump_events(self, duration, *, slice_sec=0.05):
        self.pumps.append(round(float(duration), 3))
        self.events.append(("pump", round(float(duration), 3)))

    def _is_ignored_local_url(self, url):
        return False


def _write_valid_html_entry(root: Path) -> None:
    game = root / "game"
    (game / "src").mkdir(parents=True, exist_ok=True)
    (root / "contracts").mkdir(parents=True, exist_ok=True)
    (root / "contracts" / "state_events.json").write_text(
        json.dumps(_state_events_both(), ensure_ascii=False), encoding="utf-8"
    )
    (game / "index.html").write_text(
        '<!doctype html><html><body>'
        '<button data-testid="game-start" type="button">开始</button>'
        '<output data-testid="game-state" data-game-state="ready">ready</output>'
        '<script type="module" src="./src/main.js"></script>'
        "</body></html>",
        encoding="utf-8",
    )
    (game / "src" / "main.js").write_text(
        "const stateNode = document.querySelector('[data-testid=\"game-state\"]');\n"
        "document.querySelector('[data-testid=\"game-start\"]')"
        ".addEventListener('click', () => {\n"
        "  let next = 'playing';\n"
        "  if (stateNode.dataset.gameState === 'ready') next = 'playing';\n"
        "  else if (stateNode.dataset.gameState === 'playing') next = 'lost';\n"
        "  stateNode.dataset.gameState = next;\n"
        "  stateNode.textContent = next;\n"
        "  stateNode.dataset.gamePhase = next === 'lost' ? 'LOST' : 'PLAYING';\n"
        "});\n",
        encoding="utf-8",
    )


class HtmlRunnerTerminalAndTimingTests(unittest.TestCase):
    def _run_with_fake_page(self, page, cases):
        @contextmanager
        def _fake_session(*args, **kwargs):
            yield page, "http://127.0.0.1:9"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_valid_html_entry(root)
            with patch(
                "execution_plane.html_release_entry._open_html_session", _fake_session
            ):
                return run_html_entry(root, cases, browser_executable="fake")

    def test_runner_accepts_declared_terminal_lost_and_stops_early(self) -> None:
        cases = [
            BrowserCase.model_validate(c)
            for c in derive_html_entry_cases(
                state_events=_state_events_both(),
                initial_state="ready",
                terminal_state="won",
                intermediate_state="playing",
            )
        ]
        # click1: ready->playing, click2: playing->lost (declared terminal).
        page = _FakeHtmlPage(["playing", "lost", "playing", "playing"])
        page.current = "ready"
        completed = self._run_with_fake_page(page, cases)
        self.assertEqual(completed[-1]["outcome"], "win")
        self.assertEqual(page.clicks, 2)
        self.assertEqual(page.current, "lost")
        self.assertEqual(page.pumps, [0.2])
        self.assertTrue(any(
            isinstance(expected, list) and expected == ["won", "lost"]
            for _sid, expected in page.observations
        ))

    def test_runner_fails_when_non_terminal_loop_exhausts_repeat_budget(self) -> None:
        cases = [
            BrowserCase.model_validate(c)
            for c in derive_html_entry_cases(
                state_events=_state_events_both(),
                initial_state="ready",
                terminal_state="won",
                intermediate_state="playing",
            )
        ]
        # Startup click reaches playing; repeated clicks keep cycling playing/ready
        # and never hit a declared terminal state -> must fail after 64 repeats.
        loop_states = ["playing"] + ["playing", "ready"] * 40
        page = _FakeHtmlPage(loop_states)
        page.current = "ready"
        with self.assertRaises(AssertionError) as raised:
            self._run_with_fake_page(page, cases)
        self.assertIn("won", str(raised.exception))
        self.assertIn("lost", str(raised.exception))
        self.assertEqual(page.clicks, 1 + MAX_BROWSER_STEP_REPEAT)

    def test_runner_wait_before_and_wait_ms_pump_events_every_action(self) -> None:
        case = BrowserCase.model_validate({
            "id": "paced",
            "steps": [{
                "id": "repeat",
                "click": "#btn",
                "selector": "#state",
                "attribute": "data-game-state",
                "before": "ready",
                "after": "ready",
                "repeat": 3,
                "wait_before_ms": 25,
                "wait_ms": 40,
            }],
        })
        page = _FakeHtmlPage(["ready", "ready", "ready"])
        page.current = "ready"
        with patch(
            "execution_plane.html_release_entry.time.sleep",
            side_effect=AssertionError("bare time.sleep must not be used when pump_events exists"),
        ):
            self._run_with_fake_page(page, [case])
        expected = [
            ("pump", 0.025), ("click", "#btn"), ("pump", 0.04),
            ("pump", 0.025), ("click", "#btn"), ("pump", 0.04),
            ("pump", 0.025), ("click", "#btn"), ("pump", 0.04),
        ]
        # Keep only action/pump events (ready/settle/click/observe are interleaved).
        self.assertEqual(
            [ev for ev in page.events if ev[0] in ("pump", "click")],
            expected,
        )

    def test_runner_timeout_scales_from_wait_budget_and_is_capped(self) -> None:
        short = BrowserCase.model_validate({
            "id": "short",
            "steps": [{
                "id": "s", "click": "#b", "selector": "#s", "before": "a",
                "after": "a", "repeat": 64, "wait_ms": DEFAULT_BROWSER_REPEAT_WAIT_MS,
            }],
        })
        self.assertGreater(_browser_case_timeout_seconds([short]), 30.0)
        huge = BrowserCase.model_validate({
            "id": "huge",
            "steps": [{
                "id": "s", "click": "#b", "selector": "#s", "before": "a",
                "after": "a", "repeat": 64, "wait_before_ms": 5000, "wait_ms": 5000,
            }],
        })
        self.assertEqual(
            _browser_case_timeout_seconds([huge]),
            float(MAX_BROWSER_CASE_TIMEOUT_SEC),
        )

    def test_strict_anti_cheat_still_rejects_direct_terminal_state_write(self) -> None:
        files = {
            "game/index.html": (
                '<button data-testid="game-start" type="button">开始</button>'
                '<output data-testid="game-state" data-game-state="ready">ready</output>'
                '<script type="module" src="./src/main.js"></script>'
            ),
            "game/src/main.js": (
                "const s = document.querySelector('[data-testid=\"game-state\"]');\n"
                "document.querySelector('[data-testid=\"game-start\"]')"
                ".addEventListener('click', () => { s.dataset.gameState = 'lost'; });\n"
            ),
            "contracts/state_events.json": json.dumps(_state_events_both()),
        }
        errors = check_html_entry_contract(
            files, strict_exact_state=True, strict_anti_cheat=True
        )
        self.assertTrue(
            any("空壳造假" in err and "硬写" in err for err in errors),
            errors,
        )

    def test_real_browser_reaches_declared_lost_terminal_with_derived_case(self) -> None:
        try:
            browser = _browser_executable(None)
        except RuntimeError as exc:
            self.skipTest(str(exc))
        index_html = """<!doctype html>
<html><head><meta charset="utf-8" /></head><body>
<button data-testid="game-start" type="button">开始</button>
<output data-testid="game-state" data-game-state="playing">playing</output>
<script>
const btn = document.querySelector('[data-testid="game-start"]');
const state = document.querySelector('[data-testid="game-state"]');
let lives = 2;
btn.addEventListener('click', () => {
  lives -= 1;
  const next = lives <= 0 ? 'lost' : 'playing';
  state.dataset.gameState = next;
  state.textContent = next;
});
</script>
</body></html>
"""
        state_events = {"states": [
            {"id": "ST_GAME_PHASE", "value_type": "enum(PLAYING|WON|LOST)"}
        ]}
        cases = [
            BrowserCase.model_validate(c)
            for c in derive_html_entry_cases(
                state_events=state_events,
                initial_state="playing",
                terminal_state="won",
                playback={"wait_ms": 10, "max_repeat": 8},
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "contracts").mkdir(parents=True)
            (root / "contracts" / "state_events.json").write_text(
                json.dumps(state_events), encoding="utf-8"
            )
            (root / "game").mkdir()
            (root / "game" / "index.html").write_text(index_html, encoding="utf-8")
            completed = run_html_entry(
                root, cases, browser_executable=browser, verify_playability=False
            )
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["outcome"], "win")


class _PreflightFixtureMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="se-item44-preflight-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state_root = self.tmp / "state"
        self.workspace_root = self.tmp / "workspace"
        self.manager = WorkspaceManager(
            self.workspace_root, self.state_root,
            evidence_log_writer=lambda pid, name, text: self._write_log(name, text),
        )
        self.project_id = "proj-preflight"
        self.spec_version = "v1"
        self.repo = (
            self.state_root / "total_integration" / self.project_id
            / self.spec_version / "repo"
        )
        self.repo.mkdir(parents=True, exist_ok=True)
        self.git = GitSandbox(self.repo)
        self.git.ensure_initialized(self.project_id, self.spec_version)
        tools = self.repo / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "build_probe.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "p = Path('game/tests/integration/runtime_integration.test.mjs')\n"
            "text = p.read_text(encoding='utf-8') if p.is_file() else ''\n"
            "if 'BUILD_FAIL' in text:\n"
            "    print('BUILD_FAIL_MARKER', file=sys.stderr)\n"
            "    sys.exit(3)\n"
            "print('build ok')\n",
            encoding="utf-8",
        )
        (tools / "smoke_probe.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "p = Path('game/tests/integration/runtime_integration.test.mjs')\n"
            "text = p.read_text(encoding='utf-8') if p.is_file() else ''\n"
            "if 'SMOKE_FAIL' in text:\n"
            "    print('SMOKE_FAIL_MARKER', file=sys.stderr)\n"
            "    sys.exit(4)\n"
            "print('smoke ok')\n",
            encoding="utf-8",
        )
        self.git._run_git(["add", "-A"])
        self.git._run_git(["commit", "-m", "seed probe tools"])
        self.session, _ = ensure_session(self.project_id, self.spec_version, None)
        self.session.tech_profile.engine_plugin_id = "html5-web"
        self.session.tech_profile.runtime_harness = {
            "build": f"{sys.executable} tools/build_probe.py",
            "smoke": f"{sys.executable} tools/smoke_probe.py",
        }
        self.group_entry = {
            "group_id": "TG-INTEG-RUNTIME",
            "group_kind": "integration",
            "gdd_ref": "",
            "task_ids": ["INTEG-RUNTIME"],
            "item_policies": {
                "INTEG-RUNTIME": {
                    "write_scope": [
                        "game/src/main.js",
                        "game/index.html",
                        "game/src/modules/",
                        "game/tests/integration/",
                    ]
                }
            },
        }
        ensure_task(
            self.session, "INTEG-RUNTIME",
            group_entry=self.group_entry,
            artifact={"files": [{"path": "game/tests/integration/runtime_integration.test.mjs"}]},
        )

    def _write_log(self, name: str, text: str) -> str:
        log_dir = self.state_root / "evidence" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / name).write_text(text, encoding="utf-8")
        return f"evidence/logs/{name}"

    @staticmethod
    def _artifact(marker: str) -> dict:
        rel = "game/tests/integration/runtime_integration.test.mjs"
        content = f"// {marker}\nexport const marker = {marker!r};\n"
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return {
            "artifact_id": "INTEG-RUNTIME",
            "version": 1,
            "sha256": stable_json_sha256({rel: sha}),
            "files": [{"path": rel, "sha256": sha, "text": content}],
        }

    def _run_preflight(self, marker: str) -> dict:
        artifacts = {"INTEG-RUNTIME": self._artifact(marker)}
        return run_integ_preflight_build_smoke(
            self.manager,
            self.git,
            self.state_root / "verify_worktrees",
            self.session,
            None,
            group_entry=self.group_entry,
            artifacts=artifacts,
            published_plan=None,
            attempt=1,
        )


class PreflightBuildSmokeTests(_PreflightFixtureMixin, unittest.TestCase):
    def test_preflight_passes_and_produces_reusable_evidence(self) -> None:
        result = self._run_preflight("PASS")
        self.assertIsNotNone(result)
        self.assertTrue(result["ok"])
        check = result["check"]
        self.assertEqual(check["check_id"], PREFLIGHT_BUILD_SMOKE_CHECK_ID)
        self.assertEqual(check["result"], "PASS")
        self.assertIn("同源共享 helper", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["build_smoke"]["result"], "PASS")
        self.assertEqual(
            evidence["build_smoke"]["evidence"]["exit_codes"]["build"], 0
        )
        self.assertEqual(
            evidence["build_smoke"]["evidence"]["exit_codes"]["smoke"], 0
        )
        self.assertTrue(evidence["preflight_key"])
        artifacts = {"INTEG-RUNTIME": {**self._artifact("PASS"), "checks": [check]}}
        reusable = _reusable_preflight_build_smoke(
            artifacts, result["base"], self.session, self.group_entry, None
        )
        self.assertIsNotNone(reusable)
        self.assertEqual(reusable["preflight_key"], evidence["preflight_key"])
        # Candidate content changes (different sha) must not reuse stale pass.
        mutated = {
            "INTEG-RUNTIME": {
                **self._artifact("PASS"),
                "files": self._artifact("PASS_CHANGED")["files"],
                "checks": [check],
            }
        }
        self.assertIsNone(
            _reusable_preflight_build_smoke(
                mutated, result["base"], self.session, self.group_entry, None
            )
        )

    def test_preflight_build_failure_returns_explicit_failure(self) -> None:
        result = self._run_preflight("BUILD_FAIL")
        self.assertIsNotNone(result)
        self.assertFalse(result["ok"])
        check = result["check"]
        self.assertEqual(check["result"], "FAIL")
        self.assertIn("BUILD_FAIL_MARKER", check["detail"])
        bs = check["evidence"]["build_smoke"]
        self.assertEqual(bs["result"], "FAIL")
        self.assertEqual(bs["evidence"]["exit_codes"].get("build"), 3)
        self.assertNotIn("smoke", bs["evidence"]["exit_codes"])

    def test_preflight_smoke_failure_returns_explicit_failure(self) -> None:
        result = self._run_preflight("SMOKE_FAIL")
        self.assertIsNotNone(result)
        self.assertFalse(result["ok"])
        check = result["check"]
        self.assertEqual(check["result"], "FAIL")
        self.assertIn("SMOKE_FAIL_MARKER", check["detail"])
        bs = check["evidence"]["build_smoke"]
        self.assertEqual(bs["result"], "FAIL")
        self.assertEqual(bs["evidence"]["exit_codes"].get("build"), 0)
        self.assertEqual(bs["evidence"]["exit_codes"].get("smoke"), 4)

    def test_service_preflight_check_wraps_total_merger_helper(self) -> None:
        merger = TotalMerger(self.state_root)
        service = ExecutionService(
            self.state_root, total_merger=merger, force_mock=False
        )
        # Point TotalMerger at the same seeded baseline repo path.
        item = {
            "task_id": "INTEG-RUNTIME",
            "write_scope": self.group_entry["item_policies"]["INTEG-RUNTIME"]["write_scope"],
            "versions": [],
        }
        files = self._artifact("PASS")["files"]
        check = service._integ_preflight_build_smoke_check(
            self.session,
            None,
            self.group_entry,
            item,
            None,
            1,
            files,
        )
        self.assertIsNotNone(check)
        self.assertEqual(check["check_id"], PREFLIGHT_BUILD_SMOKE_CHECK_ID)
        self.assertEqual(check["result"], "PASS")
        service.force_mock = True
        self.assertIsNone(
            service._integ_preflight_build_smoke_check(
                self.session, None, self.group_entry, item, None, 1, files
            )
        )


class ProducePreflightWiringTests(unittest.TestCase):
    def test_integ_produce_runs_preflight_before_review_and_blocks_failed_checks(self) -> None:
        from execution_plane.ai import Model, Producer
        from execution_plane.integ_runtime import WRITE_SCOPE
        from tests.test_integ_runtime import INTEG, PROJECT, _runtime

        with tempfile.TemporaryDirectory(prefix="se-item44-produce-preflight-") as tmp:
            rt = _runtime(Path(tmp) / "state")
            svc = rt.service
            svc.force_mock = False
            svc.repair_policy = {"enabled": False}
            session = rt._sessions[PROJECT]
            bundle = rt._bundles[PROJECT]

            class _FakeCalls:
                last_model_used = "fake"
                last_served_model = "fake"
                last_used_fallback = False

                def call(self, agent, instructions, ctx):
                    return {"files": [{
                        "path": "game/tests/integration/runtime_integration.test.mjs",
                        "content": "// preflight smoke failure candidate\n",
                    }]}

                def note(self, text):
                    return str(text or "")

            item = {
                "task_id": "INTEG-RUNTIME",
                "source_task_id": "INTEG-RUNTIME",
                "derived": False,
                "depends_on": [],
                "write_scope": list(WRITE_SCOPE),
                "feedback": [],
                "guidance_notes": [],
                "versions": [],
            }
            agent = Producer(
                id="sys-1",
                discipline="system",
                provider="magpie",
                model="auto/deepseek-v4.1-flash",
                adapter="api",
            )
            reviewer = Model(provider="mock", model="mock", adapter="mock")
            failed_check = {
                "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
                "result": "FAIL",
                "detail": "INTEG 联调期 build+smoke 预检失败：SMOKE_FAIL_MARKER",
                "evidence": {"error": "SMOKE_FAIL_MARKER"},
            }
            with patch.object(
                svc, "_integ_preflight_build_smoke_check", return_value=failed_check
            ) as mocked:
                artifact = svc._produce(
                    session,
                    bundle,
                    {"group_id": INTEG, "items": {}},
                    item,
                    {"per_attempt_call_cap": 10},
                    agent=agent,
                    reviewer=reviewer,
                    calls=_FakeCalls(),
                    review_lock=None,
                )
            self.assertEqual(mocked.call_count, 1)
            ids = [check["check_id"] for check in artifact["checks"]]
            self.assertIn(PREFLIGHT_BUILD_SMOKE_CHECK_ID, ids)
            self.assertNotIn("AI.REVIEW.v1", ids)
            self.assertFalse(all(c["result"] == "PASS" for c in artifact["checks"]))


if __name__ == "__main__":
    unittest.main()
