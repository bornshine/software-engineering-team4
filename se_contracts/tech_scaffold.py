"""Deterministic 0-Token Web scaffold generator for TECH-001 (TG-BOOTSTRAP-TECH).

Supports ``html5-web`` and ``web-canvas-ts`` when ``SE_EXEC_LEAN_VERIFY=1``
(and ``SE_TECH_FORCE_LLM`` is not set). ``godot4-2d`` stays on the LLM path.
Intended for **first-pass** TECH-001 generation only: the scaffold is a pure
function of the contract and does not consume ``previous_feedback``. Callers
must route rework attempts (existing versions / rejection feedback) through
the feedback-aware LLM producer instead of regenerating identical bytes.

Guarantees:
- Exact contract alignment from ``ctx["state_event_contract"]`` / ``session.state_events``
  (zero invented ``ST_`` / ``EVT_`` / ``IN_`` identifiers).
- Full compliance with ``output_contract.required_files``, ``writable_paths``,
  ``TECH.SUBSTANTIVE.OUTPUTS``, ``real-entry/v1``, ``TotalMerger`` build+smoke,
  and ``release_evidence``.
- Zero forbidden literals (``Date.now``, ``new Date``, ``Math.random``,
  ``performance.now``, ``crypto.randomUUID``, ``localeCompare``,
  ``placeholder``, ``TODO``, ``占位``, ``未实现``, ``SKELETON``).
- Never emits platform-managed files ``game/tools/rule_runtime.*`` or
  ``game/src/platform/*``.
"""

from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
import yaml

from .entry_contract import (
    ENTRY_PHASE_TOKEN_ALIASES,
    ENTRY_INITIAL_STATE,
    ENTRY_STATES,
    derive_entry_initial_state,
    enum_tokens_from_value_type,
    map_phase_token_to_entry_state,
)
from .state_owner import atomic_write_text
from .visual_contract import (
    compile_visual_style_contract,
    render_godot_theme_tokens_gd,
    render_theme_tokens_css,
)
from .write_scope import is_path_allowed

SUPPORTED_WEB_ENGINES: Tuple[str, ...] = ("html5-web", "web-canvas-ts")

#: 已知历史框架生成模板版本（LF 归一化后 SHA-256），用于受管刷新白名单。
#: 旧版 replay 测试硬断言 ``playing``/强制特定导出；旧版 build.mjs 以首行
#: GENERATED_HEADER 判断是否接管 main.js，会误覆写 AI 接管后的入口。
#: 仅内容精确命中已知模板哈希时才允许刷新；AI/用户改写过的文件（即使保留
#: 头部注释）一律不覆盖（fail-closed）。
LEGACY_REPLAY_TEST_TEMPLATE_SHA256 = frozenset({
    "b76b672284dc27caabdfcd9c036ba9ee263453e931151337ee1e0a77d5a071c1",
})
LEGACY_BUILD_MJS_TEMPLATE_SHA256 = frozenset({
    "13442757d64f05331fae605bc425bf7d436f3e556eb90167d5e5f8b31b5bf796",
})
LEGACY_RUN_TESTS_TEMPLATE_SHA256 = frozenset({
    # Item45 Batch 3 之前（Item44 Wave 1 / Batch 1-2）的 web_canvas_ts_run_tests.mjs 模板
    "acdbbc4bc4dd7f53713e6e2c78e5ec4c520a6d9cfbcf1f934c2e13b00bff0a6d",
    # 892459e 基线模板（含 clipTestOutput 2000，但无 scenarios 目录/作用域更新）
    "efb0a47600923e2c14fe80ad6830287454c68924fb2ee4376af42606ececcf00",
    # 更早历史模板：失败详情硬截断 slice(0, 400)（proj-23a103-ab8a 现有总工程实测版本）
    "f70a70686b6f121767b938d5f204ba8809143580935745ef792f33e8626f7da0",
})
#: Item45 Batch 3 之前的 html5-web run_smoke_tests.mjs 历史模板（未覆盖 tests/replay.test.mjs）
LEGACY_RUN_SMOKE_TESTS_TEMPLATE_SHA256 = frozenset({
    "2e206bac768eaee129c5969aaf322ee245f520351c279dd76125c8d0688de240",
})
#: Wave1 之前所有历史版本共用的旧版 styles.css 模板（960px 固定画布把
#: 开始按钮挤出 1280x720 视口；仅内容精确命中该历史模板哈希时刷新，
#: AI/用户改写过的样式绝不覆盖）。
LEGACY_STYLES_CSS_TEMPLATE_SHA256 = frozenset({
    "41f5cefe7668d253d1d10e797ec9be87106053368f27af7270a21f5394acfdeb",
    # Item46 Phase 1A 之前的暗色硬编码模板（game/styles.css 写域开放前）
    "7a76142bbe77fe4bb3b10773052b9de7d5ec4fb8e10e630679a307ce58dd6da2",
    # 早期 960px 固定画布与当前模板组合的历史等价形态（回归测试构造）
    "5ea96777200ac621213770034b44093e965b3c003a5f09008d639e5901dd95d7",
    # html5-web 插件早期骨架 fallback 样式（与上述同属旧版受管模板）
    "dbd79c2116448202219adc49e2ed1be58eeb5c009ce13b4024fb4ad13218055b",
})
#: Item46 Phase 1A 之前的 html5_media_runtime.mjs 模板（未提供 drawManagedAsset /
#: drawnAssets 遥测）；仅命中历史内容哈希时允许受管刷新，AI/用户改写文件绝不覆盖。
LEGACY_HTML5_MEDIA_RUNTIME_TEMPLATE_SHA256 = frozenset({
    "c06a2a022f547ae2589d568d88ff72a512b67def60369a30485eabdab2bf5baa",
})
#: 兼容别名（便于审计/测试按模板名直接引用同一白名单）。
LEGACY_STYLES_CSS_SHA256 = LEGACY_STYLES_CSS_TEMPLATE_SHA256
LEGACY_HTML5_MEDIA_RUNTIME_SHA256 = LEGACY_HTML5_MEDIA_RUNTIME_TEMPLATE_SHA256
REPLAY_TEST_TEMPLATE_MARKER = "// Contract and authoritative replay harness interface test (node:test)."
BUILD_MJS_TEMPLATE_MARKER = "// Zero-dependency offline TypeScript-to-ESM builder (Node 20/22/24)."
RUN_TESTS_TEMPLATE_MARKER = "// Zero-dependency Node test runner for web-canvas-ts projects."

PLATFORM_MANAGED_EXCLUDED_PATHS = frozenset({
    "game/tools/rule_runtime.mjs",
    "game/tools/rule_runtime.gd",
})
PLATFORM_MANAGED_EXCLUDED_PREFIXES: Tuple[str, ...] = (
    "game/src/platform/",
)

_MARKDOWN_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_PHASE_ALIASES_FOR_JS = dict(ENTRY_PHASE_TOKEN_ALIASES)


def supports_deterministic_web_tech(engine_plugin_id: Optional[str]) -> bool:
    """Return True when the engine plugin uses the deterministic 0-Token Web TECH-001 scaffold."""
    return str(engine_plugin_id or "").strip().lower() in SUPPORTED_WEB_ENGINES


def _is_excluded_platform_path(rel_path: str) -> bool:
    return rel_path in PLATFORM_MANAGED_EXCLUDED_PATHS or any(
        rel_path.startswith(prefix) for prefix in PLATFORM_MANAGED_EXCLUDED_PREFIXES
    )


def _normalize_posix_rel(raw: Any) -> str:
    text = str(raw or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ":" in text:
        return ""
    parts = text.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return ""
    return "/".join(parts)


def _default_for_value_type(value_type: Any) -> Any:
    vt = str(value_type or "").strip().lower()
    if vt in ("bool", "boolean"):
        return False
    if vt in ("int", "integer", "long"):
        return 0
    if vt in ("float", "double", "number", "decimal"):
        return 0
    if vt in ("list", "array"):
        return []
    if vt in ("dict", "map", "object", "record"):
        return {}
    return ""


def _item_attr(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _resolve_project_title(session: Any, bundle: Any) -> str:
    manifest = getattr(bundle, "manifest", None) if bundle is not None else None
    pname = str(getattr(manifest, "project_name", "") or "").strip()
    if pname:
        return pname
    sess_name = str(getattr(session, "project_name", "") or "").strip()
    if sess_name:
        return sess_name
    md = str(getattr(bundle, "master_gdd_markdown", "") or "") if bundle is not None else ""
    m = _MARKDOWN_H1_RE.search(md)
    if m and m.group(1).strip():
        return m.group(1).strip()[:80]
    pid = str(getattr(session, "project_id", "") or "").strip()
    if pid:
        return pid
    return "HTML5 Game"


def _extract_contract(session: Any, bundle: Any, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Build exact, deduplicated state/event/input contract data from ctx & session."""
    ctx_contract = ctx.get("state_event_contract") if isinstance(ctx.get("state_event_contract"), dict) else {}
    sess_contract = getattr(session, "state_events", None) if session is not None else None

    sess_states_by_id: Dict[str, Any] = {}
    for st in (getattr(sess_contract, "states", None) or []):
        sid = str(_item_attr(st, "id", "") or "").strip()
        if sid and sid not in sess_states_by_id:
            sess_states_by_id[sid] = st

    sess_events_by_id: Dict[str, Any] = {}
    for ev in (getattr(sess_contract, "events", None) or []):
        eid = str(_item_attr(ev, "id", "") or "").strip()
        if eid and eid not in sess_events_by_id:
            sess_events_by_id[eid] = ev

    sess_inputs_list = list(getattr(sess_contract, "inputs", None) or [])
    sess_inputs_by_id: Dict[str, Any] = {}
    for inp in sess_inputs_list:
        iid = str(_item_attr(inp, "id", "") or "").strip()
        if iid and iid not in sess_inputs_by_id:
            sess_inputs_by_id[iid] = inp

    states: List[Dict[str, Any]] = []
    seen_states: set[str] = set()
    raw_states = list(ctx_contract.get("states") or []) or list(getattr(sess_contract, "states", None) or [])
    for item in raw_states:
        sid = str(_item_attr(item, "id", "") or "").strip()
        if not sid or sid in seen_states:
            continue
        seen_states.add(sid)
        src = sess_states_by_id.get(sid)
        vtype = str(_item_attr(item, "value_type") or _item_attr(src, "value_type") or "string").strip()
        owner_req = str(_item_attr(item, "owner_req") or _item_attr(item, "req_id") or _item_attr(src, "owner_req") or "").strip()
        if isinstance(item, dict) and "default" in item and item["default"] is not None:
            default_val = item["default"]
        elif isinstance(item, dict) and "initial" in item and item["initial"] is not None:
            default_val = item["initial"]
        elif src is not None and _item_attr(src, "default") is not None:
            default_val = _item_attr(src, "default")
        elif src is not None and _item_attr(src, "initial") is not None:
            default_val = _item_attr(src, "initial")
        else:
            default_val = _default_for_value_type(vtype)
        entry: Dict[str, Any] = {"id": sid, "value_type": vtype, "default": default_val}
        if owner_req:
            entry["owner_req"] = owner_req
        states.append(entry)

    events: List[Dict[str, Any]] = []
    seen_events: set[str] = set()
    raw_events = list(ctx_contract.get("events") or []) or list(getattr(sess_contract, "events", None) or [])
    for item in raw_events:
        eid = str(_item_attr(item, "id", "") or "").strip()
        if not eid or eid in seen_events:
            continue
        seen_events.add(eid)
        src = sess_events_by_id.get(eid)
        owner_req = str(_item_attr(item, "owner_req") or _item_attr(item, "req_id") or _item_attr(src, "owner_req") or "").strip()
        entry = {"id": eid}
        if owner_req:
            entry["owner_req"] = owner_req
        events.append(entry)

    inputs: List[Dict[str, Any]] = []
    seen_inputs: set[Tuple[str, str]] = set()
    raw_inputs = list(ctx_contract.get("inputs") or []) or sess_inputs_list
    for item in raw_inputs:
        iid = str(_item_attr(item, "id", "") or "").strip()
        if not iid:
            continue
        src = sess_inputs_by_id.get(iid)
        req_id = str(_item_attr(item, "req_id") or _item_attr(item, "owner_req") or _item_attr(src, "req_id") or "").strip()
        key = (iid, req_id)
        if key in seen_inputs:
            continue
        seen_inputs.add(key)
        entry = {"id": iid}
        if req_id:
            entry["req_id"] = req_id
        inputs.append(entry)

    project_id = str(getattr(session, "project_id", "") or "web-game").strip() or "web-game"
    spec_version = str(getattr(session, "spec_version", "") or ctx.get("spec_version") or "v1.0.0").strip() or "v1.0.0"
    contract_sha256 = str(getattr(sess_contract, "contract_sha256", "") or "").strip()
    system_declarations = (
        ctx.get("system_declarations")
        or ctx.get("sys_declarations")
        or None
    )
    entry_initial_state = derive_entry_initial_state(
        state_events={"states": states},
        system_declarations=system_declarations,
        default=ENTRY_INITIAL_STATE,
    )
    # 未填默认值的 phase 类枚举状态与派生入口初值对齐（READY→ready 等），
    # 避免契约注册表对 phase 生成空串，与 SYS 声明初值冲突。
    for st in states:
        if st.get("default") not in (None, ""):
            continue
        tokens = enum_tokens_from_value_type(st.get("value_type"))
        matched = next(
            (tok for tok in tokens
             if map_phase_token_to_entry_state(tok) == entry_initial_state),
            None,
        )
        if matched is not None:
            st["default"] = matched
    meta = {
        "project_id": project_id,
        "spec_version": spec_version,
        "contract_sha256": contract_sha256,
        "state_count": len(states),
        "event_count": len(events),
        "input_count": len(inputs),
        "entry_initial_state": entry_initial_state,
    }
    return {"states": states, "events": events, "inputs": inputs, "meta": meta}


def _render_state_event_contract_yaml(contract: Dict[str, Any]) -> str:
    doc = {
        "schema_version": "state_event_contract/v1",
        "project_id": contract["meta"]["project_id"],
        "spec_version": contract["meta"]["spec_version"],
        "contract_sha256": contract["meta"]["contract_sha256"],
        "states": contract["states"],
        "events": contract["events"],
        "inputs": contract["inputs"],
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _render_save_schema_yaml(contract: Dict[str, Any]) -> str:
    fields: Dict[str, Any] = {}
    for st in contract["states"]:
        fields[st["id"]] = {
            "type": st["value_type"],
            "default": st["default"],
            **({"owner_req": st["owner_req"]} if st.get("owner_req") else {}),
        }
    entry_initial = str(
        contract["meta"].get("entry_initial_state") or ENTRY_INITIAL_STATE
    )
    if entry_initial not in ENTRY_STATES:
        entry_initial = ENTRY_INITIAL_STATE
    doc = {
        "schema_version": "save_schema/v1",
        "project_id": contract["meta"]["project_id"],
        "spec_version": contract["meta"]["spec_version"],
        "contract_sha256": contract["meta"]["contract_sha256"],
        "envelope": {
            "version": {"type": "int", "default": 1},
            "seq": {"type": "int", "default": 0},
            "entry_state": {"type": "string", "default": entry_initial},
        },
        "states": fields,
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _render_contract_registry_js(contract: Dict[str, Any], engine_id: str) -> str:
    initial_state = {st["id"]: st["default"] for st in contract["states"]}
    meta = {**contract["meta"], "engine_plugin_id": engine_id}
    return (
        "// Contract registry aligned with state_event_contract.\n"
        f"export const CONTRACT_META = Object.freeze({json.dumps(meta, ensure_ascii=False, indent=2)});\n\n"
        f"export const STATES = Object.freeze({json.dumps(contract['states'], ensure_ascii=False, indent=2)});\n\n"
        f"export const EVENTS = Object.freeze({json.dumps(contract['events'], ensure_ascii=False, indent=2)});\n\n"
        f"export const INPUTS = Object.freeze({json.dumps(contract['inputs'], ensure_ascii=False, indent=2)});\n\n"
        f"export const INITIAL_STATE = Object.freeze({json.dumps(initial_state, ensure_ascii=False, indent=2)});\n\n"
        "export const STATE_IDS = Object.freeze(STATES.map((entry) => entry.id));\n"
        "export const EVENT_IDS = Object.freeze(EVENTS.map((entry) => entry.id));\n"
        "export const INPUT_IDS = Object.freeze(Array.from(new Set(INPUTS.map((entry) => entry.id))));\n\n"
        "export function cloneInitialState(overrides = {}) {\n"
        "  const base = {};\n"
        "  for (const key of Object.keys(INITIAL_STATE)) {\n"
        "    const value = INITIAL_STATE[key];\n"
        "    if (Array.isArray(value)) {\n"
        "      base[key] = value.slice();\n"
        "    } else if (value && typeof value === \"object\") {\n"
        "      base[key] = { ...value };\n"
        "    } else {\n"
        "      base[key] = value;\n"
        "    }\n"
        "  }\n"
        "  if (overrides && typeof overrides === \"object\") {\n"
        "    for (const key of Object.keys(overrides)) {\n"
        "      base[key] = overrides[key];\n"
        "    }\n"
        "  }\n"
        "  return base;\n"
        "}\n"
    )


def _render_index_html(
    title: str,
    engine_id: str,
    initial_state: str = ENTRY_INITIAL_STATE,
    *,
    chrome_mode: str = "minimal_integrated",
) -> str:
    safe_title = html.escape(title, quote=True)
    safe_engine = html.escape(engine_id, quote=True)
    initial = initial_state if initial_state in ENTRY_STATES else ENTRY_INITIAL_STATE
    minimal = str(chrome_mode or "").strip().lower() == "minimal_integrated"
    engine_class = "hud-engine sr-only" if minimal else "hud-engine"
    phase_class = "hud-phase sr-only" if minimal else "hud-phase"
    state_class = "hud-state hud-state-minimal" if minimal else "hud-state"
    engine_extra = ' aria-hidden="true"' if minimal else ""
    phase_extra = ' aria-hidden="true"' if minimal else ""
    return (
        "<!doctype html>\n"
        "<html lang=\"zh-CN\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"  <title>{safe_title}</title>\n"
        "  <link rel=\"stylesheet\" href=\"./styles/theme_tokens.css\" />\n"
        "  <link rel=\"stylesheet\" href=\"./styles.css\" />\n"
        "</head>\n"
        "<body>\n"
        "  <main id=\"game-root\" class=\"game-shell\">\n"
        "    <header id=\"hud\" class=\"game-hud\">\n"
        "      <div class=\"hud-meta\">\n"
        f"        <h1 class=\"hud-title\">{safe_title}</h1>\n"
        f"        <span class=\"{engine_class}\"{engine_extra}>{safe_engine}</span>\n"
        "      </div>\n"
        "      <div class=\"hud-controls\">\n"
        "        <button data-testid=\"game-start\" type=\"button\" class=\"hud-start\">开始</button>\n"
        f"        <output data-testid=\"game-state\" data-game-state=\"{initial}\" class=\"{state_class}\">{initial}</output>\n"
        f"        <output id=\"game-phase\" data-game-phase=\"boot\" class=\"{phase_class}\"{phase_extra}>boot</output>\n"
        "      </div>\n"
        "    </header>\n"
        "    <section class=\"stage-wrap\">\n"
        "      <canvas id=\"game-canvas\" width=\"960\" height=\"540\"></canvas>\n"
        "    </section>\n"
        "    <section id=\"hud-log\" class=\"hud-log\" aria-live=\"polite\"></section>\n"
        "  </main>\n"
        "  <script type=\"module\" src=\"./src/main.js\"></script>\n"
        "</body>\n"
        "</html>\n"
    )


def _render_styles_css() -> str:
    return (
        "/* Managed scaffold stylesheet: consumes theme_tokens.css variables with accessible fallbacks. */\n"
        ":root {\n"
        "  color-scheme: light dark;\n"
        "  font-family: var(--se-font-ui, \"Segoe UI\", \"Microsoft YaHei\", system-ui, sans-serif);\n"
        "  background: var(--se-page-bg, #F4F3EF);\n"
        "  color: var(--se-ink-primary, #1F2628);\n"
        "}\n"
        "* { box-sizing: border-box; }\n"
        "html, body {\n"
        "  margin: 0;\n"
        "  min-height: 100vh;\n"
        "  overflow-y: auto;\n"
        "  background: var(--se-page-bg, #F4F3EF);\n"
        "  color: var(--se-ink-primary, #1F2628);\n"
        "}\n"
        ".game-shell {\n"
        "  min-height: 100vh;\n"
        "  width: min(100%, 1040px);\n"
        "  margin: 0 auto;\n"
        "  padding: 16px;\n"
        "  display: flex;\n"
        "  flex-direction: column;\n"
        "  gap: 12px;\n"
        "}\n"
        ".game-hud {\n"
        "  display: flex;\n"
        "  flex-wrap: wrap;\n"
        "  align-items: center;\n"
        "  justify-content: space-between;\n"
        "  gap: 12px;\n"
        "  padding: 12px 16px;\n"
        "  border: 1px solid var(--se-surface-border, #B9B6AC);\n"
        "  border-radius: 10px;\n"
        "  background: var(--se-surface-card, #E3E1D9);\n"
        "  color: var(--se-ink-primary, #1F2628);\n"
        "}\n"
        ".hud-meta { display: flex; flex-direction: column; gap: 2px; }\n"
        ".hud-title { margin: 0; font-size: var(--se-title-px, 20px); letter-spacing: 0.02em; }\n"
        ".hud-engine { font-size: 12px; color: var(--se-ink-muted, #4E5C60); }\n"
        ".hud-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }\n"
        ".hud-start {\n"
        "  padding: 8px 18px;\n"
        "  border: 1px solid var(--se-accent-primary, #2E6F7E);\n"
        "  border-radius: 8px;\n"
        "  background: var(--se-accent-primary, #2E6F7E);\n"
        "  color: var(--se-page-bg, #F4F3EF);\n"
        "  font-size: 14px;\n"
        "  cursor: pointer;\n"
        "}\n"
        ".hud-start:hover { background: var(--se-accent-secondary, #4A7D6B); }\n"
        ".hud-state, .hud-phase {\n"
        "  padding: 6px 10px;\n"
        "  border-radius: 6px;\n"
        "  border: 1px solid var(--se-surface-border, #B9B6AC);\n"
        "  background: var(--se-stage-bg, #ECEBE5);\n"
        "  font-size: 13px;\n"
        "  color: var(--se-ink-primary, #1F2628);\n"
        "}\n"
        ".hud-state-minimal {\n"
        "  padding: 2px 6px;\n"
        "  border-color: transparent;\n"
        "  background: transparent;\n"
        "  color: var(--se-ink-muted, #4E5C60);\n"
        "  font-size: 11px;\n"
        "  opacity: 0.78;\n"
        "}\n"
        ".sr-only {\n"
        "  position: absolute;\n"
        "  width: 1px;\n"
        "  height: 1px;\n"
        "  padding: 0;\n"
        "  margin: -1px;\n"
        "  overflow: hidden;\n"
        "  clip: rect(0, 0, 0, 0);\n"
        "  white-space: nowrap;\n"
        "  border: 0;\n"
        "}\n"
        ".stage-wrap { display: flex; justify-content: center; width: 100%; }\n"
        "#game-canvas {\n"
        "  width: auto;\n"
        "  max-width: 100%;\n"
        "  max-height: calc(100vh - 220px);\n"
        "  height: auto;\n"
        "  display: block;\n"
        "  border-radius: 10px;\n"
        "  border: 1px solid var(--se-surface-border, #B9B6AC);\n"
        "  background: var(--se-stage-bg, #ECEBE5);\n"
        "}\n"
        ".hud-log {\n"
        "  min-height: 28px;\n"
        "  font-size: 13px;\n"
        "  color: var(--se-ink-muted, #4E5C60);\n"
        "}\n"
    )


def _render_main_js(
    title: str, engine_id: str, initial_state: str = ENTRY_INITIAL_STATE
) -> str:
    title_lit = json.dumps(title, ensure_ascii=False)
    engine_lit = json.dumps(engine_id, ensure_ascii=False)
    initial = initial_state if initial_state in ENTRY_STATES else ENTRY_INITIAL_STATE
    initial_lit = json.dumps(initial)
    entry_states_lit = json.dumps(list(ENTRY_STATES))
    return (
        "// Zero-build ES Module entry aligned with state_event_contract.\n"
        "import {\n"
        "  CONTRACT_META,\n"
        "  EVENTS,\n"
        "  EVENT_IDS,\n"
        "  INITIAL_STATE,\n"
        "  INPUTS,\n"
        "  INPUT_IDS,\n"
        "  STATES,\n"
        "  STATE_IDS,\n"
        "  cloneInitialState,\n"
        "} from \"./contracts/contract_registry.js\";\n\n"
        f"export const GAME_TITLE = {title_lit};\n"
        f"export const ENGINE_PLUGIN_ID = {engine_lit};\n"
        f"export const ENTRY_STATES = Object.freeze({entry_states_lit});\n\n"
        "let activeHost = null;\n\n"
        "export function createEventBus() {\n"
        "  const listeners = new Map();\n"
        "  return {\n"
        "    on(eventId, handler) {\n"
        "      if (typeof handler !== \"function\") return () => {};\n"
        "      const key = String(eventId || \"\");\n"
        "      if (!listeners.has(key)) listeners.set(key, []);\n"
        "      const list = listeners.get(key);\n"
        "      list.push(handler);\n"
        "      return () => {\n"
        "        const idx = list.indexOf(handler);\n"
        "        if (idx >= 0) list.splice(idx, 1);\n"
        "      };\n"
        "    },\n"
        "    emit(eventId, payload = {}, seq = 0) {\n"
        "      const key = String(eventId || \"\");\n"
        "      const list = listeners.get(key) || [];\n"
        "      const record = { event: key, payload, seq };\n"
        "      for (const handler of list.slice()) {\n"
        "        handler(record);\n"
        "      }\n"
        "      return record;\n"
        "    },\n"
        "  };\n"
        "}\n\n"
        "export function createGameStore(initialOverrides = {}) {\n"
        "  const bus = createEventBus();\n"
        "  const state = {\n"
        f"    entryState: {initial_lit},\n"
        "    phase: \"boot\",\n"
        "    seq: 0,\n"
        "    tick: 0,\n"
        "    values: cloneInitialState(initialOverrides),\n"
        "    eventLog: [],\n"
        "    lastInput: null,\n"
        "  };\n\n"
        "  function setEntryState(nextState) {\n"
        "    if (ENTRY_STATES.includes(nextState)) {\n"
        "      state.entryState = nextState;\n"
        "    }\n"
        "    return state.entryState;\n"
        "  }\n\n"
        "  function dispatchEvent(eventId, payload = {}) {\n"
        "    state.seq += 1;\n"
        "    const rec = bus.emit(eventId, payload, state.seq);\n"
        "    state.eventLog.push(rec);\n"
        "    if (state.eventLog.length > 64) {\n"
        "      state.eventLog.shift();\n"
        "    }\n"
        "    return rec;\n"
        "  }\n\n"
        "  function dispatchInput(inputId, context = {}) {\n"
        "    state.seq += 1;\n"
        "    const action = { input: String(inputId || \"\"), context, seq: state.seq };\n"
        "    state.lastInput = action;\n"
        "    if (state.phase === \"boot\") {\n"
        "      state.phase = \"active\";\n"
        "    }\n"
        "    if (activeHost && typeof activeHost.onInput === \"function\") {\n"
        "      activeHost.onInput(action, state);\n"
        "    }\n"
        "    return action;\n"
        "  }\n\n"
        "  function stepFrame(dtMs = 16) {\n"
        "    const clamped = Math.max(0, Math.min(100, Number(dtMs) || 0));\n"
        "    state.tick += 1;\n"
        "    if (activeHost && typeof activeHost.onTick === \"function\") {\n"
        "      activeHost.onTick(clamped, state);\n"
        "    }\n"
        "    return { tick: state.tick, dtMs: clamped, entryState: state.entryState };\n"
        "  }\n\n"
        "  function snapshot() {\n"
        "    return {\n"
        "      entryState: state.entryState,\n"
        "      phase: state.phase,\n"
        "      seq: state.seq,\n"
        "      tick: state.tick,\n"
        "      values: { ...state.values },\n"
        "      eventLog: state.eventLog.slice(),\n"
        "      lastInput: state.lastInput,\n"
        "    };\n"
        "  }\n\n"
        "  return {\n"
        "    bus,\n"
        "    state,\n"
        "    setEntryState,\n"
        "    dispatchEvent,\n"
        "    dispatchInput,\n"
        "    stepFrame,\n"
        "    snapshot,\n"
        "  };\n"
        "}\n\n"
        "export function mountHost(host) {\n"
        "  activeHost = host && typeof host === \"object\" ? host : null;\n"
        "  return activeHost;\n"
        "}\n\n"
        "export function getMountedHost() {\n"
        "  return activeHost;\n"
        "}\n\n"
        "export function getRuntimeTelemetry() {\n"
        "  if (typeof window === \"undefined\") return null;\n"
        "  if (!window.__SE_RUNTIME_TELEMETRY__) {\n"
        "    window.__SE_RUNTIME_TELEMETRY__ = {\n"
        "      loadedSvgCount: 0,\n"
        "      renderedSvgCount: 0,\n"
        "      audioLoadedCount: 0,\n"
        "      audioDecodedCount: 0,\n"
        "      audioPlayedCount: 0,\n"
        "    };\n"
        "  }\n"
        "  return window.__SE_RUNTIME_TELEMETRY__;\n"
        "}\n\n"
        "export function bumpRuntimeTelemetry(key, delta = 1) {\n"
        "  const telemetry = getRuntimeTelemetry();\n"
        "  if (!telemetry || typeof key !== \"string\" || !key) return telemetry;\n"
        "  telemetry[key] = Number(telemetry[key] || 0) + Number(delta || 0);\n"
        "  return telemetry;\n"
        "}\n\n"
        "export function renderCanvas(ctx, width, height, store) {\n"
        "  if (!ctx) return;\n"
        "  ctx.fillStyle = \"#141b24\";\n"
        "  ctx.fillRect(0, 0, width, height);\n"
        "  ctx.strokeStyle = \"rgba(96, 145, 204, 0.22)\";\n"
        "  ctx.lineWidth = 1;\n"
        "  for (let x = 0; x <= width; x += 64) {\n"
        "    ctx.beginPath();\n"
        "    ctx.moveTo(x, 0);\n"
        "    ctx.lineTo(x, height);\n"
        "    ctx.stroke();\n"
        "  }\n"
        "  for (let y = 0; y <= height; y += 64) {\n"
        "    ctx.beginPath();\n"
        "    ctx.moveTo(0, y);\n"
        "    ctx.lineTo(width, y);\n"
        "    ctx.stroke();\n"
        "  }\n"
        "  ctx.fillStyle = \"#edf2f7\";\n"
        "  ctx.font = \"26px sans-serif\";\n"
        "  ctx.fillText(GAME_TITLE, 36, 60);\n"
        "  ctx.fillStyle = \"#90a4bd\";\n"
        "  ctx.font = \"15px sans-serif\";\n"
        "  ctx.fillText(\n"
        "    `state=${store.state.entryState}  phase=${store.state.phase}  seq=${store.state.seq}  tick=${store.state.tick}`,\n"
        "    36,\n"
        "    92,\n"
        "  );\n"
        "  ctx.fillText(\n"
        "    `contract: states=${STATE_IDS.length} events=${EVENT_IDS.length} inputs=${INPUT_IDS.length}`,\n"
        "    36,\n"
        "    120,\n"
        "  );\n"
        "}\n\n"
        "export function syncHud(store) {\n"
        "  if (typeof document === \"undefined\") return;\n"
        "  const stateNode = document.querySelector(\"[data-testid=\\\"game-state\\\"]\");\n"
        "  if (stateNode) {\n"
        "    stateNode.dataset.gameState = store.state.entryState;\n"
        "    stateNode.textContent = store.state.entryState;\n"
        "  }\n"
        "  const phaseNode = document.getElementById(\"game-phase\");\n"
        "  if (phaseNode) {\n"
        "    phaseNode.dataset.gamePhase = store.state.phase;\n"
        "    phaseNode.textContent = store.state.phase;\n"
        "  }\n"
        "}\n\n"
        "export function createGameHost(options = {}) {\n"
        "  const store = createGameStore(options.initialState || {});\n"
        "  if (options.host) {\n"
        "    mountHost(options.host);\n"
        "  }\n"
        "  return {\n"
        "    title: GAME_TITLE,\n"
        "    engine: ENGINE_PLUGIN_ID,\n"
        "    contractMeta: CONTRACT_META,\n"
        "    states: STATES,\n"
        "    events: EVENTS,\n"
        "    inputs: INPUTS,\n"
        "    initialState: INITIAL_STATE,\n"
        "    store,\n"
        "    mountHost,\n"
        "    start() {\n"
        "      store.state.phase = \"active\";\n"
        "      if (activeHost && typeof activeHost.onStart === \"function\") {\n"
        "        activeHost.onStart(store.state);\n"
        "      }\n"
        "      store.dispatchInput(INPUT_IDS[0] || \"start\", { source: \"ui\" });\n"
        "      if (store.state.entryState === \"ready\") {\n"
        "        store.setEntryState(\"playing\");\n"
        "      }\n"
        "      syncHud(store);\n"
        "      return store.snapshot();\n"
        "    },\n"
        "  };\n"
        "}\n\n"
        "export function startGame(options = {}) {\n"
        "  const gameHost = createGameHost(options);\n"
        "  if (typeof document === \"undefined\") {\n"
        "    return gameHost;\n"
        "  }\n"
        "  const startBtn = document.querySelector(\"[data-testid=\\\"game-start\\\"]\");\n"
        "  if (startBtn && typeof startBtn.addEventListener === \"function\") {\n"
        "    startBtn.addEventListener(\"click\", () => {\n"
        "      gameHost.start();\n"
        "    });\n"
        "  }\n"
        "  const canvas = document.getElementById(\"game-canvas\");\n"
        "  const ctx = canvas && typeof canvas.getContext === \"function\" ? canvas.getContext(\"2d\") : null;\n"
        "  const paint = () => {\n"
        "    if (ctx && canvas) {\n"
        "      renderCanvas(ctx, canvas.width || 960, canvas.height || 540, gameHost.store);\n"
        "    }\n"
        "    syncHud(gameHost.store);\n"
        "  };\n"
        "  paint();\n"
        "  if (typeof window !== \"undefined\") {\n"
        "    getRuntimeTelemetry();\n"
        "    let lastTs = 0;\n"
        "    const frame = (ts) => {\n"
        "      const dt = lastTs > 0 ? Math.max(0, Math.min(100, ts - lastTs)) : 16;\n"
        "      lastTs = ts;\n"
        "      gameHost.store.stepFrame(dt);\n"
        "      paint();\n"
        "      if (typeof window.requestAnimationFrame === \"function\") {\n"
        "        window.requestAnimationFrame(frame);\n"
        "      }\n"
        "    };\n"
        "    if (typeof window.requestAnimationFrame === \"function\") {\n"
        "      window.requestAnimationFrame(frame);\n"
        "    }\n"
        "    window.__SE_GAME_HOST__ = gameHost;\n"
        "  }\n"
        "  return gameHost;\n"
        "}\n\n"
        "if (typeof window !== \"undefined\" && typeof document !== \"undefined\") {\n"
        "  if (document.readyState === \"loading\") {\n"
        "    document.addEventListener(\"DOMContentLoaded\", () => startGame());\n"
        "  } else {\n"
        "    startGame();\n"
        "  }\n"
        "}\n"
    )


def _strip_ts_to_js(ts_source: str) -> str:
    """Deterministic zero-dependency erasable-TS stripper matching tools/build.mjs."""
    text = ts_source.replace("\r\n", "\n")
    text = re.sub(r"(?m)^import\s+type\s+[^;\n]+;\n?", "", text)
    text = re.sub(r"(?m)^export\s+type\s+[^;\n]+;\n?", "", text)
    text = re.sub(r"(?ms)^export\s+interface\s+[A-Za-z_]\w*\s*\{[^{}]*\}\n\n?", "", text)
    text = text.replace(" as HTMLCanvasElement | null", "")
    text = text.replace(" as HTMLButtonElement | null", "")
    text = text.replace(" as HTMLElement | null", "")
    text = text.replace(" as CanvasRenderingContext2D | null", "")
    text = text.replace(" as Record<string, unknown>", "")
    return "// Generated from src/main.ts by tools/build.mjs\n" + text


def _render_main_ts(
    title: str, engine_id: str, initial_state: str = ENTRY_INITIAL_STATE
) -> str:
    title_lit = json.dumps(title, ensure_ascii=False)
    engine_lit = json.dumps(engine_id, ensure_ascii=False)
    initial = initial_state if initial_state in ENTRY_STATES else ENTRY_INITIAL_STATE
    initial_lit = json.dumps(initial)
    entry_states_lit = json.dumps(list(ENTRY_STATES))
    return (
        "// TypeScript erasable-syntax entry aligned with state_event_contract.\n"
        "import {\n"
        "  CONTRACT_META,\n"
        "  EVENTS,\n"
        "  EVENT_IDS,\n"
        "  INITIAL_STATE,\n"
        "  INPUTS,\n"
        "  INPUT_IDS,\n"
        "  STATES,\n"
        "  STATE_IDS,\n"
        "  cloneInitialState,\n"
        "} from \"./contracts/contract_registry.js\";\n\n"
        "export type EntryState = \"ready\" | \"playing\" | \"paused\" | \"won\" | \"lost\";\n\n"
        "export interface HostAdapter {\n"
        "  onStart?: (state: GameRuntimeState) => void;\n"
        "  onInput?: (action: InputRecord, state: GameRuntimeState) => void;\n"
        "  onTick?: (dtMs: number, state: GameRuntimeState) => void;\n"
        "}\n\n"
        "export interface InputRecord {\n"
        "  input: string;\n"
        "  context: Record<string, unknown>;\n"
        "  seq: number;\n"
        "}\n\n"
        "export interface EventRecord {\n"
        "  event: string;\n"
        "  payload: Record<string, unknown>;\n"
        "  seq: number;\n"
        "}\n\n"
        "export interface GameRuntimeState {\n"
        "  entryState: EntryState;\n"
        "  phase: string;\n"
        "  seq: number;\n"
        "  tick: number;\n"
        "  values: Record<string, unknown>;\n"
        "  eventLog: EventRecord[];\n"
        "  lastInput: InputRecord | null;\n"
        "}\n\n"
        f"export const GAME_TITLE = {title_lit};\n"
        f"export const ENGINE_PLUGIN_ID = {engine_lit};\n"
        f"export const ENTRY_STATES = Object.freeze({entry_states_lit});\n\n"
        "let activeHost = null;\n\n"
        "export function createEventBus() {\n"
        "  const listeners = new Map();\n"
        "  return {\n"
        "    on(eventId, handler) {\n"
        "      if (typeof handler !== \"function\") return () => {};\n"
        "      const key = String(eventId || \"\");\n"
        "      if (!listeners.has(key)) listeners.set(key, []);\n"
        "      const list = listeners.get(key);\n"
        "      list.push(handler);\n"
        "      return () => {\n"
        "        const idx = list.indexOf(handler);\n"
        "        if (idx >= 0) list.splice(idx, 1);\n"
        "      };\n"
        "    },\n"
        "    emit(eventId, payload = {}, seq = 0) {\n"
        "      const key = String(eventId || \"\");\n"
        "      const list = listeners.get(key) || [];\n"
        "      const record = { event: key, payload, seq };\n"
        "      for (const handler of list.slice()) {\n"
        "        handler(record);\n"
        "      }\n"
        "      return record;\n"
        "    },\n"
        "  };\n"
        "}\n\n"
        "export function createGameStore(initialOverrides = {}) {\n"
        "  const bus = createEventBus();\n"
        "  const state = {\n"
        f"    entryState: {initial_lit},\n"
        "    phase: \"boot\",\n"
        "    seq: 0,\n"
        "    tick: 0,\n"
        "    values: cloneInitialState(initialOverrides),\n"
        "    eventLog: [],\n"
        "    lastInput: null,\n"
        "  };\n\n"
        "  function setEntryState(nextState) {\n"
        "    if (ENTRY_STATES.includes(nextState)) {\n"
        "      state.entryState = nextState;\n"
        "    }\n"
        "    return state.entryState;\n"
        "  }\n\n"
        "  function dispatchEvent(eventId, payload = {}) {\n"
        "    state.seq += 1;\n"
        "    const rec = bus.emit(eventId, payload, state.seq);\n"
        "    state.eventLog.push(rec);\n"
        "    if (state.eventLog.length > 64) {\n"
        "      state.eventLog.shift();\n"
        "    }\n"
        "    return rec;\n"
        "  }\n\n"
        "  function dispatchInput(inputId, context = {}) {\n"
        "    state.seq += 1;\n"
        "    const action = { input: String(inputId || \"\"), context, seq: state.seq };\n"
        "    state.lastInput = action;\n"
        "    if (state.phase === \"boot\") {\n"
        "      state.phase = \"active\";\n"
        "    }\n"
        "    if (activeHost && typeof activeHost.onInput === \"function\") {\n"
        "      activeHost.onInput(action, state);\n"
        "    }\n"
        "    return action;\n"
        "  }\n\n"
        "  function stepFrame(dtMs = 16) {\n"
        "    const clamped = Math.max(0, Math.min(100, Number(dtMs) || 0));\n"
        "    state.tick += 1;\n"
        "    if (activeHost && typeof activeHost.onTick === \"function\") {\n"
        "      activeHost.onTick(clamped, state);\n"
        "    }\n"
        "    return { tick: state.tick, dtMs: clamped, entryState: state.entryState };\n"
        "  }\n\n"
        "  function snapshot() {\n"
        "    return {\n"
        "      entryState: state.entryState,\n"
        "      phase: state.phase,\n"
        "      seq: state.seq,\n"
        "      tick: state.tick,\n"
        "      values: { ...state.values },\n"
        "      eventLog: state.eventLog.slice(),\n"
        "      lastInput: state.lastInput,\n"
        "    };\n"
        "  }\n\n"
        "  return {\n"
        "    bus,\n"
        "    state,\n"
        "    setEntryState,\n"
        "    dispatchEvent,\n"
        "    dispatchInput,\n"
        "    stepFrame,\n"
        "    snapshot,\n"
        "  };\n"
        "}\n\n"
        "export function mountHost(host) {\n"
        "  activeHost = host && typeof host === \"object\" ? host : null;\n"
        "  return activeHost;\n"
        "}\n\n"
        "export function getMountedHost() {\n"
        "  return activeHost;\n"
        "}\n\n"
        "export function getRuntimeTelemetry() {\n"
        "  if (typeof window === \"undefined\") return null;\n"
        "  if (!window.__SE_RUNTIME_TELEMETRY__) {\n"
        "    window.__SE_RUNTIME_TELEMETRY__ = {\n"
        "      loadedSvgCount: 0,\n"
        "      renderedSvgCount: 0,\n"
        "      audioLoadedCount: 0,\n"
        "      audioDecodedCount: 0,\n"
        "      audioPlayedCount: 0,\n"
        "    };\n"
        "  }\n"
        "  return window.__SE_RUNTIME_TELEMETRY__;\n"
        "}\n\n"
        "export function bumpRuntimeTelemetry(key, delta = 1) {\n"
        "  const telemetry = getRuntimeTelemetry();\n"
        "  if (!telemetry || typeof key !== \"string\" || !key) return telemetry;\n"
        "  telemetry[key] = Number(telemetry[key] || 0) + Number(delta || 0);\n"
        "  return telemetry;\n"
        "}\n\n"
        "export function renderCanvas(ctx, width, height, store) {\n"
        "  if (!ctx) return;\n"
        "  ctx.fillStyle = \"#141b24\";\n"
        "  ctx.fillRect(0, 0, width, height);\n"
        "  ctx.strokeStyle = \"rgba(96, 145, 204, 0.22)\";\n"
        "  ctx.lineWidth = 1;\n"
        "  for (let x = 0; x <= width; x += 64) {\n"
        "    ctx.beginPath();\n"
        "    ctx.moveTo(x, 0);\n"
        "    ctx.lineTo(x, height);\n"
        "    ctx.stroke();\n"
        "  }\n"
        "  for (let y = 0; y <= height; y += 64) {\n"
        "    ctx.beginPath();\n"
        "    ctx.moveTo(0, y);\n"
        "    ctx.lineTo(width, y);\n"
        "    ctx.stroke();\n"
        "  }\n"
        "  ctx.fillStyle = \"#edf2f7\";\n"
        "  ctx.font = \"26px sans-serif\";\n"
        "  ctx.fillText(GAME_TITLE, 36, 60);\n"
        "  ctx.fillStyle = \"#90a4bd\";\n"
        "  ctx.font = \"15px sans-serif\";\n"
        "  ctx.fillText(\n"
        "    `state=${store.state.entryState}  phase=${store.state.phase}  seq=${store.state.seq}  tick=${store.state.tick}`,\n"
        "    36,\n"
        "    92,\n"
        "  );\n"
        "  ctx.fillText(\n"
        "    `contract: states=${STATE_IDS.length} events=${EVENT_IDS.length} inputs=${INPUT_IDS.length}`,\n"
        "    36,\n"
        "    120,\n"
        "  );\n"
        "}\n\n"
        "export function syncHud(store) {\n"
        "  if (typeof document === \"undefined\") return;\n"
        "  const stateNode = document.querySelector(\"[data-testid=\\\"game-state\\\"]\") as HTMLElement | null;\n"
        "  if (stateNode) {\n"
        "    stateNode.dataset.gameState = store.state.entryState;\n"
        "    stateNode.textContent = store.state.entryState;\n"
        "  }\n"
        "  const phaseNode = document.getElementById(\"game-phase\") as HTMLElement | null;\n"
        "  if (phaseNode) {\n"
        "    phaseNode.dataset.gamePhase = store.state.phase;\n"
        "    phaseNode.textContent = store.state.phase;\n"
        "  }\n"
        "}\n\n"
        "export function createGameHost(options = {}) {\n"
        "  const store = createGameStore(options.initialState || {});\n"
        "  if (options.host) {\n"
        "    mountHost(options.host);\n"
        "  }\n"
        "  return {\n"
        "    title: GAME_TITLE,\n"
        "    engine: ENGINE_PLUGIN_ID,\n"
        "    contractMeta: CONTRACT_META,\n"
        "    states: STATES,\n"
        "    events: EVENTS,\n"
        "    inputs: INPUTS,\n"
        "    initialState: INITIAL_STATE,\n"
        "    store,\n"
        "    mountHost,\n"
        "    start() {\n"
        "      store.state.phase = \"active\";\n"
        "      if (activeHost && typeof activeHost.onStart === \"function\") {\n"
        "        activeHost.onStart(store.state);\n"
        "      }\n"
        "      store.dispatchInput(INPUT_IDS[0] || \"start\", { source: \"ui\" });\n"
        "      if (store.state.entryState === \"ready\") {\n"
        "        store.setEntryState(\"playing\");\n"
        "      }\n"
        "      syncHud(store);\n"
        "      return store.snapshot();\n"
        "    },\n"
        "  };\n"
        "}\n\n"
        "export function startGame(options = {}) {\n"
        "  const gameHost = createGameHost(options);\n"
        "  if (typeof document === \"undefined\") {\n"
        "    return gameHost;\n"
        "  }\n"
        "  const startBtn = document.querySelector(\"[data-testid=\\\"game-start\\\"]\") as HTMLButtonElement | null;\n"
        "  if (startBtn && typeof startBtn.addEventListener === \"function\") {\n"
        "    startBtn.addEventListener(\"click\", () => {\n"
        "      gameHost.start();\n"
        "    });\n"
        "  }\n"
        "  const canvas = document.getElementById(\"game-canvas\") as HTMLCanvasElement | null;\n"
        "  const ctx = canvas && typeof canvas.getContext === \"function\" ? canvas.getContext(\"2d\") : null;\n"
        "  const paint = () => {\n"
        "    if (ctx && canvas) {\n"
        "      renderCanvas(ctx, canvas.width || 960, canvas.height || 540, gameHost.store);\n"
        "    }\n"
        "    syncHud(gameHost.store);\n"
        "  };\n"
        "  paint();\n"
        "  if (typeof window !== \"undefined\") {\n"
        "    getRuntimeTelemetry();\n"
        "    let lastTs = 0;\n"
        "    const frame = (ts) => {\n"
        "      const dt = lastTs > 0 ? Math.max(0, Math.min(100, ts - lastTs)) : 16;\n"
        "      lastTs = ts;\n"
        "      gameHost.store.stepFrame(dt);\n"
        "      paint();\n"
        "      if (typeof window.requestAnimationFrame === \"function\") {\n"
        "        window.requestAnimationFrame(frame);\n"
        "      }\n"
        "    };\n"
        "    if (typeof window.requestAnimationFrame === \"function\") {\n"
        "      window.requestAnimationFrame(frame);\n"
        "    }\n"
        "    window.__SE_GAME_HOST__ = gameHost;\n"
        "  }\n"
        "  return gameHost;\n"
        "}\n\n"
        "if (typeof window !== \"undefined\" && typeof document !== \"undefined\") {\n"
        "  if (document.readyState === \"loading\") {\n"
        "    document.addEventListener(\"DOMContentLoaded\", () => startGame());\n"
        "  } else {\n"
        "    startGame();\n"
        "  }\n"
        "}\n"
    )


def _render_build_mjs() -> str:
    return (
        "// Zero-dependency offline TypeScript-to-ESM builder (Node 20/22/24).\n"
        "import fs from \"node:fs\";\n"
        "import path from \"node:path\";\n"
        "import { spawnSync } from \"node:child_process\";\n"
        "import { fileURLToPath } from \"node:url\";\n\n"
        "const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), \"..\");\n"
        "const srcFile = path.join(root, \"src\", \"main.ts\");\n"
        "const outFile = path.join(root, \"src\", \"main.js\");\n\n"
        "const GENERATED_HEADER = \"// Generated from src/main.ts by tools/build.mjs\\n\";\n\n"
        "export function stripTsToJs(tsSource) {\n"
        "  let text = String(tsSource || \"\").replace(/\\r\\n/g, \"\\n\");\n"
        "  text = text.replace(/^import\\s+type\\s+[^;\\n]+;\\n?/gm, \"\");\n"
        "  text = text.replace(/^export\\s+type\\s+[^;\\n]+;\\n?/gm, \"\");\n"
        "  text = text.replace(/^export\\s+interface\\s+[A-Za-z_]\\w*\\s*\\{[^{}]*\\}\\n\\n?/gms, \"\");\n"
        "  text = text.replaceAll(\" as HTMLCanvasElement | null\", \"\");\n"
        "  text = text.replaceAll(\" as HTMLButtonElement | null\", \"\");\n"
        "  text = text.replaceAll(\" as HTMLElement | null\", \"\");\n"
        "  text = text.replaceAll(\" as CanvasRenderingContext2D | null\", \"\");\n"
        "  text = text.replaceAll(\" as Record<string, unknown>\", \"\");\n"
        "  return GENERATED_HEADER + text;\n"
        "}\n\n"
        "const errors = [];\n"
        "for (const rel of [\"package.json\", \"tsconfig.json\", \"index.html\"]) {\n"
        "  const full = path.join(root, rel);\n"
        "  if (!fs.existsSync(full) || fs.statSync(full).size === 0) {\n"
        "    errors.push(`missing or empty file: ${rel}`);\n"
        "  }\n"
        "}\n"
        "const existing = fs.existsSync(outFile) ? fs.readFileSync(outFile, \"utf-8\") : null;\n"
        "const tsSource = fs.existsSync(srcFile) && fs.statSync(srcFile).size > 0 ? fs.readFileSync(srcFile, \"utf-8\") : null;\n"
        "const expectedGenerated = tsSource === null ? null : stripTsToJs(tsSource);\n"
        "// 仅在 src/main.js 缺失或与 stripTsToJs(main.ts) 逐字节完全一致时才生成写入；\n"
        "// 已被实质改写的 main.js（即使保留了首行 GENERATED_HEADER 注释）绝不覆写。\n"
        "const preserveExisting = existing !== null && (expectedGenerated === null || existing !== expectedGenerated);\n"
        "if (preserveExisting && existing.trim().length === 0) {\n"
        "  errors.push(\"existing src/main.js is empty\");\n"
        "}\n"
        "if (!preserveExisting && tsSource === null) {\n"
        "  errors.push(\"missing or empty file: src/main.ts\");\n"
        "}\n"
        "if (errors.length === 0) {\n"
        "  const pkgRaw = fs.readFileSync(path.join(root, \"package.json\"), \"utf-8\");\n"
        "  JSON.parse(pkgRaw);\n"
        "  const tsconfigRaw = fs.readFileSync(path.join(root, \"tsconfig.json\"), \"utf-8\");\n"
        "  JSON.parse(tsconfigRaw);\n"
        "  if (preserveExisting) {\n"
        "    console.error(\"[build.mjs] preserved existing src/main.js (已接管，不覆写)\");\n"
        "  } else {\n"
        "    const jsOut = expectedGenerated;\n"
        "    if (existing !== jsOut) {\n"
        "      fs.writeFileSync(outFile, jsOut, \"utf-8\");\n"
        "    }\n"
        "  }\n"
        "  if (!fs.existsSync(outFile) || fs.statSync(outFile).size === 0) {\n"
        "    errors.push(\"missing or empty file: src/main.js\");\n"
        "  } else {\n"
        "    const check = spawnSync(process.execPath, [\"--check\", outFile], { encoding: \"utf-8\" });\n"
        "    if (check.status !== 0) {\n"
        "      errors.push(`src/main.js syntax check failed: ${(check.stderr || check.stdout || \"\").trim()}`);\n"
        "    }\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({\n"
        "  passed: errors.length === 0,\n"
        "  engine: \"web-canvas-ts\",\n"
        "  mode: preserveExisting ? \"preserved-existing-entry\" : \"generated-from-ts\",\n"
        "  preserved_existing_entry: preserveExisting,\n"
        "  errors,\n"
        "}) + \"\\n\");\n"
        "process.exit(errors.length === 0 ? 0 : 1);\n"
    )


def _render_verify_mjs(engine_id: str) -> str:
    required = [
        "package.json",
        "index.html",
        "styles.css",
        "src/main.js",
        "src/contracts/contract_registry.js",
        "data/state_event_contract.yaml",
        "data/save_schema.yaml",
    ]
    if engine_id == "web-canvas-ts":
        required.extend([
            "tsconfig.json",
            "src/main.ts",
            "tools/build.mjs",
            "tools/run_tests.mjs",
            "tests/replay.test.mjs",
        ])
    else:
        required.extend(["tools/build_check.mjs", "tools/run_smoke_tests.mjs", "tools/scenario_replay.mjs"])
    return (
        "// Deterministic offline verification script for TECH bootstrap files.\n"
        "import fs from \"node:fs\";\n"
        "import path from \"node:path\";\n"
        "import { spawnSync } from \"node:child_process\";\n"
        "import { fileURLToPath, pathToFileURL } from \"node:url\";\n\n"
        "const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), \"..\");\n"
        f"const requiredFiles = {json.dumps(required, ensure_ascii=False)};\n"
        "const errors = [];\n\n"
        "for (const rel of requiredFiles) {\n"
        "  const full = path.join(root, rel);\n"
        "  if (!fs.existsSync(full) || fs.statSync(full).size === 0) {\n"
        "    errors.push(`missing or empty: ${rel}`);\n"
        "  }\n"
        "}\n\n"
        "const pkgPath = path.join(root, \"package.json\");\n"
        "if (fs.existsSync(pkgPath)) {\n"
        "  try {\n"
        "    const pkg = JSON.parse(fs.readFileSync(pkgPath, \"utf-8\"));\n"
        "    if (!pkg || typeof pkg.scripts !== \"object\" || !pkg.scripts.build || !pkg.scripts.test) {\n"
        "      errors.push(\"package.json scripts.build/scripts.test missing\");\n"
        "    }\n"
        "  } catch (err) {\n"
        "    errors.push(`package.json parse error: ${err.message}`);\n"
        "  }\n"
        "}\n\n"
        "const indexPath = path.join(root, \"index.html\");\n"
        "if (fs.existsSync(indexPath)) {\n"
        "  const html = fs.readFileSync(indexPath, \"utf-8\");\n"
        "  if (!html.includes(\"./src/main.js\")) {\n"
        "    errors.push(\"index.html does not reference ./src/main.js\");\n"
        "  }\n"
        "  if (!html.includes(\"game-start\") || !html.includes(\"game-state\")) {\n"
        "    errors.push(\"index.html missing real-entry/v1 nodes\");\n"
        "  }\n"
        "}\n\n"
        "for (const relYaml of [\"data/state_event_contract.yaml\", \"data/save_schema.yaml\"]) {\n"
        "  const yPath = path.join(root, relYaml);\n"
        "  if (!fs.existsSync(yPath)) continue;\n"
        "  const txt = fs.readFileSync(yPath, \"utf-8\");\n"
        "  if (!txt.includes(\"schema_version:\") || !txt.includes(\"states:\")) {\n"
        "    errors.push(`${relYaml} missing schema_version/states`);\n"
        "  }\n"
        "}\n\n"
        "for (const jsRel of [\"src/main.js\", \"src/contracts/contract_registry.js\"]) {\n"
        "  const full = path.join(root, jsRel);\n"
        "  if (!fs.existsSync(full)) continue;\n"
        "  const chk = spawnSync(process.execPath, [\"--check\", full], { encoding: \"utf-8\" });\n"
        "  if (chk.status !== 0) {\n"
        "    errors.push(`${jsRel} syntax check failed: ${(chk.stderr || chk.stdout || \"\").trim()}`);\n"
        "  }\n"
        "}\n\n"
        "if (errors.length === 0) {\n"
        "  const regUrl = pathToFileURL(path.join(root, \"src\", \"contracts\", \"contract_registry.js\")).href;\n"
        "  const reg = await import(regUrl);\n"
        "  if (!Array.isArray(reg.STATES) || !Array.isArray(reg.EVENTS) || !Array.isArray(reg.INPUTS)) {\n"
        "    errors.push(\"contract_registry.js missing STATES/EVENTS/INPUTS arrays\");\n"
        "  }\n"
        "  if (!reg.INITIAL_STATE || typeof reg.INITIAL_STATE !== \"object\") {\n"
        "    errors.push(\"contract_registry.js missing INITIAL_STATE\");\n"
        "  }\n"
        "}\n\n"
        f"process.stdout.write(JSON.stringify({{ passed: errors.length === 0, engine: {json.dumps(engine_id)}, errors }}) + \"\\n\");\n"
        "process.exit(errors.length === 0 ? 0 : 1);\n"
    )


def _render_html5_build_check_mjs() -> str:
    return (
        "// Standalone syntax and resource integrity check for html5-web.\n"
        "import fs from \"node:fs\";\n"
        "import path from \"node:path\";\n"
        "import { spawnSync } from \"node:child_process\";\n"
        "import { fileURLToPath } from \"node:url\";\n\n"
        "const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), \"..\");\n"
        "const errors = [];\n"
        "for (const rel of [\"index.html\", \"src/main.js\", \"styles.css\", \"package.json\", \"src/contracts/contract_registry.js\"]) {\n"
        "  const fp = path.join(root, rel);\n"
        "  if (!fs.existsSync(fp) || fs.statSync(fp).size === 0) errors.push(`missing or empty: ${rel}`);\n"
        "}\n"
        "const pkgPath = path.join(root, \"package.json\");\n"
        "if (fs.existsSync(pkgPath)) {\n"
        "  try { JSON.parse(fs.readFileSync(pkgPath, \"utf-8\")); } catch (err) { errors.push(`package.json invalid: ${err.message}`); }\n"
        "}\n"
        "for (const jsRel of [\"src/main.js\", \"src/contracts/contract_registry.js\", \"tools/verify.mjs\", \"tools/scenario_replay.mjs\"]) {\n"
        "  const fp = path.join(root, jsRel);\n"
        "  if (!fs.existsSync(fp)) continue;\n"
        "  const res = spawnSync(process.execPath, [\"--check\", fp], { encoding: \"utf-8\" });\n"
        "  if (res.status !== 0) errors.push(`${jsRel}: ${(res.stderr || res.stdout || \"\").trim()}`);\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ passed: errors.length === 0, engine: \"html5-web\", errors }) + \"\\n\");\n"
        "process.exit(errors.length === 0 ? 0 : 1);\n"
    )


def _render_html5_smoke_mjs() -> str:
    """Return the authoritative HTML5 smoke runner template verbatim."""
    template_path = Path(__file__).resolve().parent / "templates" / "run_smoke_tests.mjs"
    return template_path.read_text(encoding="utf-8")


def _render_web_canvas_ts_run_tests_mjs() -> str:
    """Return the authoritative web-canvas-ts Node test runner template verbatim."""
    template_path = Path(__file__).resolve().parent / "templates" / "web_canvas_ts_run_tests.mjs"
    return template_path.read_text(encoding="utf-8")


def _read_web_canvas_ts_tool_template(name: str) -> str:
    template_path = Path(__file__).resolve().parent / "templates" / name
    return template_path.read_text(encoding="utf-8")


def _render_scenario_replay_mjs() -> str:
    """Return the authoritative scenario_replay.mjs template verbatim."""
    template_path = Path(__file__).resolve().parent / "templates" / "scenario_replay.mjs"
    return template_path.read_text(encoding="utf-8")


def _render_replay_test_mjs(initial_state: str = ENTRY_INITIAL_STATE) -> str:
    scaffold_initial = (
        initial_state if initial_state in ENTRY_STATES else ENTRY_INITIAL_STATE
    )
    initial_lit = json.dumps(scaffold_initial)
    states_lit = json.dumps(list(ENTRY_STATES))
    aliases_lit = json.dumps(_PHASE_ALIASES_FOR_JS, ensure_ascii=False)
    return (
        "// Contract and authoritative replay harness interface test (node:test).\n"
        "import test from \"node:test\";\n"
        "import assert from \"node:assert/strict\";\n"
        "import fs from \"node:fs\";\n"
        "import path from \"node:path\";\n"
        "import { fileURLToPath, pathToFileURL } from \"node:url\";\n\n"
        "const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), \"..\");\n"
        f"const SCAFFOLD_INITIAL_STATE = {initial_lit};\n"
        f"const ENTRY_STATES = Object.freeze({states_lit});\n"
        f"const PHASE_TOKEN_ALIASES = Object.freeze({aliases_lit});\n\n"
        "function mapPhaseToken(raw) {\n"
        "  if (typeof raw !== \"string\") return null;\n"
        "  let token = raw.trim().toUpperCase();\n"
        "  if (!token) return null;\n"
        "  token = token.split(\":\")[0].trim();\n"
        "  if (Object.prototype.hasOwnProperty.call(PHASE_TOKEN_ALIASES, token)) {\n"
        "    return PHASE_TOKEN_ALIASES[token];\n"
        "  }\n"
        "  const head = token.split(/[^A-Z0-9]+/).find((part) => part.length > 0) || \"\";\n"
        "  if (head && Object.prototype.hasOwnProperty.call(PHASE_TOKEN_ALIASES, head)) {\n"
        "    return PHASE_TOKEN_ALIASES[head];\n"
        "  }\n"
        "  return null;\n"
        "}\n\n"
        "function phaseKeyRank(key) {\n"
        "  const low = String(key || \"\").trim().toLowerCase();\n"
        "  if (!low) return 9;\n"
        "  if ([\"entry_state\", \"entrystate\", \"st_game_state\", \"game_state\", \"st_game_phase\",\n"
        "       \"game_phase\", \"se_state\", \"st_phase\", \"phase\", \"state\"].includes(low)) return 0;\n"
        "  if (/(?:^|_)(?:phase|state|status)$/i.test(low)) return 1;\n"
        "  if (/phase|state|status/.test(low)) return 2;\n"
        "  if (/mode/.test(low)) return 3;\n"
        "  return 9;\n"
        "}\n\n"
        "function collectSystemDeclarations(dir, out = []) {\n"
        "  if (!fs.existsSync(dir)) return out;\n"
        "  const entries = fs.readdirSync(dir, { withFileTypes: true })\n"
        "    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));\n"
        "  for (const entry of entries) {\n"
        "    const full = path.join(dir, entry.name);\n"
        "    if (entry.isDirectory()) collectSystemDeclarations(full, out);\n"
        "    else if (/_system\\.json$/i.test(entry.name) && entry.isFile()) out.push(full);\n"
        "  }\n"
        "  return out;\n"
        "}\n\n"
        "function deriveInitialStateFromDeclarations() {\n"
        "  for (const file of collectSystemDeclarations(path.join(root, \"src\", \"systems\"))) {\n"
        "    let decl = null;\n"
        "    try {\n"
        "      decl = JSON.parse(fs.readFileSync(file, \"utf-8\"));\n"
        "    } catch (_err) {\n"
        "      continue;\n"
        "    }\n"
        "    const initial = decl && (decl.initial_state || decl.initial);\n"
        "    if (!initial || typeof initial !== \"object\" || Array.isArray(initial)) continue;\n"
        "    const items = Object.entries(initial).map(([key, value], index) => ({ key, value, index }));\n"
        "    items.sort((a, b) => (phaseKeyRank(a.key) - phaseKeyRank(b.key)) || (a.index - b.index));\n"
        "    for (const item of items) {\n"
        "      if (phaseKeyRank(item.key) >= 9) continue;\n"
        "      const mapped = mapPhaseToken(item.value);\n"
        "      if (mapped && ENTRY_STATES.includes(mapped)) return mapped;\n"
        "    }\n"
        "  }\n"
        "  return SCAFFOLD_INITIAL_STATE;\n"
        "}\n\n"
        "const EXPECTED_INITIAL_STATE = deriveInitialStateFromDeclarations();\n\n"
        "test(\"contract files and registry exports are aligned\", async () => {\n"
        "  for (const rel of [\"package.json\", \"index.html\", \"src/main.js\", \"data/state_event_contract.yaml\", \"data/save_schema.yaml\"]) {\n"
        "    const fp = path.join(root, rel);\n"
        "    assert.ok(fs.existsSync(fp), `missing ${rel}`);\n"
        "    assert.ok(fs.statSync(fp).size > 0, `empty ${rel}`);\n"
        "  }\n"
        "  const reg = await import(pathToFileURL(path.join(root, \"src\", \"contracts\", \"contract_registry.js\")).href);\n"
        "  assert.ok(Array.isArray(reg.STATES));\n"
        "  assert.ok(Array.isArray(reg.EVENTS));\n"
        "  assert.ok(Array.isArray(reg.INPUTS));\n"
        "  assert.equal(typeof reg.INITIAL_STATE, \"object\");\n"
        "  assert.equal(typeof reg.CONTRACT_META, \"object\");\n"
        "  const stateIds = new Set(reg.STATES.map((entry) => entry.id));\n"
        "  assert.equal(stateIds.size, reg.STATES.length, \"duplicate state id\");\n"
        "  for (const id of stateIds) {\n"
        "    assert.ok(Object.prototype.hasOwnProperty.call(reg.INITIAL_STATE, id), `missing INITIAL_STATE.${id}`);\n"
        "  }\n"
        "});\n\n"
        "test(\"entry module initializes cleanly without DOM\", async () => {\n"
        "  const mainPath = path.join(root, \"src\", \"main.js\");\n"
        "  let mod;\n"
        "  try {\n"
        "    mod = await import(pathToFileURL(mainPath).href);\n"
        "  } catch (err) {\n"
        "    assert.fail(`replay.test.mjs: 导入 ${mainPath} 失败（Node 无 DOM 环境）：${err && err.message ? err.message : err}；main.js 顶层访问 document/window/canvas 前必须加 typeof 守卫`);\n"
        "  }\n"
        "  const runtimeExports = [\"createRuntimeCore\", \"startGame\", \"default\"]\n"
        "    .filter((name) => typeof mod[name] === \"function\");\n"
        "  if (typeof mod.createGameHost === \"function\") {\n"
        "    assert.equal(typeof mod.mountHost, \"function\", `replay.test.mjs: 导出 createGameHost 时必须同时导出 mountHost（文件 ${mainPath}）`);\n"
        "    const host = mod.createGameHost();\n"
        "    const actual = host && host.store && host.store.state ? host.store.state.entryState : undefined;\n"
        "    assert.equal(\n"
        "      actual,\n"
        "      EXPECTED_INITIAL_STATE,\n"
        "      `replay.test.mjs: 入口初始 entryState 不符（期望 ${EXPECTED_INITIAL_STATE}，实际 ${JSON.stringify(actual)}）；无 SYS 声明时沿用脚手架初值 ${SCAFFOLD_INITIAL_STATE}，存在 *_system.json 声明时以 initial_state 派生为准（如 READY->ready / PLAYING->playing），请核对 main.js createGameStore 与 SYS 声明合并优先级`,\n"
        "    );\n"
        "    const step = host.store.stepFrame(16);\n"
        "    assert.equal(step && step.tick, 1, `replay.test.mjs: createGameHost().store.stepFrame(16) 的 tick 应为 1，实际 ${JSON.stringify(step)}`);\n"
        "    return;\n"
        "  }\n"
        "  if (runtimeExports.length > 0) {\n"
        "    return;\n"
        "  }\n"
        "  // 薄入口（仅做 DOM 装配、无上述导出）：只要可无 DOM 导入且不抛错即兼容。\n"
        "});\n\n"
        "test(\"authoritative scenario replay harness returns expected shape\", async () => {\n"
        "  const replayPath = path.join(root, \"tools\", \"scenario_replay.mjs\");\n"
        "  const ruleRuntimePath = path.join(root, \"tools\", \"rule_runtime.mjs\");\n"
        "  if (!fs.existsSync(replayPath) || !fs.existsSync(ruleRuntimePath)) {\n"
        "    return;\n"
        "  }\n"
        "  const replayMod = await import(pathToFileURL(replayPath).href);\n"
        "  const evaluate = replayMod.evaluateScenario || replayMod.runScenario || replayMod.replayScenario;\n"
        "  assert.equal(typeof evaluate, \"function\", \"scenario_replay.mjs must export evaluateScenario/runScenario/replayScenario\");\n"
        "  const res = evaluate({\n"
        "    schema_version: \"scenario/v1\",\n"
        "    scenario_id: \"TECH-HARNESS-SHAPE\",\n"
        "    req_id: \"__TECH_NO_SYSTEM__\",\n"
        "    covers: [],\n"
        "    initial_state: {},\n"
        "    steps: [{ frame: 1, actions: [] }],\n"
        "    expect: {},\n"
        "  });\n"
        "  assert.equal(typeof res.passed, \"boolean\");\n"
        "  assert.ok(Array.isArray(res.errors));\n"
        "  assert.ok(res.final_state && typeof res.final_state === \"object\");\n"
        "  assert.ok(Array.isArray(res.emitted_events));\n"
        "});\n"
    )


def _render_package_json(project_id: str, engine_id: str) -> str:
    safe_name = re.sub(r"[^a-z0-9._-]+", "-", str(project_id or "web-game").lower()).strip("-") or "web-game"
    if engine_id == "web-canvas-ts":
        scripts = {
            "build": "node tools/build.mjs",
            "test": "node tools/run_tests.mjs",
            "replay": "node tools/scenario_replay.mjs",
            "perf": "node tools/perf_probe.mjs",
            "saveload-check": "node tools/save_load_check.mjs",
            "preview": "node tools/render_preview.mjs",
        }
    else:
        scripts = {
            "build": "node tools/build_check.mjs",
            "test": "node tools/run_smoke_tests.mjs",
            "smoke": "node tools/run_smoke_tests.mjs",
            "replay": "node tools/scenario_replay.mjs",
        }
    doc = {
        "name": safe_name,
        "version": "0.1.0",
        "private": True,
        "type": "module",
        "scripts": scripts,
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def _render_tsconfig_json() -> str:
    doc = {
        "compilerOptions": {
            "target": "ES2022",
            "module": "ESNext",
            "moduleResolution": "Bundler",
            "allowJs": True,
            "checkJs": False,
            "strict": True,
            "noEmit": True,
            "lib": ["ES2022", "DOM"],
        },
        "include": ["src/**/*.ts", "src/**/*.js"],
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def build_deterministic_web_tech_scaffold(session: Any, bundle: Any, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Generate a complete, contract-aligned, 0-Token Web TECH-001 scaffold.

    Returns ``{"files": [{"path": ..., "content": ...}, ...]}`` strictly within
    ``ctx["writable_paths"]`` and covering ``ctx["output_contract"]["required_files"]``.
    First-pass only: deterministic output ignores ``previous_feedback``; the caller
    routes rework with feedback to the LLM producer.
    """
    out_contract = ctx.get("output_contract") if isinstance(ctx.get("output_contract"), dict) else {}
    engine_id = str(
        out_contract.get("engine_plugin_id")
        or getattr(getattr(session, "tech_profile", None), "engine_plugin_id", "")
        or "html5-web"
    ).strip().lower()
    if not supports_deterministic_web_tech(engine_id):
        raise ValueError(f"Unsupported engine for deterministic web TECH scaffold: {engine_id!r}")

    writable_paths: Sequence[str] = list(ctx.get("writable_paths") or ["game/"])
    required_files = [
        _normalize_posix_rel(p)
        for p in (out_contract.get("required_files") or [])
        if _normalize_posix_rel(p)
    ]

    contract = _extract_contract(session, bundle, ctx)
    entry_initial_state = str(
        contract["meta"].get("entry_initial_state") or ENTRY_INITIAL_STATE
    )
    if entry_initial_state not in ENTRY_STATES:
        entry_initial_state = ENTRY_INITIAL_STATE
    title = _resolve_project_title(session, bundle)
    project_id = contract["meta"]["project_id"]
    art_constraints = (
        getattr(getattr(bundle, "art_requirements", None), "global_constraints", None)
        if bundle is not None
        else None
    )
    gdd_summary: Dict[str, Any] = {}
    try:
        gdd_summary["scope_tier"] = getattr(bundle.manifest, "scope_tier", "")
        sys_gc = getattr(bundle.system_requirements, "global_constraints", {}) or {}
        nfr = sys_gc.get("non_functional_targets", {}) if isinstance(sys_gc, dict) else {}
        if isinstance(nfr, dict):
            for key in ("min_supported_resolution", "base_aspect_ratio"):
                if key in nfr:
                    gdd_summary[key] = nfr[key]
    except Exception:
        gdd_summary = {}
    visual_contract = compile_visual_style_contract(
        art_constraints,
        gdd_summary=gdd_summary,
        engine=engine_id,
    )
    chrome_mode = str(
        (visual_contract.get("layout_spec") or {}).get("chrome_mode")
        or "minimal_integrated"
    )

    candidates: List[Tuple[str, str]] = [
        ("game/package.json", _render_package_json(project_id, engine_id)),
        (
            "game/index.html",
            _render_index_html(
                title, engine_id, entry_initial_state, chrome_mode=chrome_mode
            ),
        ),
        ("game/styles/theme_tokens.css", render_theme_tokens_css(visual_contract)),
        ("game/styles.css", _render_styles_css()),
        ("game/src/contracts/contract_registry.js", _render_contract_registry_js(contract, engine_id)),
        ("game/data/state_event_contract.yaml", _render_state_event_contract_yaml(contract)),
        ("game/data/save_schema.yaml", _render_save_schema_yaml(contract)),
        ("game/tools/verify.mjs", _render_verify_mjs(engine_id)),
        ("game/tests/replay.test.mjs", _render_replay_test_mjs(entry_initial_state)),
    ]
    if engine_id == "web-canvas-ts":
        main_ts = _render_main_ts(title, engine_id, entry_initial_state)
        candidates.extend([
            ("game/tsconfig.json", _render_tsconfig_json()),
            ("game/src/main.ts", main_ts),
            ("game/src/main.js", _strip_ts_to_js(main_ts)),
            ("game/tools/build.mjs", _render_build_mjs()),
            ("game/tools/run_tests.mjs", _render_web_canvas_ts_run_tests_mjs()),
            ("game/tools/scenario_replay.mjs", _render_scenario_replay_mjs()),
            ("game/tools/perf_probe.mjs", _read_web_canvas_ts_tool_template(
                "web_canvas_ts_perf_probe.mjs")),
            ("game/tools/save_load_check.mjs", _read_web_canvas_ts_tool_template(
                "web_canvas_ts_save_load_check.mjs")),
            ("game/tools/render_preview.mjs", _read_web_canvas_ts_tool_template(
                "web_canvas_ts_render_preview.mjs")),
        ])
    else:
        candidates.extend([
            ("game/src/main.js", _render_main_js(title, engine_id, entry_initial_state)),
            ("game/tools/build_check.mjs", _render_html5_build_check_mjs()),
            ("game/tools/run_smoke_tests.mjs", _render_html5_smoke_mjs()),
            ("game/tools/scenario_replay.mjs", _render_scenario_replay_mjs()),
        ])

    files: List[Dict[str, str]] = []
    seen_lower: set[str] = set()
    for raw_path, content in candidates:
        rel = _normalize_posix_rel(raw_path)
        if not rel or rel.casefold() in seen_lower:
            continue
        if _is_excluded_platform_path(rel):
            continue
        if not is_path_allowed(rel, list(writable_paths)):
            continue
        seen_lower.add(rel.casefold())
        files.append({"path": rel, "content": content.replace("\r\n", "\n")})

    # Verify all required files allowed by write scope are present.
    missing = [
        req for req in required_files
        if req.casefold() not in seen_lower
        and not _is_excluded_platform_path(req)
        and is_path_allowed(req, list(writable_paths))
    ]
    if missing:
        raise ValueError(f"Deterministic web TECH scaffold missing required files: {missing}")

    return {"files": files}


def normalize_template_text(text: Any) -> str:
    """Normalize line endings so CRLF/LF variants hash identically."""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n")


def template_text_sha256(text: Any) -> str:
    return hashlib.sha256(normalize_template_text(text).encode("utf-8")).hexdigest()


def derive_scaffold_initial_state(session: Any) -> str:
    """Best-effort scaffold initial state from session.state_events (fallback playing)."""
    states: List[Dict[str, Any]] = []
    sess_contract = getattr(session, "state_events", None) if session is not None else None
    for st in getattr(sess_contract, "states", None) or []:
        sid = str(_item_attr(st, "id", "") or "").strip()
        if not sid:
            continue
        states.append({
            "id": sid,
            "value_type": str(_item_attr(st, "value_type", "") or "string").strip(),
        })
    try:
        derived = derive_entry_initial_state(
            state_events={"states": states},
            default=ENTRY_INITIAL_STATE,
        )
    except Exception:
        return ENTRY_INITIAL_STATE
    return derived if derived in ENTRY_STATES else ENTRY_INITIAL_STATE


def engine_theme_tokens_rel(engine: Any = None) -> str:
    """Return the managed theme-token file path for the engine family."""
    return (
        "game/resources/theme_tokens.gd"
        if "godot" in str(engine or "").lower()
        else "game/styles/theme_tokens.css"
    )


def render_engine_theme_tokens(
    engine: Any = None,
    visual_style_contract: Any = None,
) -> Tuple[str, str]:
    """Render (rel_path, content) theme tokens from a compiled contract."""
    contract = (
        visual_style_contract
        if isinstance(visual_style_contract, dict)
        else compile_visual_style_contract(None, engine=engine)
    )
    rel = engine_theme_tokens_rel(engine)
    if rel.endswith(".gd"):
        return rel, render_godot_theme_tokens_gd(contract)
    return rel, render_theme_tokens_css(contract)


def write_engine_theme_tokens(
    workspace: Path,
    engine: Any = None,
    visual_style_contract: Any = None,
) -> Optional[str]:
    """Deterministically write the managed theme token file into workspace."""
    rel, content = render_engine_theme_tokens(engine, visual_style_contract)
    target = Path(workspace) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, content)
    return rel


def refresh_managed_template_file(
    workspace: Path,
    rel: str,
    template_text: str,
    *,
    legacy_sha256: Sequence[str] = (),
    header_marker: str = "",
) -> str:
    """Refresh one framework-managed file only when it is a known template version.

    Returns one of ``missing`` / ``unchanged`` / ``refreshed`` / ``preserved``.
    A file modified by AI/user code (unknown hash) is never overwritten even if
    it still carries the framework header comment.
    """
    target = Path(workspace) / rel
    if target.is_symlink() or not target.is_file():
        return "missing"
    try:
        existing = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "missing"
    normalized_existing = normalize_template_text(existing)
    normalized_template = normalize_template_text(template_text)
    if normalized_existing == normalized_template:
        return "unchanged"
    if header_marker and header_marker not in normalized_existing:
        return "preserved"
    known_hashes = {template_text_sha256(normalized_template)}
    known_hashes.update(str(item or "").strip().lower() for item in legacy_sha256)
    if template_text_sha256(normalized_existing) not in known_hashes:
        return "preserved"
    atomic_write_text(target, normalized_template)
    return "refreshed"


def refresh_managed_scaffold_files(
    workspace: Path,
    *,
    initial_state: str = ENTRY_INITIAL_STATE,
) -> List[str]:
    """Refresh framework-generated replay.test.mjs / build.mjs / run_tests.mjs /
    styles.css when stale.

    Existing files are refreshed only when their normalized content matches the
    current template or a known legacy template hash; custom files are preserved.
    Missing files are left untouched (new projects get them from the TECH scaffold).
    """
    refreshed: List[str] = []
    safe_initial = initial_state if initial_state in ENTRY_STATES else ENTRY_INITIAL_STATE
    replay_state = refresh_managed_template_file(
        workspace,
        "game/tests/replay.test.mjs",
        _render_replay_test_mjs(safe_initial),
        legacy_sha256=LEGACY_REPLAY_TEST_TEMPLATE_SHA256,
        header_marker=REPLAY_TEST_TEMPLATE_MARKER,
    )
    if replay_state == "refreshed":
        refreshed.append("game/tests/replay.test.mjs")
    build_state = refresh_managed_template_file(
        workspace,
        "game/tools/build.mjs",
        _render_build_mjs(),
        legacy_sha256=LEGACY_BUILD_MJS_TEMPLATE_SHA256,
        header_marker=BUILD_MJS_TEMPLATE_MARKER,
    )
    if build_state == "refreshed":
        refreshed.append("game/tools/build.mjs")
    run_tests_state = refresh_managed_template_file(
        workspace,
        "game/tools/run_tests.mjs",
        _render_web_canvas_ts_run_tests_mjs(),
        legacy_sha256=LEGACY_RUN_TESTS_TEMPLATE_SHA256,
        header_marker=RUN_TESTS_TEMPLATE_MARKER,
    )
    if run_tests_state == "refreshed":
        refreshed.append("game/tools/run_tests.mjs")
    smoke_tests_state = refresh_managed_template_file(
        workspace,
        "game/tools/run_smoke_tests.mjs",
        _render_html5_smoke_mjs(),
        legacy_sha256=LEGACY_RUN_SMOKE_TESTS_TEMPLATE_SHA256,
        header_marker="",
    )
    if smoke_tests_state == "refreshed":
        refreshed.append("game/tools/run_smoke_tests.mjs")
    styles_state = refresh_managed_template_file(
        workspace,
        "game/styles.css",
        _render_styles_css(),
        legacy_sha256=LEGACY_STYLES_CSS_TEMPLATE_SHA256,
        header_marker="",
    )
    if styles_state == "refreshed":
        refreshed.append("game/styles.css")
    return refreshed
