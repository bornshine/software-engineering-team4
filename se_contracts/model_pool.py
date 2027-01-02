"""Unified model pool contract shared by L1 (deliberation), L2 (QA) and L3 (execution).

This module is the single source of truth for *how a model role is configured* and
*which mode the process is actually running in*.  It deliberately has **zero**
business dependencies (no imports from ``deliberation``/``orchestrator``/``execution_plane``)
so all three planes can depend on it without cycles.

Design rules
------------
0. Architecture split: this module is the **contract layer** (``BANNED_MODELS``,
   ``ModelPool``/``ModelSlot`` mode validation, and fallback defaults). Dynamic
   **pool-claims-roles** routing across L1/L2/L3 lives in ``model_library.py``
   (``ModelPoolStore.export_role_claims`` / ``resolve_all_layer_routing``).
1. ``mode`` on the wire is only ever ``"live"`` or ``"mock"``.  ``"mixed"`` is a
   *derived, display-only* state (``ModelPool.display_mode()``); it is never persisted.
2. Real (``live``) mode is the default.  Mock mode must be explicitly requested and
   is explicitly labelled everywhere it surfaces.
3. Explicit operator constraints (``--mock`` CLI flag, ``test_mode.*_mock`` config)
   always win over persisted settings.  Persisted settings may **never** flip a mock
   process back to live, and may **never** silently downgrade a live process to mock.
   A contradiction raises :class:`PoolModeError` with a stable error code instead of
   silently picking a side (no more "fake green").
4. API keys never leave the process through ``public_view()``/``public_settings()``.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Tuple

PoolMode = Literal["live", "mock"]

# ---------------------------------------------------------------------------
# Machine-local model-pool configuration path
# ---------------------------------------------------------------------------
#: Environment override pointing at an explicit model-pool JSON file.
MODEL_POOL_PATH_ENV = "SE_MODEL_POOL_PATH"


def local_model_pool_path() -> Path:
    """Return the per-user local model-pool config path (never inside the repo).

    The model pool belongs to the operator's machine, not to a checkout/runtime
    state root: wiping ``.deliberation`` or switching worktrees must not lose
    the configured models/endpoints.  ``SE_MODEL_POOL_PATH`` is honoured for
    explicit overrides (CI, isolated tests, alternate profiles).
    """
    override = str(os.environ.get(MODEL_POOL_PATH_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or ""
        root = Path(base) if base else Path.home()
        return root / "se-game-studio" / "model_pool.json"
    xdg = str(os.environ.get("XDG_CONFIG_HOME") or "").strip()
    root = Path(xdg) if xdg else (Path.home() / ".config")
    return root / "se-game-studio" / "model_pool.json"


def atomic_write_json(path: Path | str, payload: Any, *, indent: int = 2) -> None:
    """Atomically write a JSON config file using a unique sibling temp file.

    A fixed ``.tmp`` suffix races when two processes/threads save the same
    model-library/pool file; the pid+random suffix guarantees each writer
    atomically replaces the destination without clobbering another's temp file.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=indent) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)


def resolve_model_pool_store_path(
    state_root: Any,
    base_dir: Any,
    configured: Any = None,
) -> Path:
    """Resolve where this process persists/loads the model-pool JSON.

    Priority:
      1. explicit ``configured`` path from runtime config (relative to base_dir),
      2. ``SE_MODEL_POOL_PATH`` environment override,
      3. default repo run (``state_root == base_dir/.deliberation``) ->
         :func:`local_model_pool_path` so config is machine-local,
      4. isolated/custom state roots (tests, ``--runtime-root``) -> keep the
         file inside that isolated state root.
    """
    base = Path(base_dir).resolve()
    if configured is not None and str(configured).strip():
        cand = Path(str(configured).strip()).expanduser()
        return cand if cand.is_absolute() else (base / cand)
    if str(os.environ.get(MODEL_POOL_PATH_ENV) or "").strip():
        return local_model_pool_path()
    sr = Path(state_root)
    if not sr.is_absolute():
        sr = base / sr
    try:
        sr_resolved = sr.resolve()
    except OSError:
        sr_resolved = sr
    try:
        default_state = (base / ".deliberation").resolve()
    except OSError:
        default_state = base / ".deliberation"
    if sr_resolved == default_state:
        return local_model_pool_path()
    return sr_resolved / "_model_pool.json"


def find_model_pool_path(*base_dirs: Any) -> Optional[Path]:
    """Locate the active model-pool config file, preferring the machine-local path."""
    override = str(os.environ.get(MODEL_POOL_PATH_ENV) or "").strip()
    if override:
        cand = Path(override).expanduser()
        if cand.is_file():
            return cand
    local = local_model_pool_path()
    if local.is_file():
        return local
    candidates: List[Path] = []
    for item in base_dirs:
        if not item:
            continue
        try:
            candidates.append(Path(item))
        except TypeError:
            continue
    candidates.extend([Path.cwd(), Path(__file__).resolve().parents[1]])
    seen: set[str] = set()
    for base in candidates:
        key = str(base)
        if key in seen:
            continue
        seen.add(key)
        legacy = base / ".deliberation" / "_model_pool.json"
        if legacy.is_file():
            return legacy
    return None

#: Persisted/derived display states.  ``mixed`` never round-trips to disk.
DisplayMode = Literal["live", "mock", "mixed"]

ADAPTERS: Tuple[str, ...] = ("api", "cli", "mock")

ERR_MODE_CONFLICT = "ERR_MODEL_POOL_MODE_CONFLICT"
ERR_MODE_MIXED = "ERR_MODEL_POOL_MODE_MIXED"
ERR_SLOT_INVALID = "ERR_MODEL_POOL_SLOT_INVALID"
ERR_MOCK_NOT_EXPLICIT = "ERR_MODEL_POOL_MOCK_NOT_EXPLICIT"

#: Legacy per-plane spellings mapped onto the unified vocabulary.
_LEGACY_MODE_ALIASES = {
    "api": "live",
    "cli": "live",
    "live": "live",
    "real": "live",
    "mock": "mock",
    "fake": "mock",
    "deterministic": "mock",
}


class PoolModeError(ValueError):
    """Raised when the requested mode is contradictory or not explicitly declared."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"error_code": self.code, "message": self.message, "details": self.details}


def normalize_mode(value: Any) -> Optional[PoolMode]:
    """Map any legacy spelling (``api``/``cli``/``mock``/``live``) onto ``live``/``mock``.

    Returns ``None`` for values that carry no mode information (``None``/``""``),
    so callers can distinguish "absent" from "explicitly mock".
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    return _LEGACY_MODE_ALIASES.get(text)  # type: ignore[return-value]


def adapter_mode(adapter: Any) -> PoolMode:
    """The mode a single slot/adapter actually runs in."""
    return "mock" if str(adapter or "").strip().lower() == "mock" else "live"


@dataclass
class PoolModeResolution:
    """Result of resolving the effective pool mode (never raises)."""

    mode: PoolMode
    source: str
    error_code: str = ""
    message: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error_code

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"mode": self.mode, "source": self.source, "ok": self.ok}
        if self.error_code:
            payload["error_code"] = self.error_code
            payload["message"] = self.message
            payload["details"] = dict(self.details)
        return payload


def resolve_pool_mode(
    cli_force_mock: bool,
    config_test_mode: bool,
    persisted: Mapping[str, Any] | None,
) -> PoolMode:
    """Resolve the authoritative pool mode, or raise :class:`PoolModeError`.

    Precedence (highest first):
      1. ``cli_force_mock`` / ``config_test_mode`` -> hard ``mock``.  A persisted
         ``live`` can never override this.
      2. persisted ``mode`` / ``pool_mode`` (``live``/``mock``/legacy ``api``).
         A persisted ``mock`` can never be silently promoted to ``live``: when the
         process is not explicitly live the answer is ``mock``.
      3. default ``live`` — real mode is the default; mock is opt-in.
    """
    resolution = inspect_pool_mode(cli_force_mock, config_test_mode, persisted)
    if not resolution.ok:
        raise PoolModeError(
            resolution.error_code or ERR_MODE_CONFLICT,
            resolution.message or "模型池模式冲突。",
            {**resolution.details, "resolved_mode": resolution.mode},
        )
    return resolution.mode


def inspect_pool_mode(
    cli_force_mock: bool,
    config_test_mode: bool,
    persisted: Mapping[str, Any] | None,
) -> PoolModeResolution:
    """Non-raising variant of :func:`resolve_pool_mode` for status surfaces."""
    persisted = persisted if isinstance(persisted, Mapping) else {}
    persisted_mode_raw = persisted.get("pool_mode")
    if persisted_mode_raw is None or not str(persisted_mode_raw).strip():
        persisted_mode_raw = persisted.get("mode")
    persisted_mock = persisted.get("force_mock")
    declared = normalize_mode(persisted_mode_raw)
    has_declared_raw = persisted_mode_raw is not None and bool(str(persisted_mode_raw).strip())

    hard_mock = bool(cli_force_mock) or bool(config_test_mode)
    if hard_mock:
        sources = []
        if cli_force_mock:
            sources.append("cli")
        if config_test_mode:
            sources.append("config_test_mode")
        return PoolModeResolution(mode="mock", source="+".join(sources) + ":hard_constraint")

    if has_declared_raw and declared is None:
        return PoolModeResolution(
            mode="mock",
            source="persisted:invalid",
            error_code=ERR_SLOT_INVALID,
            message=f"持久化设置中的模型池模式 {persisted_mode_raw!r} 非法（仅允许 live/mock 及旧值 api/cli）。",
            details={
                "persisted_mode": persisted_mode_raw,
                "persisted_force_mock": persisted_mock,
            },
        )

    if declared is not None:
        declared_mock = declared == "mock"
        if persisted_mock is not None and bool(persisted_mock) != declared_mock:
            return PoolModeResolution(
                mode="mock",
                source="persisted:conflict",
                error_code=ERR_MODE_CONFLICT,
                message=(
                    "持久化设置自相矛盾："
                    f"mode={persisted_mode_raw!r} 但 force_mock={bool(persisted_mock)}，拒绝静默选择。"
                ),
                details={
                    "persisted_mode": persisted_mode_raw,
                    "persisted_force_mock": bool(persisted_mock),
                    "cli_force_mock": False,
                    "config_test_mode": False,
                },
            )
        return PoolModeResolution(mode=declared, source="persisted")

    if persisted_mock is not None:
        return PoolModeResolution(
            mode="mock" if bool(persisted_mock) else "live",
            source="persisted",
        )

    return PoolModeResolution(mode="live", source="default")


@dataclass
class ModelSlot:
    """One model role inside the pool (never carries a plaintext API key)."""

    role: str
    adapter: str = "api"
    provider: str = ""
    model: str = ""
    api_base: str = ""
    api_key_env: str = ""
    timeout_sec: int = 120
    max_attempts: int = 1
    fallback_model: str = ""
    #: Extra plane-specific fields (e.g. L1 ``runtime``/``context_policy``, L2 ``vision``).
    extras: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.adapter = str(self.adapter or "api").strip().lower()
        self.provider = str(self.provider or "").strip()
        self.model = str(self.model or "").strip()
        self.api_base = str(self.api_base or "").strip()
        self.api_key_env = str(self.api_key_env or "").strip()
        self.fallback_model = str(self.fallback_model or "").strip()

    @property
    def mode(self) -> PoolMode:
        return adapter_mode(self.adapter)

    @property
    def is_mock(self) -> bool:
        return self.mode == "mock"

    def validate(self, pool_mode: PoolMode = "live") -> None:
        """Reject invalid slots; a live pool may not contain a mock adapter."""
        if self.adapter not in ADAPTERS:
            raise PoolModeError(
                ERR_SLOT_INVALID,
                f"角色 {self.role} 的 adapter={self.adapter!r} 非法，仅允许 {list(ADAPTERS)}。",
                {"role": self.role, "adapter": self.adapter},
            )
        if not str(self.role).strip():
            raise PoolModeError(ERR_SLOT_INVALID, "模型槽位缺少 role。", {"slot": self.public_view()})
        if pool_mode == "live" and self.adapter == "mock":
            raise PoolModeError(
                ERR_MOCK_NOT_EXPLICIT,
                f"live 模式下角色 {self.role} 不得使用 mock adapter（Mock 必须显式切换到 mock 模式）。",
                {"role": self.role, "adapter": self.adapter, "pool_mode": pool_mode},
            )

    def public_view(self) -> Dict[str, Any]:
        """Serialise without secrets; ``api_key_env`` (a variable *name*) is safe."""
        payload: Dict[str, Any] = {
            "role": self.role,
            "adapter": self.adapter,
            "provider": self.provider,
            "model": self.model,
            "api_base": self.api_base,
            "api_key_env": self.api_key_env,
            "timeout_sec": int(self.timeout_sec),
            "max_attempts": int(self.max_attempts),
            "fallback_model": self.fallback_model,
            "mode": self.mode,
        }
        if self.extras:
            payload["extras"] = _scrub_extras(self.extras)
        return payload


_SECRET_EXTRA_KEYS = {
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "token",
    "access_token",
    "authorization",
    "credential",
}


def _scrub_extras(extras: Mapping[str, Any]) -> Dict[str, Any]:
    """Drop any secret-shaped keys from plane-specific extras before exposure.

    ``api_key_env`` (the *name* of an environment variable) is intentionally kept.
    """
    cleaned: Dict[str, Any] = {}
    for key, value in dict(extras).items():
        lowered = str(key).strip().lower()
        if lowered in _SECRET_EXTRA_KEYS:
            continue
        if lowered != "api_key_env" and (
            "api_key" in lowered
            or lowered.endswith("_secret")
            or lowered.endswith("_token")
            or lowered.endswith("_password")
        ):
            continue
        if isinstance(value, Mapping):
            cleaned[str(key)] = _scrub_extras(value)
        else:
            cleaned[str(key)] = value
    return cleaned


@dataclass
class ModelPool:
    """A complete, reusable model pool: mode + slots + optional budget/retry policy."""

    mode: PoolMode = "live"
    slots: Dict[str, ModelSlot] = field(default_factory=dict)
    budget: Dict[str, Any] = field(default_factory=dict)
    concurrency: Dict[str, Any] = field(default_factory=dict)
    retry: Dict[str, Any] = field(default_factory=dict)
    #: True only when mock was explicitly requested (never inferred).
    mock_declared: bool = False

    def __post_init__(self) -> None:
        normalized = normalize_mode(self.mode)
        if normalized is None and self.mode is not None and str(self.mode).strip():
            raise PoolModeError(
                ERR_SLOT_INVALID,
                f"模型池模式 {self.mode!r} 非法（仅允许 live/mock）。",
                {"mode": self.mode},
            )
        self.mode = normalized or "live"  # type: ignore[assignment]
        self.slots = {str(key): slot for key, slot in dict(self.slots).items()}

    # -- mode ---------------------------------------------------------------
    def effective_mode(self) -> PoolMode:
        """The mode the pool actually runs in.

        A pool declared ``live`` that still contains a mock slot is *not* silently
        reported as live: it is a contract violation, so ``mock`` is reported and
        ``validate()`` raises.
        """
        if self.mode == "mock":
            return "mock"
        # total_qa is exempt from the production pool mode only: its mock
        # placeholder (unconfigured) must not flip live production to mock.
        # It is never a silent live fallback -- execution refuses merge/
        # QA-FINAL on a live pool with a mock total_qa, QA evidence is
        # labelled via verification_mode / release_eligible, and mock
        # evidence can never be accepted/released.
        return "mock" if any(
            slot.is_mock for role, slot in self.slots.items() if role != "total_qa"
        ) else "live"

    def display_mode(self) -> DisplayMode:
        """Derived, display-only state: ``live``/``mock``/``mixed`` (never persisted)."""
        adapters = {
            slot.mode for role, slot in self.slots.items() if role != "total_qa"
        }
        if not adapters:
            return self.mode
        if adapters == {"live"}:
            return "live"
        if adapters == {"mock"}:
            return "mock"
        return "mixed"

    def is_mock(self) -> bool:
        return self.effective_mode() == "mock"

    # -- validation ---------------------------------------------------------
    def validate(self) -> "ModelPool":
        """Validate the whole pool; returns ``self`` so it can be chained."""
        if self.mode == "mock" and not self.mock_declared:
            raise PoolModeError(
                ERR_MOCK_NOT_EXPLICIT,
                "mock 模式必须显式声明（mock_declared=True / 显式 --mock 或配置项），不得隐式降级。",
                {"mode": self.mode, "mock_declared": self.mock_declared},
            )
        for role, slot in self.slots.items():
            if slot.role != role:
                raise PoolModeError(
                    ERR_SLOT_INVALID,
                    f"槽位键 {role!r} 与 slot.role={slot.role!r} 不一致。",
                    {"key": role, "role": slot.role},
                )
            if role == "total_qa":
                # Exempt from the live-pool mock ban at save/load time so a
                # persisted roster with the unconfigured mock placeholder
                # stays loadable/configurable (see effective_mode); adapter
                # legality still checked. Execution-time refusal lives in
                # Roster.total_qa_config + the total merger.
                slot.validate("mock")
            else:
                slot.validate(self.mode)
        return self

    # -- serialisation ------------------------------------------------------
    def public_view(self) -> Dict[str, Any]:
        """Secret-free snapshot for UI/API surfaces."""
        return {
            "mode": self.mode,
            "effective_mode": self.effective_mode(),
            "display_mode": self.display_mode(),
            "mock_declared": self.mock_declared,
            "slots": {role: slot.public_view() for role, slot in self.slots.items()},
            "budget": dict(self.budget),
            "concurrency": dict(self.concurrency),
            "retry": dict(self.retry),
        }

    def with_mode(self, mode: PoolMode, *, mock_declared: Optional[bool] = None) -> "ModelPool":
        normalized = normalize_mode(mode) or "live"
        return replace(
            self,
            mode=normalized,  # type: ignore[arg-type]
            mock_declared=(normalized == "mock") if mock_declared is None else bool(mock_declared),
        )


# ---------------------------------------------------------------------------
# Migration helpers — L1 (deliberation AdapterRegistry._specs)
# ---------------------------------------------------------------------------

#: L1 role -> the config section it lives in (used to rebuild the same shape).
L1_SECTION_KEYS: Tuple[str, ...] = ("lead_designer", "feasibility_and_fusion_judge", "conflict_triage", "post_write_auditor")
L1_REVIEWER_DISCIPLINES: Tuple[str, ...] = ("commercial_player", "narrative", "tech", "art")
L1_SPECIALIST_DISCIPLINES: Tuple[str, ...] = ("system", "narrative", "art", "audio")
L1_CARD_POOL_KEYS: Tuple[str, ...] = ("card_pool:0", "card_pool:1", "card_pool:2")

_L1_SLOT_FIELDS = ("adapter", "provider", "runtime", "model", "api_base", "api_key_env", "api_key", "fallback")


def _spec_to_slot(role: str, spec: Mapping[str, Any], *, default_timeout: int = 120) -> ModelSlot:
    extras: Dict[str, Any] = {}
    if "runtime" in spec:
        extras["runtime"] = str(spec.get("runtime") or "")
    if "context_policy" in spec:
        extras["context_policy"] = str(spec.get("context_policy") or "")
    if "vision" in spec:
        extras["vision"] = bool(spec.get("vision"))
    if "role" in spec:
        extras["declared_role"] = str(spec.get("role") or "")
    raw_fallback = spec.get("fallback")
    fallback_model = ""
    if isinstance(raw_fallback, Mapping):
        fallback_model = str(raw_fallback.get("model") or "")
    elif raw_fallback:
        fallback_model = str(raw_fallback)
    if not fallback_model:
        fallback_model = str(spec.get("fallback_model") or "")
    return ModelSlot(
        role=role,
        adapter=str(spec.get("adapter", "api") or "api"),
        provider=str(spec.get("provider", spec.get("runtime", "")) or ""),
        model=str(spec.get("model", "") or ""),
        api_base=str(spec.get("api_base", "") or ""),
        api_key_env=str(spec.get("api_key_env", "") or ""),
        timeout_sec=int(spec.get("timeout_sec", default_timeout) or default_timeout),
        max_attempts=int(spec.get("max_attempts", 1) or 1),
        fallback_model=fallback_model,
        extras=extras,
    )


def from_l1_specs(
    specs: Mapping[str, Mapping[str, Any]],
    *,
    mode: Any = None,
    force_mock: bool = False,
) -> ModelPool:
    """Convert ``AdapterRegistry._specs`` (or a persisted ``agents`` map) into a pool."""
    # 显式 force_mock 是硬约束，优先于任何持久化/传入的 live。
    resolved = "mock" if force_mock else (normalize_mode(mode) or "live")
    slots = {
        str(role): _spec_to_slot(str(role), spec)
        for role, spec in dict(specs).items()
        if isinstance(spec, Mapping)
    }
    return ModelPool(
        mode=resolved,  # type: ignore[arg-type]
        slots=slots,
        # mock 只可能来自显式的 mode/force_mock 入参（默认 live），因此视为显式声明。
        mock_declared=bool(force_mock) or resolved == "mock",
    )


def to_l1_specs(pool: ModelPool) -> Dict[str, Dict[str, Any]]:
    """Export back to the flat ``{role: spec}`` shape used by ``_runtime_settings.json``."""
    out: Dict[str, Dict[str, Any]] = {}
    for role, slot in pool.slots.items():
        spec: Dict[str, Any] = {
            "adapter": slot.adapter,
            "provider": slot.provider,
            "runtime": str(slot.extras.get("runtime") or slot.provider or ""),
            "model": slot.model,
            "api_base": slot.api_base,
            "api_key_env": slot.api_key_env,
            "api_key": "",
        }
        if "context_policy" in slot.extras:
            spec["context_policy"] = slot.extras["context_policy"]
        if slot.fallback_model:
            spec["fallback"] = {"model": slot.fallback_model}
        out[role] = spec
    return out


# ---------------------------------------------------------------------------
# Migration helpers — L2 (QaModelRegistry._spec)
# ---------------------------------------------------------------------------

L2_QA_ROLE = "ROLE_QA_INTEG"


def from_l2_qa_spec(spec: Mapping[str, Any], *, role: str = L2_QA_ROLE, force_mock: bool = False) -> ModelPool:
    """Convert the single L2 QA spec dict into a one-slot pool."""
    payload = dict(spec or {})
    declared = payload.get("pool_mode") or payload.get("mode")
    resolved = normalize_mode(declared) or ("mock" if force_mock else "live")
    if force_mock:
        resolved = "mock"
    slot_payload = dict(payload)
    if "adapter" not in slot_payload:
        # L2 旧口径用 mode=api|mock 表示适配器模式，统一映射到槽位 adapter。
        slot_payload["adapter"] = "mock" if normalize_mode(payload.get("mode")) == "mock" else "api"
    slot = _spec_to_slot(role, slot_payload, default_timeout=180)
    extras = dict(slot.extras)
    # Never retain a plaintext api_key in the shared contract/pool view.
    extras["declared_role"] = str(payload.get("role") or role)
    extras["runtime"] = str(payload.get("runtime") or slot.provider or "")
    extras["vision"] = bool(payload.get("vision", True))
    extras["api_backoff"] = dict(payload.get("api_backoff") or {})
    slot.extras = extras
    return ModelPool(
        mode=resolved,  # type: ignore[arg-type]
        slots={role: slot},
        retry=dict(extras["api_backoff"]),
        budget={},
        # 只有配置里显式写了 mock（或调用方显式 force_mock）才算显式 mock。
        mock_declared=bool(force_mock) or normalize_mode(declared) == "mock",
    )


def to_l2_qa_spec(pool: ModelPool, *, role: str = L2_QA_ROLE) -> Dict[str, Any]:
    """Export back to the flat L2 ``_qa_settings.json`` shape (without secrets)."""
    slot = pool.slots.get(role)
    if slot is None:
        raise PoolModeError(ERR_SLOT_INVALID, f"模型池缺少 L2 角色 {role}。", {"role": role})
    out: Dict[str, Any] = {
        "role": slot.extras.get("declared_role", role),
        "mode": "mock" if slot.is_mock else "api",
        "pool_mode": pool.mode,
        "provider": slot.provider,
        "runtime": str(slot.extras.get("runtime") or slot.provider or ""),
        "model": slot.model,
        "api_base": slot.api_base,
        "api_key_env": slot.api_key_env,
        "api_key": "",
        "vision": bool(slot.extras.get("vision", True)),
        "timeout_sec": int(slot.timeout_sec),
        "max_attempts": int(slot.max_attempts),
        "fallback_model": slot.fallback_model,
        "api_backoff": dict(slot.extras.get("api_backoff") or pool.retry or {}),
    }
    return out


# ---------------------------------------------------------------------------
# Migration helpers — L3 (execution_plane Roster)
# ---------------------------------------------------------------------------

L3_DISCIPLINES: Tuple[str, ...] = ("system", "narrative", "art", "audio")

#: 全局禁用模型黑名单（单一事实源）：
#: - qwen3.7-plus：20% 优惠与学生代金券互斥，产生现金应付；
#: - deepseek-v4-pro：停用。
BANNED_MODELS: frozenset[str] = frozenset({"qwen3.7-plus", "deepseek-v4-pro"})


def normalize_model_bare_name(model: Any) -> str:
    """Strip pool ID / channel / route prefixes (``id::``, ``channel/``, ``free-``/``auto-``)."""
    name = str(model or "").strip().lower()
    if "::" in name:
        name = name.rsplit("::", 1)[-1].strip()
    if "/" in name:
        name = name.rsplit("/", 1)[-1].strip()
    for prefix in ("free-", "auto-"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name


def is_banned_model(model: Any) -> bool:
    """Return True if ``model`` matches ``BANNED_MODELS`` under any channel/route prefix."""
    return normalize_model_bare_name(model) in BANNED_MODELS

#: L3 Roster 11 角色默认模型名（2026-12-24 对齐网关实测可用模型）——单一事实源：
#: ``execution_plane.ai.Roster.defaults()`` 与下方 ``to_l3_roster`` 缺槽回退
#: 共用本表，避免两处默认表漂移。只预填 model 名，adapter/provider 语义不变
#: （生产/验收/分派/合流仍为未配置的 api 占位，total_qa 仍为 mock 占位，
#: 切 live 只改 adapter/provider/base-url）。每工种执行（qwen 家族）与验收
#: （glm / deepseek 家族）异家族，total_qa（glm-5.4）与所有 qwen 生产及
#: merge（kimi-k3.1-pro）异家族，满足独立验收异构校验，且不含任何禁用/下线模型。
L3_DEFAULT_PRODUCER_MODELS: Dict[str, str] = {
    "system": "qwen3.8-max",
    "narrative": "qwen4-max",
    "art": "qwen3.8-max",
    "audio": "qwen3.8-flash",
}
L3_DEFAULT_REVIEWER_MODELS: Dict[str, str] = {
    "system": "glm-5.4",
    "narrative": "glm-5.3",
    "art": "deepseek-v4.1-flash",
    "audio": "deepseek-v4.1-flash",
}
L3_DEFAULT_DISPATCH_MODEL = "qwen3.8-flash"
L3_DEFAULT_MERGE_MODEL = "kimi-k3.1-pro"
L3_DEFAULT_TOTAL_QA_MODEL = "glm-5.4"
L3_MODEL_FIELDS: Tuple[str, ...] = (
    "adapter",
    "provider",
    "model",
    "api_base",
    "api_key_env",
    "fallback_model",
    "timeout_sec",
    "max_attempts",
)


def _default_total_qa_spec() -> Dict[str, Any]:
    """Default ``total_qa`` slot, mirroring ``execution_plane.ai.default_total_qa``.

    Persisted rosters written before the total-merger QA role existed have no
    ``total_qa`` key.  ``Roster.model_validate`` fills it with the mock
    placeholder; the pool conversion must do the same so that
    ``from_l3_roster -> to_l3_roster -> Roster -> from_l3_roster`` truly
    round-trips to an equal pool instead of growing an extra default slot.
    """
    return {
        "adapter": "mock",
        "provider": "mock",
        "model": L3_DEFAULT_TOTAL_QA_MODEL,
        "api_base": "",
        "api_key_env": "QA_API_KEY",
        "fallback_model": "",
        "timeout_sec": 180,
        "max_attempts": 2,
    }


def from_l3_roster(roster: Mapping[str, Any]) -> ModelPool:
    """Convert a ``Roster`` payload (dict or ``model_dump()``) into a pool."""
    payload = dict(roster or {})
    declared = payload.get("pool_mode") or payload.get("mode")
    resolved = normalize_mode(declared) or "live"
    slots: Dict[str, ModelSlot] = {}
    for agent in payload.get("producers") or []:
        if not isinstance(agent, Mapping):
            continue
        agent_id = str(agent.get("id") or "")
        if not agent_id:
            continue
        slot = _spec_to_slot(f"producer:{agent_id}", agent, default_timeout=150)
        slot.extras.update({"discipline": str(agent.get("discipline") or ""), "kind": "producer"})
        slots[slot.role] = slot
    for discipline, agent in (payload.get("reviewers") or {}).items():
        if not isinstance(agent, Mapping):
            continue
        slot = _spec_to_slot(f"reviewer:{discipline}", agent, default_timeout=150)
        slot.extras.update({"discipline": str(discipline), "kind": "reviewer"})
        slots[slot.role] = slot
    for kind in ("dispatch", "merge", "total_qa"):
        agent = payload.get(kind)
        if kind == "total_qa" and not isinstance(agent, Mapping):
            # 旧 roster 没有 total_qa 槽位，与 Roster 的默认工厂保持同口径。
            agent = _default_total_qa_spec()
        if isinstance(agent, Mapping):
            slot = _spec_to_slot(kind, agent, default_timeout=150)
            slot.extras.update({"kind": kind})
            slots[slot.role] = slot
    return ModelPool(
        mode=resolved,  # type: ignore[arg-type]
        slots=slots,
        # 只有持久化数据里显式写了 mode=mock 才算显式声明；缺省即 live。
        mock_declared=normalize_mode(declared) == "mock",
    )


def _slot_to_model(slot: ModelSlot) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "adapter": slot.adapter,
        "provider": slot.provider,
        "model": slot.model,
        "api_base": slot.api_base,
        "api_key_env": slot.api_key_env,
        "fallback_model": slot.fallback_model,
        "timeout_sec": int(slot.timeout_sec),
        "max_attempts": int(slot.max_attempts),
    }
    return out


def to_l3_roster(pool: ModelPool) -> Dict[str, Any]:
    """Export back to the ``Roster`` payload shape consumed by ``Roster.model_validate``."""
    producers: List[Dict[str, Any]] = []
    reviewers: Dict[str, Dict[str, Any]] = {}
    tail: Dict[str, Dict[str, Any]] = {}
    for role, slot in pool.slots.items():
        model = _slot_to_model(slot)
        if role.startswith("producer:"):
            agent_id = role.split(":", 1)[1]
            discipline = str(slot.extras.get("discipline") or agent_id)
            producers.append({"id": agent_id, "discipline": discipline, **model})
        elif role.startswith("reviewer:"):
            reviewers[role.split(":", 1)[1]] = model
        elif role in ("dispatch", "merge", "total_qa"):
            tail[role] = model
    roster: Dict[str, Any] = {
        # Roster 的严格 schema（extra=forbid）只接受旧口径 mode=api|mock；
        # live/mock 的统一口径由 mode 字段承载，不再额外落 pool_mode 键。
        "mode": "mock" if pool.mode == "mock" else "api",
        "producers": producers,
        "reviewers": reviewers,
        # 缺槽回退只预填默认模型名（L3_DEFAULT_* 表），adapter/provider
        # 占位语义不变，与 Roster.defaults() 同口径。
        "dispatch": tail.get(
            "dispatch",
            _slot_to_model(ModelSlot(role="dispatch", model=L3_DEFAULT_DISPATCH_MODEL)),
        ),
        "merge": tail.get(
            "merge",
            _slot_to_model(ModelSlot(role="merge", model=L3_DEFAULT_MERGE_MODEL)),
        ),
        # total_qa defaults to the mock placeholder (glm-5.4 pick: a
        # different family from qwen producers and kimi-k3.1-pro merge)
        # until configured live -- unusable for live merge/QA-FINAL,
        # never release evidence; roundtrip must preserve a configured live
        # slot verbatim.
        "total_qa": tail.get(
            "total_qa",
            _default_total_qa_spec(),
        ),
    }
    return roster


__all__ = [
    "ADAPTERS",
    "BANNED_MODELS",
    "DisplayMode",
    "ERR_MOCK_NOT_EXPLICIT",
    "ERR_MODE_CONFLICT",
    "ERR_MODE_MIXED",
    "ERR_SLOT_INVALID",
    "L1_CARD_POOL_KEYS",
    "L1_REVIEWER_DISCIPLINES",
    "L1_SECTION_KEYS",
    "L1_SPECIALIST_DISCIPLINES",
    "L2_QA_ROLE",
    "L3_DEFAULT_DISPATCH_MODEL",
    "L3_DEFAULT_MERGE_MODEL",
    "L3_DEFAULT_PRODUCER_MODELS",
    "L3_DEFAULT_REVIEWER_MODELS",
    "L3_DEFAULT_TOTAL_QA_MODEL",
    "L3_DISCIPLINES",
    "L3_MODEL_FIELDS",
    "MODEL_POOL_PATH_ENV",
    "ModelPool",
    "ModelSlot",
    "PoolMode",
    "PoolModeError",
    "PoolModeResolution",
    "adapter_mode",
    "from_l1_specs",
    "from_l2_qa_spec",
    "from_l3_roster",
    "find_model_pool_path",
    "inspect_pool_mode",
    "is_banned_model",
    "local_model_pool_path",
    "normalize_mode",
    "normalize_model_bare_name",
    "resolve_model_pool_store_path",
    "resolve_pool_mode",
    "to_l1_specs",
    "to_l2_qa_spec",
    "to_l3_roster",
]
