#!/usr/bin/env python3
"""Parallel test gate for the software-engineering repository.

Runs each ``tests/test_*.py`` module in its own subprocess (one
``python -m unittest tests.<module>`` per module) and aggregates the results.

Subcommands
-----------
full       Run every test module in parallel.
fast       Run the fast subset (slow integration/e2e modules excluded).
affected   Map changed file paths to related test modules and run them
           (falls back to ``full`` when nothing matches).
timing     Measure per-module wall time (parallel or serial) sorted desc.

Exit codes: 0 = all selected modules passed, 1 = at least one module failed /
errored / timed out, 2 = usage error.

Standard library only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from se_contracts.limits import (  # noqa: E402
    TEST_GATE_FAILURE_OUTPUT_CHARS,
    clip_head_tail,
)

DEFAULT_JOBS = max(1, min(8, os.cpu_count() or 1))
# test_total_merger runs 27 real state-machine tests sequentially; 2026-12-24 L0
# measured 604.9s on this Windows host (all OK), just over the old 600s module cap.
DEFAULT_TIMEOUT = 900.0

# ---------------------------------------------------------------------------
# fast subset
# ---------------------------------------------------------------------------
# Modules excluded from ``fast``: slow end-to-end / cross-layer integration
# suites (measured with ``tools/test_gate.py timing``; see docs/test_gate.md).
FAST_EXCLUDE = frozenset(
    {
        "test_autorun_chain",
        "test_decoupled_architecture",
        "test_deliberation_v2",
        "test_execution_remote",
        "test_integ_runtime",
        "test_integrated_features",
        "test_l3_release_hard_gate",
        "test_mock_e2e_flow",
        "test_orchestrator_v1",
        "test_qa_final_no_verdict",
        "test_single_chain_release_e2e",
        "test_studio_unified",
        "test_total_merger",
    }
)

# Longest-Processing-Time (LPT) first ordering for parallel pool submission:
# starting known 60s-500s modules at t=0 eliminates tail-latency drag where
# alphabetically late modules like test_total_merger used to start last.
SLOW_FIRST_MODULES: tuple[str, ...] = (
    "test_total_merger",
    "test_single_chain_release_e2e",
    "test_integ_runtime",
    "test_l3_release_hard_gate",
    "test_autorun_chain",
    "test_qa_final_no_verdict",
    "test_decoupled_architecture",
    "test_new_se_execution_contract",
    "test_r02_vertical_slice",
    "test_l26_rework_convergence",
    "test_mock_e2e_flow",
    "test_fix412_g4",
    "test_fix412_g2",
    "test_deliberation_v2",
    "test_v6_delegation_adapter",
)


# ---------------------------------------------------------------------------
# affected-path mapping
# ---------------------------------------------------------------------------
# Explicit rules: (regex matched against the normalized repo-relative path,
# tuple of test module names).  Rules are evaluated in order; all matching
# rules contribute.  The mapping is heuristic: it is intentionally easy to
# extend when new modules/tests are added.
AFFECTED_RULES: list[tuple[str, tuple[str, ...]]] = [
    # --- test files themselves -------------------------------------------
    (r"^tests/(test_[A-Za-z0-9_]+)\.py$", ("{1}",)),
    (r"^tests/ui_truth_frontend\.test\.mjs$", ("test_ui_truth_frontend",)),
    (r"^tests/viz_topology_frontend\.test\.mjs$", ("test_viz_topology",)),
    # --- execution plane (L3) --------------------------------------------
    (
        r"^execution_plane/ai\.py$",
        (
            "test_execution_ai",
            "test_l2_l3_model_resilience",
            "test_review_excerpt_feedback",
            "test_l3_review_rework",
            "test_model_library_and_fixes",
        ),
    ),
    (
        r"^execution_plane/(service|artifacts|rework|revision)\.py$",
        (
            "test_l3_review_rework",
            "test_review_excerpt_feedback",
            "test_execution_ai",
            "test_mock_e2e_flow",
            "test_l2_l3_model_resilience",
            "test_fixer_core_fixes",
            "test_sys_l1_robustness",
            "test_total_merger",
        ),
    ),
    (
        r"^execution_plane/total_(merger|verify|store|adapter)\.py$",
        (
            "test_total_merger",
            "test_decoupled_architecture",
            "test_mock_e2e_flow",
            "test_l3_review_rework",
            "test_no_false_green",
        ),
    ),
    (
        r"^execution_plane/remote\.py$",
        ("test_protocol_security", "test_execution_remote", "test_decoupled_architecture"),
    ),
    (
        r"^execution_plane/(server|plan|config|capacity|mock_producer|asset_synth)\.py$",
        (
            "test_execution_pilot",
            "test_execution_ai",
            "test_l3_review_rework",
            "test_model_library_and_fixes",
            "test_mock_e2e_flow",
            "test_real_mode_contract",
            "test_integrated_features",
            "test_decoupled_architecture",
        ),
    ),
    (
        r"^execution_plane/__init__\.py$",
        (
            "test_execution_ai",
            "test_execution_pilot",
            "test_l3_review_rework",
            "test_review_excerpt_feedback",
            "test_mock_e2e_flow",
            "test_mock_release_semantics",
            "test_l2_l3_model_resilience",
            "test_fixer_core_fixes",
            "test_model_pool",
            "test_decoupled_architecture",
        ),
    ),
    (
        r"^execution_app\.py$",
        (
            "test_execution_ai",
            "test_mock_release_semantics",
            "test_execution_remote",
            "test_integrated_features",
        ),
    ),
    # --- orchestrator (L2) ------------------------------------------------
    (
        r"^orchestrator/verifier/level2_qa\.py$",
        (
            "test_qa_grounding",
            "test_l2_l3_model_resilience",
            "test_no_false_green",
            "test_fixer_core_fixes",
            "test_model_library_and_fixes",
            "test_orchestrator_v1",
            "test_execution_ai",
        ),
    ),
    (
        r"^orchestrator/verifier/level1\.py$",
        (
            "test_orchestrator_v1",
            "test_mock_e2e_flow",
            "test_engine_plugins_godot_html",
            "test_l2_l3_model_resilience",
        ),
    ),
    (
        r"^orchestrator/verifier/(qa_client|scenario_runner)\.py$",
        (
            "test_l1_robustness",
            "test_l2_l3_model_resilience",
            "test_orchestrator_v1",
            "test_model_pool",
            "test_scenario_author_resilience",
            "test_no_false_green",
            "test_engine_plugins_godot_html",
            "test_real_mode_contract",
        ),
    ),
    (
        r"^orchestrator/engine\.py$",
        (
            "test_orchestrator_v1",
            "test_orchestrator_execution_bridge",
            "test_l2_control_emitted_by",
            "test_qa_grounding",
            "test_l2_l3_model_resilience",
            "test_l3_review_rework",
            "test_mock_e2e_flow",
            "test_mock_release_semantics",
            "test_no_false_green",
            "test_execution_ai",
            "test_studio_unified",
            "test_real_mode_contract",
            "test_handoff_integrity",
            "test_fixer_core_fixes",
            "test_decoupled_architecture",
            "test_engine_plugins_godot_html",
        ),
    ),
    (
        r"^orchestrator/server\.py$",
        (
            "test_orchestrator_v1",
            "test_orchestrator_execution_bridge",
            "test_decoupled_architecture",
            "test_studio_unified",
            "test_viz_topology",
            "test_execution_ai",
            "test_integrated_features",
            "test_real_mode_contract",
        ),
    ),
    (
        r"^orchestrator/(cpm|dag_builder|topology|e1_planner|estimator)\.py$",
        (
            "test_orchestrator_v1",
            "test_viz_topology",
            "test_engine_plugin_integration",
            "test_engine_plugins_godot_html",
        ),
    ),
    (
        r"^orchestrator/(deliverable_audit|harness_bootstrap|e8_receiver|execution_channel|job_runner)\.py$",
        (
            "test_mock_e2e_flow",
            "test_fixer_core_fixes",
            "test_l2_l3_model_resilience",
            "test_l2_control_emitted_by",
            "test_orchestrator_execution_bridge",
            "test_orchestrator_v1",
            "test_model_library_and_fixes",
            "test_qa_grounding",
            "test_no_false_green",
            "test_decoupled_architecture",
        ),
    ),
    (
        r"^orchestrator/(contract_validator|handoff_loader|workspace_manager|state_store|state_owner|git_sandbox|change_request|context_packer|budget_guard|project_fsm|schemas|check_registry|integration_contract|tech_bootstrap)\.py$",
        (
            "test_handoff_integrity",
            "test_orchestrator_v1",
            "test_orchestrator_execution_bridge",
            "test_decoupled_architecture",
            "test_deliberation_v2",
            "test_l2_control_emitted_by",
            "test_execution_ai",
        ),
    ),
    (
        r"^orchestrator/__init__\.py$",
        (
            "test_orchestrator_v1",
            "test_orchestrator_execution_bridge",
            "test_decoupled_architecture",
            "test_l2_control_emitted_by",
        ),
    ),
    # --- deliberation (L1) ------------------------------------------------
    (
        r"^deliberation/(engine|runtime_config)\.py$",
        (
            "test_deliberation_v2",
            "test_deliberation_resilience",
            "test_l1_robustness",
            "test_handoff_integrity",
            "test_decoupled_architecture",
            "test_studio_unified",
            "test_execution_ai",
            "test_model_library_and_fixes",
            "test_mock_release_semantics",
            "test_real_mode_contract",
        ),
    ),
    (
        r"^deliberation/server\.py$",
        (
            "test_deliberation_v2",
            "test_deliberation_resilience",
            "test_handoff_integrity",
            "test_decoupled_architecture",
            "test_studio_unified",
        ),
    ),
    (
        r"^deliberation/adapters/.*\.py$",
        (
            "test_deliberation_resilience",
            "test_deliberation_v2",
            "test_model_pool",
            "test_model_library_and_fixes",
            "test_fixer_core_fixes",
            "test_l1_robustness",
        ),
    ),
    (
        r"^deliberation/step[0-9]_.*\.py$",
        (
            "test_deliberation_v2",
            "test_deliberation_resilience",
            "test_handoff_integrity",
            "test_model_library_and_fixes",
            "test_fixer_core_fixes",
        ),
    ),
    (
        r"^deliberation/(live_chat|state_store|delta_rfc|schemas|__init__)\.py$",
        (
            "test_model_library_and_fixes",
            "test_handoff_integrity",
            "test_fixer_core_fixes",
            "test_deliberation_v2",
            "test_deliberation_resilience",
        ),
    ),
    (r"^deliberation_app\.py$", ("test_deliberation_v2", "test_deliberation_resilience", "test_decoupled_architecture")),
    # --- shared contracts -------------------------------------------------
    (r"^se_contracts/model_pool\.py$", ("test_model_pool", "test_model_library_and_fixes", "test_total_merger")),
    (
        r"^se_contracts/(integration|integration_workspace|harness_bootstrap|level2_qa|git_sandbox|deliverable_audit)\.py$",
        (
            "test_total_merger",
            "test_decoupled_architecture",
            "test_mock_e2e_flow",
            "test_qa_grounding",
            "test_no_false_green",
            "test_orchestrator_v1",
        ),
    ),
    (
        r"^se_contracts/context\.py$",
        (
            "test_context_slimming",
            "test_decoupled_architecture",
            "test_engine_plugin_integration",
            "test_mock_e2e_flow",
            "test_sys_l1_robustness",
        ),
    ),
    (
        r"^se_contracts/contracts_builder\.py$",
        ("test_context_slimming", "test_engine_plugin_integration", "test_no_false_green"),
    ),
    (
        r"^se_contracts/(handoff|hashing|schemas)\.py$",
        (
            "test_handoff_integrity",
            "test_context_slimming",
            "test_execution_ai",
            "test_qa_grounding",
            "test_no_false_green",
            "test_orchestrator_v1",
            "test_orchestrator_execution_bridge",
            "test_l2_l3_model_resilience",
            "test_l2_control_emitted_by",
            "test_mock_e2e_flow",
            "test_fixer_core_fixes",
            "test_decoupled_architecture",
            "test_l3_review_rework",
            "test_review_excerpt_feedback",
        ),
    ),
    (
        r"^se_contracts/scenario_runner\.py$",
        (
            "test_no_false_green",
            "test_engine_plugins_godot_html",
            "test_model_library_and_fixes",
            "test_orchestrator_v1",
            "test_real_mode_contract",
            "test_scenario_author_resilience",
            "test_fixer_core_fixes",
            "test_sys_l1_robustness",
        ),
    ),
    (
        r"^se_contracts/protocol\.py$",
        (
            "test_protocol_security",
            "test_execution_remote",
            "test_execution_ai",
            "test_integrated_features",
            "test_orchestrator_execution_bridge",
            "test_decoupled_architecture",
        ),
    ),
    (
        r"^se_contracts/budget\.py$",
        (
            "test_l2_l3_model_resilience",
            "test_fixer_core_fixes",
            "test_orchestrator_v1",
            "test_model_library_and_fixes",
            "test_execution_ai",
        ),
    ),
    (
        r"^se_contracts/(level1|check_registry|write_scope|state_owner|contract_validator|dag)\.py$",
        (
            "test_orchestrator_v1",
            "test_orchestrator_execution_bridge",
            "test_handoff_integrity",
            "test_decoupled_architecture",
            "test_execution_pilot",
            "test_fixer_core_fixes",
            "test_l2_control_emitted_by",
            "test_mock_e2e_flow",
            "test_model_library_and_fixes",
            "test_execution_ai",
        ),
    ),
    (r"^se_contracts/templates/scenario_replay\.mjs$", ("test_no_false_green", "test_fixer_core_fixes")),
    (
        r"^se_llm/.*\.py$",
        (
            "test_l2_l3_model_resilience",
            "test_deliberation_v2",
            "test_integrated_features",
            "test_model_library_and_fixes",
            "test_orchestrator_v1",
        ),
    ),
    # --- studio / frontend ------------------------------------------------
    (
        r"^(studio/server\.py|studio_app\.py|studio_frontend/app\.js)$",
        (
            "test_studio_unified",
            "test_ui_truth_frontend",
            "test_integrated_features",
            "test_real_mode_contract",
            "test_decoupled_architecture",
            "test_execution_ai",
            "test_mock_release_semantics",
        ),
    ),
    (
        r"^(frontend/(execution|app|screen)\.js)$",
        ("test_ui_truth_frontend", "test_viz_topology"),
    ),
    (r"^frontend/execution-checks\.js$", ("test_ui_truth_frontend",)),
    (
        r"^deliberation_frontend/.*\.js$",
        ("test_deliberation_v2", "test_decoupled_architecture", "test_studio_unified"),
    ),
    # --- engine plugins / model library / launchers -----------------------
    (
        r"^(engine_plugins/.*\.py|plugins/engines/.*\.py)$",
        (
            "test_engine_plugin_integration",
            "test_engine_plugins_godot_html",
            "test_mock_release_semantics",
        ),
    ),
    (r"^plugins/engines/.*\.yaml$", ("test_engine_plugin_integration", "test_engine_plugins_godot_html")),
    (
        r"^model_library\.py$",
        ("test_model_library_and_fixes", "test_model_pool", "test_integrated_features"),
    ),
    (r"^run_all\.py$", ("test_protocol_security",)),
    (
        r"^app\.py$",
        (
            "test_execution_remote",
            "test_orchestrator_execution_bridge",
            "test_orchestrator_v1",
            "test_integrated_features",
            "test_decoupled_architecture",
        ),
    ),
    # --- fixtures / examples / data ---------------------------------------
    (
        r"^fixtures/handoff/",
        (
            "test_handoff_integrity",
            "test_context_slimming",
            "test_execution_ai",
            "test_qa_grounding",
            "test_no_false_green",
            "test_orchestrator_v1",
            "test_l2_l3_model_resilience",
            "test_mock_e2e_flow",
            "test_fixer_core_fixes",
            "test_decoupled_architecture",
            "test_l3_review_rework",
            "test_review_excerpt_feedback",
            "test_scenario_author_resilience",
            "test_execution_pilot",
            "test_mock_release_semantics",
        ),
    ),
    (
        r"^examples/execution/",
        (
            "test_execution_pilot",
            "test_l3_review_rework",
            "test_review_excerpt_feedback",
            "test_model_library_and_fixes",
            "test_decoupled_architecture",
            "test_l2_l3_model_resilience",
        ),
    ),
    (r"^data/", ("test_model_library_and_fixes",)),
]

# Words that appear in many paths/test names and therefore make poor
# keyword signals for the generic fallback heuristic.
_GENERIC_TOKENS = frozenset(
    {
        "test", "tests", "py", "js", "mjs", "yaml", "json", "md", "init",
        "execution", "plane", "orchestrator", "deliberation", "studio",
        "engine", "core", "features", "feature", "v1", "v2", "and", "the",
        "of", "in", "to", "for", "app", "server", "shared", "contracts",
        "se", "contract", "contracts", "layer", "layers", "module", "modules",
    }
)


def discover_modules() -> list[str]:
    """Return sorted test module stems (``test_foo``) under ``tests/``."""
    if not TESTS_DIR.is_dir():
        return []
    return sorted(p.stem for p in TESTS_DIR.glob("test_*.py") if p.is_file())


def _norm_path(raw: str) -> str:
    text = raw.strip().strip('"').strip("'")
    text = text.replace("\\", "/")
    root = ROOT.as_posix().rstrip("/")
    if text.lower().startswith(root.lower() + "/"):
        text = text[len(root) + 1 :]
    if re.match(r"^[A-Za-z]:/", text):
        try:
            text = Path(text).resolve().relative_to(ROOT).as_posix()
        except ValueError:
            pass
    text = re.sub(r"^\./", "", text)
    text = re.sub(r"/+", "/", text)
    return text


def _tokens(text: str) -> set[str]:
    parts = re.split(r"[^A-Za-z0-9]+", text.lower())
    out: set[str] = set()
    for part in parts:
        if not part:
            continue
        part = re.sub(r"^level([123])$", r"l\1", part)
        if len(part) < 2 or part in _GENERIC_TOKENS:
            continue
        out.add(part)
    return out


def _keyword_match(path: str, modules: list[str]) -> list[str]:
    """Fallback heuristic: overlap between path tokens and test-name tokens."""
    stem = Path(path).stem
    path_tokens = _tokens(stem) | _tokens(path)
    # Drop the generic file stem when more specific tokens exist.
    path_tokens -= {"main", "index"}
    if not path_tokens:
        return []
    matched: list[str] = []
    for module in modules:
        mod_tokens = _tokens(module)
        if path_tokens & mod_tokens:
            matched.append(module)
    return matched


def map_affected_paths(raw_paths: list[str], modules: list[str] | None = None) -> tuple[list[str], dict[str, list[str]]]:
    """Map changed paths to test modules.

    Returns ``(matched_modules, per_path_matches)``.  ``matched_modules`` is
    empty when nothing matched (caller falls back to ``full``).
    """
    modules = modules if modules is not None else discover_modules()
    module_set = set(modules)
    per_path: dict[str, list[str]] = {}
    ordered: list[str] = []
    for raw in raw_paths:
        path = _norm_path(raw)
        matched: list[str] = []
        explicit_hit = False
        for pattern, targets in AFFECTED_RULES:
            if re.search(pattern, path):
                explicit_hit = True
                for target in targets:
                    name = target.replace("{1}", Path(path).stem) if "{1}" in target else target
                    if name in module_set and name not in matched:
                        matched.append(name)
        if not explicit_hit:
            matched = [m for m in _keyword_match(path, modules) if m not in matched]
        per_path[raw] = matched
        for m in matched:
            if m not in ordered:
                ordered.append(m)
    return ordered, per_path


# ---------------------------------------------------------------------------
# execution / parsing
# ---------------------------------------------------------------------------
_RAN_RE = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*$", re.MULTILINE)
_COUNT_RE = re.compile(r"(\w+)=(\d+)")


@dataclass
class ModuleResult:
    module: str
    tests: int = 0
    skipped: int = 0
    failures: int = 0
    errors: int = 0
    status: str = "ERROR"  # OK | FAILED | ERROR | TIMEOUT
    elapsed: float = 0.0
    returncode: int = -1
    output: str = ""
    detail: str = ""
    flaky: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "OK" and self.returncode == 0

    @property
    def label(self) -> str:
        if self.status == "OK":
            bits = []
            if self.skipped:
                bits.append(f"skipped={self.skipped}")
            if self.flaky:
                bits.append("flaky")
            return "OK ({})".format(", ".join(bits)) if bits else "OK"
        if self.status == "FAILED":
            bits = []
            if self.failures:
                bits.append(f"failures={self.failures}")
            if self.errors:
                bits.append(f"errors={self.errors}")
            extra = ", ".join(bits) if bits else self.detail
            return f"FAILED ({extra})" if extra else "FAILED"
        if self.status == "TIMEOUT":
            return "TIMEOUT"
        return "ERROR"


def _parse_output(module: str, output: str, returncode: int, elapsed: float) -> ModuleResult:
    result = ModuleResult(module=module, elapsed=elapsed, returncode=returncode, output=output)
    ran_matches = _RAN_RE.findall(output)
    if ran_matches:
        result.tests = int(ran_matches[-1])
    status_line = ""
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if stripped.startswith("OK") and (stripped == "OK" or stripped.startswith("OK (")):
            status_line = stripped
            break
        if stripped.startswith("FAILED") and (stripped == "FAILED" or stripped.startswith("FAILED (")):
            status_line = stripped
            break
    if status_line.startswith("OK"):
        result.status = "OK"
        for key, value in _COUNT_RE.findall(status_line):
            if key == "skipped":
                result.skipped = int(value)
        if returncode != 0:
            # Defensive: a non-zero exit code always means failure.
            result.status = "ERROR"
            result.detail = f"exit={returncode} despite OK output"
    elif status_line.startswith("FAILED"):
        result.status = "FAILED"
        result.detail = status_line
        for key, value in _COUNT_RE.findall(status_line):
            if key == "failures":
                result.failures = int(value)
            elif key == "errors":
                result.errors = int(value)
            elif key == "skipped":
                result.skipped = int(value)
    else:
        result.status = "ERROR"
        result.detail = f"exit={returncode}, no unittest status line"
    return result


def _build_module_env(
    tmp_dir: Path | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess environment with an isolated empty model pool file.

    Unless ``SE_TEST_KEEP_REAL_POOL=1`` is explicitly set, each test module
    gets a fresh temp JSON file via ``SE_MODEL_POOL_PATH`` so pool failover /
    probe calls inside tests can never contaminate the operator's real
    ``%LOCALAPPDATA%\\se-game-studio\\model_pool.json`` or fall back to legacy
    ``.deliberation/_model_pool.json``.
    """
    env = dict(base_env) if base_env is not None else os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PYTHONUNBUFFERED"] = "1"
    if tmp_dir is not None and env.get("SE_TEST_KEEP_REAL_POOL") != "1":
        pool_path = tmp_dir / "model_pool.json"
        if not pool_path.is_file():
            pool_path.write_text('{"models": []}\n', encoding="utf-8")
        env["SE_MODEL_POOL_PATH"] = str(pool_path)
    return env


def _run_module(module: str, timeout: float) -> ModuleResult:
    cmd = [sys.executable, "-m", "unittest", f"tests.{module}"]
    start = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="se_test_pool_") as tmp_dir:
            env = _build_module_env(Path(tmp_dir))
            proc = subprocess.run(
                cmd,
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout if timeout and timeout > 0 else None,
            )
        elapsed = time.perf_counter() - start
        return _parse_output(module, proc.stdout or "", proc.returncode, elapsed)
    except subprocess.TimeoutExpired as exc:
        elapsed = time.perf_counter() - start
        raw = exc.stdout or ""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        result = ModuleResult(
            module=module,
            status="TIMEOUT",
            elapsed=elapsed,
            returncode=124,
            output=raw,
            detail=f"timed out after {timeout:g}s",
        )
        return result
    except OSError as exc:  # pragma: no cover - environment failure
        elapsed = time.perf_counter() - start
        return ModuleResult(
            module=module,
            status="ERROR",
            elapsed=elapsed,
            returncode=127,
            output=str(exc),
            detail=str(exc),
        )


def order_modules_lpt(modules: list[str]) -> list[str]:
    """Schedule known slow modules first (LPT), preserving order for the rest."""
    rank = {name: idx for idx, name in enumerate(SLOW_FIRST_MODULES)}
    slow = sorted((m for m in modules if m in rank), key=lambda m: rank[m])
    rest = [m for m in modules if m not in rank]
    return slow + rest


def _parse_filter_tokens(values: list[str] | None) -> list[str]:
    tokens: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            tok = part.strip()
            if tok and tok not in tokens:
                tokens.append(tok)
    return tokens


def filter_modules(
    modules: list[str],
    *,
    only: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[str]:
    """Filter test modules by repeated or comma-separated substring patterns."""
    selected = list(modules)
    only_tokens = _parse_filter_tokens(only)
    if only_tokens:
        selected = [m for m in selected if any(tok in m for tok in only_tokens)]
    exclude_tokens = _parse_filter_tokens(exclude)
    if exclude_tokens:
        selected = [m for m in selected if not any(tok in m for tok in exclude_tokens)]
    return selected


def run_modules(
    modules: list[str],
    jobs: int,
    timeout: float,
    quiet: bool,
    stream: bool = True,
    retry: int = 0,
) -> list[ModuleResult]:
    """Run modules in parallel subprocesses; return results in input order.

    ``retry`` re-runs a failing module up to N extra times.  The retry only
    applies to FAILED / ERROR results (never to a timeout, which is slow by
    definition); a module that passes on a retry is reported as OK with the
    ``flaky`` flag set so the flake stays visible in the summary.
    """
    if not modules:
        return []
    total = len(modules)
    done = 0
    results: dict[str, ModuleResult] = {}
    attempts: dict[str, int] = {m: 0 for m in modules}

    def report(result: ModuleResult) -> None:
        nonlocal done
        done += 1
        results[result.module] = result
        if stream and not quiet:
            print(
                f"[{done:>3}/{total}] {result.module:<36} Ran {result.tests:>3} / {result.label:<24} {result.elapsed:6.2f}s",
                flush=True,
            )

    workers = max(1, min(jobs, total))
    scheduled = order_modules_lpt(modules) if workers > 1 else list(modules)
    if workers == 1:
        for module in scheduled:
            report(_run_module(module, timeout))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(_run_module, module, timeout): module for module in scheduled}
            for future in concurrent.futures.as_completed(future_map):
                report(future.result())
    for attempt in range(1, retry + 1):
        retryable = [
            m
            for m in modules
            if m in results and not results[m].ok and results[m].status in ("FAILED", "ERROR")
        ]
        if not retryable:
            break
        if not quiet:
            print(f"\n[retry {attempt}/{retry}] re-running {len(retryable)} failing module(s): {', '.join(retryable)}")
        retry_results: list[ModuleResult] = []
        if workers == 1:
            for module in retryable:
                retry_results.append(_run_module(module, timeout))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(retryable)))) as pool:
                retry_results = list(pool.map(lambda m: _run_module(m, timeout), retryable))
        for previous, fresh in zip(retryable, retry_results):
            attempts[previous] += 1
            if fresh.ok:
                fresh.flaky = True
                fresh.detail = f"passed on retry (attempt {attempts[previous] + 1})"
                results[previous] = fresh
            else:
                # Keep the original failure output, but note the extra attempt.
                failed = results[previous]
                failed.detail = (failed.detail + f" (still failing after {attempts[previous] + 1} attempts)").strip()
    return [results[m] for m in modules if m in results]


def _failure_details(
    results: list[ModuleResult],
    max_chars: int = TEST_GATE_FAILURE_OUTPUT_CHARS,
) -> None:
    failed = [r for r in results if not r.ok]
    if not failed:
        return
    print("\n" + "=" * 72)
    print("FAILURE DETAILS")
    print("=" * 72)
    for result in failed:
        print(f"\n--- {result.module} ({result.label}, exit={result.returncode}, {result.elapsed:.2f}s) ---")
        output = (result.output or "").strip()
        if result.detail:
            print(f"[{result.detail}]")
        if len(output) > max_chars:
            marker = f"\n... [truncated {len(output) - max_chars} chars] ...\n"
            print(clip_head_tail(output, max_chars, marker))
        else:
            print(output)


def _print_summary(results: list[ModuleResult], wall: float, jobs: int, title: str = "SUMMARY") -> int:
    total = len(results)
    passed = sum(1 for r in results if r.ok)
    failed = total - passed
    tests = sum(r.tests for r in results)
    skipped = sum(r.skipped for r in results)
    failures = sum(r.failures for r in results)
    errors = sum(r.errors for r in results)
    flaky = [r.module for r in results if r.flaky]
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)
    print(f"Modules : {total} total, {passed} passed, {failed} failed")
    print(f"Tests   : {tests} ran, {skipped} skipped, {failures} failures, {errors} errors")
    print(f"Elapsed : {wall:.2f}s (jobs={jobs}, sum of module times={sum(r.elapsed for r in results):.2f}s)")
    if flaky:
        print(f"Flaky   : {', '.join(flaky)} (passed on retry)")
    if failed:
        names = ", ".join(r.module for r in results if not r.ok)
        print(f"Result  : FAIL ({failed} module(s): {names})")
    else:
        print("Result  : PASS")
    return 0 if failed == 0 else 1


def _print_failures_quiet(results: list[ModuleResult]) -> None:
    failed = [r for r in results if not r.ok]
    if failed:
        print("Failed modules:")
        for r in failed:
            print(f"  - {r.module}: {r.label} (exit={r.returncode}, {r.elapsed:.2f}s)")
    flaky = [r for r in results if r.flaky]
    if flaky:
        print("Flaky modules (passed on retry): " + ", ".join(r.module for r in flaky))


# ---------------------------------------------------------------------------
# impact matrix soft warning step (Item44/45 Wave 0 guardrail)
# ---------------------------------------------------------------------------
def run_impact_matrix_soft_check(*, quiet: bool = False, timeout: float = 4.0) -> list[str]:
    """Run ``tools/check_impact_matrix.py`` as a soft-warning step.

    Never changes the gate exit code; bounded by ``timeout`` (<=5s) so the
    existing gate logic slows down by at most a few seconds.
    """
    script = ROOT / "tools" / "check_impact_matrix.py"
    if not script.is_file():
        return []
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception as exc:
        lines = [f"[impact-matrix] skipped: {exc}"]
        if not quiet:
            print(lines[0], flush=True)
        return lines
    lines = [ln.rstrip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if quiet:
        lines = [ln for ln in lines if "[WARN]" in ln or "warnings=" in ln]
    elif lines:
        print("\n".join(lines), flush=True)
    return lines


def _validate_jobs(jobs: int) -> int:
    if jobs < 1:
        raise SystemExit("--jobs must be >= 1")
    return jobs


# ---------------------------------------------------------------------------
# subcommands
# ---------------------------------------------------------------------------
def cmd_full(args: argparse.Namespace) -> int:
    modules = filter_modules(
        discover_modules(),
        only=getattr(args, "only", None),
        exclude=getattr(args, "exclude", None),
    )
    if not modules:
        print(f"No test modules matched under {TESTS_DIR}", file=sys.stderr)
        return 1
    jobs = _validate_jobs(args.jobs)
    if not args.quiet:
        print(f"test_gate full: {len(modules)} modules, jobs={jobs}")
    start = time.perf_counter()
    results = run_modules(modules, jobs, args.timeout, args.quiet, retry=args.retry)
    wall = time.perf_counter() - start
    if not args.quiet:
        _failure_details(results)
    else:
        _print_failures_quiet(results)
    rc = _print_summary(results, wall, jobs, title="FULL SUMMARY")
    run_impact_matrix_soft_check(quiet=args.quiet)
    return rc


def cmd_fast(args: argparse.Namespace) -> int:
    all_modules = discover_modules()
    fast_modules = filter_modules(
        [m for m in all_modules if m not in FAST_EXCLUDE],
        only=getattr(args, "only", None),
        exclude=getattr(args, "exclude", None),
    )
    if args.list:
        print(f"Fast subset: {len(fast_modules)}/{len(all_modules)} modules")
        for module in fast_modules:
            print(f"  {module}")
        print(f"Excluded slow modules ({len(FAST_EXCLUDE)}):")
        for module in sorted(FAST_EXCLUDE):
            print(f"  {module}")
        return 0
    if not fast_modules:
        print(f"No fast test modules matched under {TESTS_DIR}", file=sys.stderr)
        return 1
    jobs = _validate_jobs(args.jobs)
    if not args.quiet:
        print(
            f"test_gate fast: {len(fast_modules)}/{len(all_modules)} modules "
            f"(excluded {len(all_modules) - len(fast_modules)} slow), jobs={jobs}"
        )
    start = time.perf_counter()
    results = run_modules(fast_modules, jobs, args.timeout, args.quiet, retry=args.retry)
    wall = time.perf_counter() - start
    if not args.quiet:
        _failure_details(results)
    else:
        _print_failures_quiet(results)
    rc = _print_summary(results, wall, jobs, title="FAST SUMMARY")
    run_impact_matrix_soft_check(quiet=args.quiet)
    return rc


def cmd_timing(args: argparse.Namespace) -> int:
    modules = discover_modules()
    if not modules:
        print(f"No test modules found under {TESTS_DIR}", file=sys.stderr)
        return 1
    jobs = _validate_jobs(args.jobs)
    if not args.quiet:
        print(f"test_gate timing: {len(modules)} modules, jobs={jobs}")
    start = time.perf_counter()
    results = run_modules(modules, jobs, args.timeout, args.quiet, stream=False)
    wall = time.perf_counter() - start
    ordered = sorted(results, key=lambda r: r.elapsed, reverse=True)
    if args.top and args.top > 0:
        ordered = ordered[: args.top]
    print(f"\nPer-module timing (slowest first, jobs={jobs}):")
    print(f"{'rank':>4}  {'module':<38} {'Ran':>4}  {'status':<22} {'wall(s)':>8}")
    print("-" * 84)
    for rank, result in enumerate(ordered, start=1):
        print(
            f"{rank:>4}  {result.module:<38} {result.tests:>4}  {result.label:<22} {result.elapsed:>8.2f}"
        )
    failed = [r for r in results if not r.ok]
    print(
        f"\nTotal wall: {wall:.2f}s | sum of module times: {sum(r.elapsed for r in results):.2f}s | "
        f"slowest: {max((r.elapsed for r in results), default=0.0):.2f}s | "
        f"failed: {len(failed)}"
    )
    return 0 if not failed else 1


def cmd_affected(args: argparse.Namespace) -> int:
    all_modules = discover_modules()
    if args.list:
        print("Affected-path mapping rules (repo-relative regex -> test modules):")
        for pattern, targets in AFFECTED_RULES:
            shown = ", ".join(t.replace("{1}", "<stem>") for t in targets)
            print(f"  {pattern}\n      -> {shown}")
        print(
            "\nFallback: when a path matches no rule, keyword overlap between path tokens "
            "and test module names is tried; if still nothing matches, the full suite is run."
        )
        return 0
    if not args.paths:
        print("affected requires at least one path (or use --list)", file=sys.stderr)
        return 2
    modules, per_path = map_affected_paths(args.paths, all_modules)
    if not args.quiet:
        print("Affected mapping:")
        for raw, matched in per_path.items():
            shown = ", ".join(matched) if matched else "(no match)"
            print(f"  {raw} -> {shown}")
    jobs = _validate_jobs(args.jobs)
    if not modules:
        print(
            f"No test modules matched {', '.join(args.paths)}; falling back to full suite.",
            file=sys.stderr,
        )
        start = time.perf_counter()
        results = run_modules(all_modules, jobs, args.timeout, args.quiet, retry=args.retry)
        wall = time.perf_counter() - start
        if not args.quiet:
            _failure_details(results)
        else:
            _print_failures_quiet(results)
        rc = _print_summary(results, wall, jobs, title="AFFECTED (FULL FALLBACK) SUMMARY")
        run_impact_matrix_soft_check(quiet=args.quiet)
        return rc
    if not args.quiet:
        print(f"test_gate affected: {len(modules)} matched module(s), jobs={jobs}")
    start = time.perf_counter()
    results = run_modules(modules, jobs, args.timeout, args.quiet, retry=args.retry)
    wall = time.perf_counter() - start
    if not args.quiet:
        _failure_details(results)
    else:
        _print_failures_quiet(results)
    rc = _print_summary(results, wall, jobs, title="AFFECTED SUMMARY")
    run_impact_matrix_soft_check(quiet=args.quiet)
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="test_gate.py",
        description="Parallel test gate: full / fast / affected / timing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_run_options(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--jobs",
            "-j",
            type=int,
            default=DEFAULT_JOBS,
            help=f"parallel module workers (default: min(8, cpu_count()) = {DEFAULT_JOBS})",
        )
        p.add_argument(
            "--timeout",
            type=float,
            default=DEFAULT_TIMEOUT,
            help=f"per-module timeout in seconds, 0 disables (default: {DEFAULT_TIMEOUT:g})",
        )
        p.add_argument("--quiet", "-q", action="store_true", help="only print the summary")
        p.add_argument(
            "--retry",
            type=int,
            default=0,
            help="re-run a FAILED/ERROR module up to N extra times; a module that passes on "
            "retry is reported as OK (flaky) and does not fail the gate (default: 0)",
        )

    def add_filter_options(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--only",
            action="append",
            default=[],
            help="keep only modules matching any substring (repeatable or comma-separated)",
        )
        p.add_argument(
            "--exclude",
            action="append",
            default=[],
            help="skip modules matching any substring (repeatable or comma-separated)",
        )

    p_full = sub.add_parser("full", help="run all tests/test_*.py modules in parallel")
    add_run_options(p_full)
    add_filter_options(p_full)
    p_full.set_defaults(func=cmd_full)

    p_fast = sub.add_parser("fast", help="run the fast subset (slow modules excluded)")
    add_run_options(p_fast)
    add_filter_options(p_fast)
    p_fast.add_argument("--list", action="store_true", help="list fast/excluded modules and exit")
    p_fast.set_defaults(func=cmd_fast)

    p_timing = sub.add_parser("timing", help="measure per-module wall time, slowest first")
    add_run_options(p_timing)
    p_timing.add_argument("--top", type=int, default=0, help="show only the N slowest modules (0 = all)")
    p_timing.set_defaults(func=cmd_timing)

    p_affected = sub.add_parser("affected", help="run tests related to changed file paths")
    p_affected.add_argument("paths", nargs="*", help="changed file/directory paths")
    add_run_options(p_affected)
    p_affected.add_argument("--list", action="store_true", help="show the path->test mapping rules and exit")
    p_affected.set_defaults(func=cmd_affected)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
