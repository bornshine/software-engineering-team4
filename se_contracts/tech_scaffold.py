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

import html
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
import yaml

from .write_scope import is_path_allowed

SUPPORTED_WEB_ENGINES: Tuple[str, ...] = ("html5-web", "web-canvas-ts")

PLATFORM_MANAGED_EXCLUDED_PATHS = frozenset({
    "game/tools/rule_runtime.mjs",
    "game/tools/rule_runtime.gd",
})
PLATFORM_MANAGED_EXCLUDED_PREFIXES: Tuple[str, ...] = (
    "game/src/platform/",
)

_ENTRY_STATES: Tuple[str, ...] = ("ready", "playing", "paused", "won", "lost")
_MARKDOWN_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)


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
    meta = {
        "project_id": project_id,
        "spec_version": spec_version,
        "contract_sha256": contract_sha256,
        "state_count": len(states),
        "event_count": len(events),
        "input_count": len(inputs),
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
    doc = {
        "schema_version": "save_schema/v1",
        "project_id": contract["meta"]["project_id"],
        "spec_version": contract["meta"]["spec_version"],
        "contract_sha256": contract["meta"]["contract_sha256"],
        "envelope": {
            "version": {"type": "int", "default": 1},
            "seq": {"type": "int", "default": 0},
            "entry_state": {"type": "string", "default": "playing"},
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


def _render_index_html(title: str, engine_id: str) -> str:
    safe_title = html.escape(title, quote=True)
    safe_engine = html.escape(engine_id, quote=True)
    return (
        "<!doctype html>\n"
        "<html lang=\"zh-CN\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"  <title>{safe_title}</title>\n"
        "  <link rel=\"stylesheet\" href=\"./styles.css\" />\n"
        "</head>\n"
        "<body>\n"
        "  <main id=\"game-root\" class=\"game-shell\">\n"
        "    <header id=\"hud\" class=\"game-hud\">\n"
        "      <div class=\"hud-meta\">\n"
        f"        <h1 class=\"hud-title\">{safe_title}</h1>\n"
        f"        <span class=\"hud-engine\">{safe_engine}</span>\n"
        "      </div>\n"
        "      <div class=\"hud-controls\">\n"
        "        <button data-testid=\"game-start\" type=\"button\" class=\"hud-start\">开始</button>\n"
        "        <output data-testid=\"game-state\" data-game-state=\"playing\" class=\"hud-state\">playing</output>\n"
        "        <output id=\"game-phase\" data-game-phase=\"boot\" class=\"hud-phase\">boot</output>\n"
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
        ":root {\n"
        "  color-scheme: dark;\n"
        "  font-family: \"Segoe UI\", \"Microsoft YaHei\", system-ui, sans-serif;\n"
        "  background: #10151c;\n"
        "  color: #edf2f7;\n"
        "}\n"
        "* { box-sizing: border-box; }\n"
        "html, body {\n"
        "  margin: 0;\n"
        "  min-height: 100vh;\n"
        "  overflow-y: auto;\n"
        "  background: #10151c;\n"
        "  color: #edf2f7;\n"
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
        "  border: 1px solid #2a3444;\n"
        "  border-radius: 10px;\n"
        "  background: #171f2a;\n"
        "}\n"
        ".hud-meta { display: flex; flex-direction: column; gap: 2px; }\n"
        ".hud-title { margin: 0; font-size: 20px; letter-spacing: 0.02em; }\n"
        ".hud-engine { font-size: 12px; color: #90a4bd; }\n"
        ".hud-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }\n"
        ".hud-start {\n"
        "  padding: 8px 18px;\n"
        "  border: 1px solid #4c82c3;\n"
        "  border-radius: 8px;\n"
        "  background: #23476f;\n"
        "  color: #f4f7fb;\n"
        "  font-size: 14px;\n"
        "  cursor: pointer;\n"
        "}\n"
        ".hud-start:hover { background: #2c5787; }\n"
        ".hud-state, .hud-phase {\n"
        "  padding: 6px 10px;\n"
        "  border-radius: 6px;\n"
        "  border: 1px solid #2a3444;\n"
        "  background: #10151c;\n"
        "  font-size: 13px;\n"
        "  color: #c8d6e5;\n"
        "}\n"
        ".stage-wrap { display: flex; justify-content: center; width: 100%; }\n"
        "#game-canvas {\n"
        "  width: 100%;\n"
        "  max-width: 960px;\n"
        "  height: auto;\n"
        "  display: block;\n"
        "  border-radius: 10px;\n"
        "  border: 1px solid #2a3444;\n"
        "  background: #141b24;\n"
        "}\n"
        ".hud-log {\n"
        "  min-height: 28px;\n"
        "  font-size: 13px;\n"
        "  color: #9cb0c7;\n"
        "}\n"
    )


def _render_main_js(title: str, engine_id: str) -> str:
    title_lit = json.dumps(title, ensure_ascii=False)
    engine_lit = json.dumps(engine_id, ensure_ascii=False)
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
        "export const ENTRY_STATES = Object.freeze([\"ready\", \"playing\", \"paused\", \"won\", \"lost\"]);\n\n"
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
        "    entryState: \"playing\",\n"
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


def _render_main_ts(title: str, engine_id: str) -> str:
    title_lit = json.dumps(title, ensure_ascii=False)
    engine_lit = json.dumps(engine_id, ensure_ascii=False)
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
        "export const ENTRY_STATES = Object.freeze([\"ready\", \"playing\", \"paused\", \"won\", \"lost\"]);\n\n"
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
        "    entryState: \"playing\",\n"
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
        "const preserveExisting = existing !== null && !existing.startsWith(GENERATED_HEADER);\n"
        "if (preserveExisting && existing.trim().length === 0) {\n"
        "  errors.push(\"existing src/main.js is empty\");\n"
        "}\n"
        "if (!preserveExisting && (!fs.existsSync(srcFile) || fs.statSync(srcFile).size === 0)) {\n"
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
        "    const tsSource = fs.readFileSync(srcFile, \"utf-8\");\n"
        "    const jsOut = stripTsToJs(tsSource);\n"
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
        required.extend(["tsconfig.json", "src/main.ts", "tools/build.mjs", "tests/replay.test.mjs"])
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
    return (
        "// Standalone smoke verification for html5-web entry wiring.\n"
        "import fs from \"node:fs\";\n"
        "import path from \"node:path\";\n"
        "import { fileURLToPath } from \"node:url\";\n\n"
        "const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), \"..\");\n"
        "const errors = [];\n"
        "for (const rel of [\"index.html\", \"src/main.js\", \"styles.css\"]) {\n"
        "  if (!fs.existsSync(path.join(root, rel))) errors.push(`missing: ${rel}`);\n"
        "}\n"
        "const htmlPath = path.join(root, \"index.html\");\n"
        "if (fs.existsSync(htmlPath)) {\n"
        "  const txt = fs.readFileSync(htmlPath, \"utf-8\");\n"
        "  if (!txt.includes(\"./src/main.js\")) errors.push(\"index.html missing ./src/main.js script ref\");\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ passed: errors.length === 0, engine: \"html5-web\", errors }) + \"\\n\");\n"
        "process.exit(errors.length === 0 ? 0 : 1);\n"
    )


def _render_scenario_replay_mjs() -> str:
    """Return the authoritative scenario_replay.mjs template verbatim."""
    template_path = Path(__file__).resolve().parent / "templates" / "scenario_replay.mjs"
    return template_path.read_text(encoding="utf-8")


def _render_replay_test_mjs() -> str:
    return (
        "// Contract and authoritative replay harness interface test (node:test).\n"
        "import test from \"node:test\";\n"
        "import assert from \"node:assert/strict\";\n"
        "import fs from \"node:fs\";\n"
        "import path from \"node:path\";\n"
        "import { fileURLToPath, pathToFileURL } from \"node:url\";\n\n"
        "const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), \"..\");\n\n"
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
        "  const mod = await import(pathToFileURL(path.join(root, \"src\", \"main.js\")).href);\n"
        "  if (typeof mod.createGameHost === \"function\") {\n"
        "    assert.equal(typeof mod.mountHost, \"function\");\n"
        "    const host = mod.createGameHost();\n"
        "    assert.equal(host.store.state.entryState, \"playing\");\n"
        "    const step = host.store.stepFrame(16);\n"
        "    assert.equal(step.tick, 1);\n"
        "    return;\n"
        "  }\n"
        "  const runtimeEntry = [mod.createRuntimeCore, mod.startGame, mod.default]\n"
        "    .find((candidate) => typeof candidate === \"function\");\n"
        "  if (!runtimeEntry) {\n"
        "    assert.fail(\"real runtime entry must export createRuntimeCore/startGame/default\");\n"
        "  }\n"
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
            "test": "node tools/verify.mjs && node --test tests/replay.test.mjs",
        }
    else:
        scripts = {
            "build": "node tools/build_check.mjs",
            "test": "node tools/verify.mjs && node --test tests/replay.test.mjs",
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
    title = _resolve_project_title(session, bundle)
    project_id = contract["meta"]["project_id"]

    candidates: List[Tuple[str, str]] = [
        ("game/package.json", _render_package_json(project_id, engine_id)),
        ("game/index.html", _render_index_html(title, engine_id)),
        ("game/styles.css", _render_styles_css()),
        ("game/src/contracts/contract_registry.js", _render_contract_registry_js(contract, engine_id)),
        ("game/data/state_event_contract.yaml", _render_state_event_contract_yaml(contract)),
        ("game/data/save_schema.yaml", _render_save_schema_yaml(contract)),
        ("game/tools/verify.mjs", _render_verify_mjs(engine_id)),
        ("game/tests/replay.test.mjs", _render_replay_test_mjs()),
    ]
    if engine_id == "web-canvas-ts":
        main_ts = _render_main_ts(title, engine_id)
        candidates.extend([
            ("game/tsconfig.json", _render_tsconfig_json()),
            ("game/src/main.ts", main_ts),
            ("game/src/main.js", _strip_ts_to_js(main_ts)),
            ("game/tools/build.mjs", _render_build_mjs()),
        ])
    else:
        candidates.extend([
            ("game/src/main.js", _render_main_js(title, engine_id)),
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
