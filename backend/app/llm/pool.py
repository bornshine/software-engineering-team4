from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.db import Database
from app.errors import WorkbenchError
from app.llm.transport import LOCAL_KEYLESS_PROVIDERS, LLMTransport, is_loopback_url
from app.models.llm import (
    CapabilitySlot,
    ModelDeleteResponse,
    ModelEntry,
    ModelPoolConfig,
    ModelPoolUpdateRequest,
    ModelProbeItem,
    ModelProbeResponse,
    ModelProbeSummary,
    ModelScanRequest,
    ModelScanResponse,
    ModelSourceStatus,
    ModelStatItem,
    RoutingStrategy,
    SlotBindings,
)

CAPABILITY_SLOTS: tuple[CapabilitySlot, ...] = (
    "architect",
    "creative_review",
    "system_code",
    "content_design",
    "independent_qa",
    "fast_utility",
)

PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "ollama": ("http://127.0.0.1:11434/v1", ""),
    "lmstudio": ("http://127.0.0.1:1234/v1", ""),
    "custom_openai": ("", "CUSTOM_OPENAI_API_KEY"),
    "cli": ("", ""),
}

SLOT_BASELINE_LATENCY_SEC: dict[str, float] = {
    "architect": 20.0,
    "creative_review": 12.0,
    "system_code": 18.0,
    "content_design": 16.0,
    "independent_qa": 14.0,
    "fast_utility": 6.0,
}

_COMMON_CLI_BINARIES = ("agy", "claude", "codex", "gemini")

_CLI_SPECS: dict[str, dict[str, Any]] = {
    "agy": {
        "model_id": "cli_agy",
        "display_name": "AGY CLI",
        "family": "agy",
        "cli_args": ["-p"],
        "quality_tier": 4,
        "speed_tier": 4,
    },
    "claude": {
        "model_id": "cli_claude",
        "display_name": "Claude CLI",
        "family": "anthropic",
        "cli_args": ["-p"],
        "quality_tier": 5,
        "speed_tier": 3,
    },
    "codex": {
        "model_id": "cli_codex",
        "display_name": "Codex CLI",
        "family": "openai",
        "cli_args": [
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-c",
            'approval_policy="never"',
        ],
        "quality_tier": 5,
        "speed_tier": 3,
    },
    "gemini": {
        "model_id": "cli_gemini",
        "display_name": "Gemini CLI",
        "family": "gemini",
        "cli_args": ["-p"],
        "quality_tier": 4,
        "speed_tier": 4,
    },
}

_CLOUD_ENV_SOURCES: tuple[tuple[str, str], ...] = (
    ("OPENAI_API_KEY", "OpenAI 云端密钥"),
    ("GEMINI_API_KEY", "Gemini 云端密钥"),
    ("ANTHROPIC_API_KEY", "Anthropic 云端密钥"),
    ("DEEPSEEK_API_KEY", "DeepSeek 云端密钥"),
)

_DEFAULT_MAGPIE_ENDPOINTS: tuple[str, ...] = (
    "http://127.0.0.1:3425/v1",
    "http://127.0.0.1:8045/v1",
)
_MAX_DISCOVERED_PER_SOURCE = 240
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify_model_id(prefix: str, raw: str) -> str:
    slug = _SLUG_RE.sub("_", (raw or "").strip().lower()).strip("_")
    if not slug:
        slug = "model"
    full = f"{prefix}_{slug}"
    return full[:120]


def _normalize_custom_base_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = f"http://{url}"
    url = url.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    if not url.endswith("/v1") and "/v1/" not in url:
        url = f"{url}/v1"
    return url


def _normalize_custom_endpoints(endpoints: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in endpoints:
        norm = _normalize_custom_base_url(item)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _guess_family(model_name: str, fallback: str) -> str:
    low = (model_name or "").lower()
    if any(k in low for k in ("claude", "anthropic", "sonnet", "opus", "haiku")):
        return "anthropic"
    if any(k in low for k in ("gpt", "openai", "o1", "o3", "o4", "codex")):
        return "openai"
    if "gemini" in low:
        return "gemini"
    if "deepseek" in low:
        return "deepseek"
    if "qwen" in low:
        return "qwen"
    if "llama" in low:
        return "llama"
    if "mistral" in low:
        return "mistral"
    return fallback


def _endpoint_tag(base_url: str) -> str:
    parsed = urlparse(base_url)
    if parsed.hostname in {"127.0.0.1", "localhost", "::1"} and parsed.port in {3425, 8045}:
        return "magpie"
    port = str(parsed.port) if parsed.port else "http"
    host = _SLUG_RE.sub("_", (parsed.hostname or "gw").lower()).strip("_") or "gw"
    return f"gw_{host}_{port}"


def _default_entries() -> list[ModelEntry]:
    return [
        ModelEntry(
            model_id="openai_gpt4o",
            display_name="OpenAI GPT-4o",
            provider="openai",
            family="openai",
            transport="http",
            model_name="gpt-4o",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            enabled=True,
            supports_vision=True,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=120.0,
            quality_tier=5,
            speed_tier=4,
            capabilities=[
                "architect",
                "creative_review",
                "system_code",
                "content_design",
                "independent_qa",
                "fast_utility",
            ],
        ),
        ModelEntry(
            model_id="openai_gpt4o_mini",
            display_name="OpenAI GPT-4o mini",
            provider="openai",
            family="openai",
            transport="http",
            model_name="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            enabled=True,
            supports_vision=True,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=90.0,
            quality_tier=3,
            speed_tier=5,
            capabilities=["creative_review", "content_design", "fast_utility"],
        ),
        ModelEntry(
            model_id="gemini_2_5_pro",
            display_name="Gemini 2.5 Pro",
            provider="gemini",
            family="gemini",
            transport="http",
            model_name="gemini-2.5-pro",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key_env="GEMINI_API_KEY",
            enabled=True,
            supports_vision=True,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=120.0,
            quality_tier=5,
            speed_tier=3,
            capabilities=[
                "architect",
                "creative_review",
                "system_code",
                "content_design",
                "independent_qa",
            ],
        ),
        ModelEntry(
            model_id="gemini_2_5_flash",
            display_name="Gemini 2.5 Flash",
            provider="gemini",
            family="gemini",
            transport="http",
            model_name="gemini-2.5-flash",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key_env="GEMINI_API_KEY",
            enabled=True,
            supports_vision=True,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=90.0,
            quality_tier=4,
            speed_tier=5,
            capabilities=["creative_review", "content_design", "independent_qa", "fast_utility"],
        ),
        ModelEntry(
            model_id="anthropic_claude_sonnet",
            display_name="Claude Sonnet 4",
            provider="anthropic",
            family="anthropic",
            transport="http",
            model_name="claude-sonnet-4-20250514",
            base_url="https://api.anthropic.com/v1",
            api_key_env="ANTHROPIC_API_KEY",
            enabled=True,
            supports_vision=True,
            supports_json_mode=False,
            max_output_tokens=8192,
            timeout_sec=120.0,
            quality_tier=5,
            speed_tier=3,
            capabilities=[
                "architect",
                "creative_review",
                "system_code",
                "content_design",
                "independent_qa",
            ],
        ),
        ModelEntry(
            model_id="deepseek_chat",
            display_name="DeepSeek Chat",
            provider="deepseek",
            family="deepseek",
            transport="http",
            model_name="deepseek-chat",
            base_url="https://api.deepseek.com/v1",
            api_key_env="DEEPSEEK_API_KEY",
            enabled=True,
            supports_vision=False,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=120.0,
            quality_tier=4,
            speed_tier=4,
            capabilities=[
                "architect",
                "creative_review",
                "system_code",
                "content_design",
                "fast_utility",
            ],
        ),
        ModelEntry(
            model_id="ollama_local",
            display_name="Ollama 本地模型",
            provider="ollama",
            family="ollama",
            transport="http",
            model_name="qwen2.5-coder:14b",
            base_url="http://127.0.0.1:11434/v1",
            api_key_env="",
            enabled=False,
            supports_vision=False,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=180.0,
            quality_tier=3,
            speed_tier=3,
            capabilities=[
                "creative_review",
                "system_code",
                "content_design",
                "independent_qa",
                "fast_utility",
            ],
        ),
        ModelEntry(
            model_id="lmstudio_local",
            display_name="LM Studio 本地模型",
            provider="lmstudio",
            family="lmstudio",
            transport="http",
            model_name="local-model",
            base_url="http://127.0.0.1:1234/v1",
            api_key_env="",
            enabled=False,
            supports_vision=False,
            supports_json_mode=True,
            max_output_tokens=8192,
            timeout_sec=180.0,
            quality_tier=3,
            speed_tier=3,
            capabilities=[
                "creative_review",
                "system_code",
                "content_design",
                "fast_utility",
            ],
        ),
        ModelEntry(
            model_id="cli_local_agent",
            display_name="本地 CLI 智能体",
            provider="cli",
            family="cli",
            transport="cli",
            model_name="claude",
            base_url="",
            api_key_env="",
            cli_command="claude",
            cli_args=["-p"],
            enabled=False,
            supports_vision=False,
            supports_json_mode=False,
            max_output_tokens=8192,
            timeout_sec=180.0,
            quality_tier=4,
            speed_tier=3,
            capabilities=[
                "architect",
                "creative_review",
                "system_code",
                "content_design",
                "independent_qa",
                "fast_utility",
            ],
        ),
    ]


def _default_config(config_path: str) -> ModelPoolConfig:
    return ModelPoolConfig(
        strategy="balanced_cross_family",
        cross_family_isolated=True,
        cross_family_warning="",
        image_gen_enabled=False,
        slots=SlotBindings(
            architect="anthropic_claude_sonnet",
            creative_review="gemini_2_5_flash",
            system_code="deepseek_chat",
            content_design="openai_gpt4o",
            independent_qa="gemini_2_5_pro",
            fast_utility="openai_gpt4o_mini",
            image_gen="",
        ),
        entries=_default_entries(),
        config_path=config_path,
    )


def _compute_key_present(entry: ModelEntry) -> bool:
    if entry.transport == "cli" or entry.provider == "cli":
        executable = (entry.cli_command or entry.model_name).strip()
        return bool(executable and shutil.which(executable))
    if entry.provider in LOCAL_KEYLESS_PROVIDERS:
        return True
    if entry.provider == "custom_openai" and is_loopback_url(entry.base_url) and not entry.api_key_env:
        return True
    if not entry.api_key_env:
        return False
    return bool(os.environ.get(entry.api_key_env, "").strip())


class ModelPoolManager:
    """Multi-vendor dynamic model pool with zero-key persistence and cross-family routing."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        transport: LLMTransport | None = None,
        *,
        scan_http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._transport = transport or LLMTransport(settings)
        self._scan_http_transport = scan_http_transport
        self._lock = threading.RLock()
        # model_id -> (expires_monotonic, expires_iso, reason)
        self._cooldowns: dict[str, tuple[float, str, str]] = {}
        self._config: ModelPoolConfig = self._load_or_seed()

    def _load_or_seed(self) -> ModelPoolConfig:
        path = self._settings.model_pool_path
        if path.exists():
            # NEVER auto-probe network endpoints when config already exists.
            raw = json.loads(path.read_text(encoding="utf-8"))
            cfg = ModelPoolConfig.model_validate(raw)
            cfg.config_path = str(path)
            cfg.image_gen_enabled = False
            self._refresh_runtime_fields(cfg)
            return cfg
        cfg = _default_config(str(path))
        self._refresh_runtime_fields(cfg)
        self._persist(cfg)
        return cfg

    def _persist(self, cfg: ModelPoolConfig) -> None:
        path = self._settings.model_pool_path
        path.parent.mkdir(parents=True, exist_ok=True)
        # Strip runtime-only key_present and cooldown_until; NEVER persist raw API keys.
        data = cfg.model_dump()
        data["config_path"] = str(path)
        for item in data.get("entries", []):
            item.pop("key_present", None)
            item.pop("cooldown_until", None)
            item.pop("api_key", None)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(path)

    def _refresh_runtime_fields(self, cfg: ModelPoolConfig) -> None:
        now_mono = time.monotonic()
        expired = [mid for mid, (exp, _, _) in self._cooldowns.items() if exp <= now_mono]
        for mid in expired:
            self._cooldowns.pop(mid, None)

        for entry in cfg.entries:
            entry.key_present = _compute_key_present(entry)
            cd = self._cooldowns.get(entry.model_id)
            entry.cooldown_until = cd[1] if cd else ""

        self._recompute_isolation(cfg)

    def _entry_map(self, cfg: ModelPoolConfig) -> dict[str, ModelEntry]:
        return {e.model_id: e for e in cfg.entries}

    def _recompute_isolation(self, cfg: ModelPoolConfig) -> None:
        if cfg.strategy == "single_model":
            cfg.cross_family_isolated = False
            cfg.cross_family_warning = (
                "当前为单模型接管模式，未开启跨家族独立审校隔离；审校与生产将由同一模型承担。"
            )
            return

        emap = self._entry_map(cfg)
        qa = emap.get(cfg.slots.independent_qa)
        code = emap.get(cfg.slots.system_code)
        content = emap.get(cfg.slots.content_design)

        conflicts: list[str] = []
        if qa is not None:
            if code is not None and code.family.lower() == qa.family.lower():
                conflicts.append(f"程序系统（{code.display_name}）")
            if content is not None and content.family.lower() == qa.family.lower():
                conflicts.append(f"内容美术（{content.display_name}）")

        if conflicts:
            cfg.cross_family_isolated = False
            joined = "、".join(conflicts)
            cfg.cross_family_warning = (
                f"未开启跨家族独立审校隔离：独立审校（{qa.display_name if qa else ''}）"
                f"与{joined}共享同一模型家族（{qa.family if qa else ''}）。"
            )
        else:
            cfg.cross_family_isolated = True
            cfg.cross_family_warning = ""

    def get_config(self) -> ModelPoolConfig:
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            self._refresh_runtime_fields(cfg)
            return cfg

    def update_pool(self, req: ModelPoolUpdateRequest) -> ModelPoolConfig:
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            if req.entries is not None:
                normalized: list[ModelEntry] = []
                old_map = self._entry_map(cfg)
                for incoming in req.entries:
                    normalized.append(self._normalize_entry(incoming, old_map.get(incoming.model_id)))
                cfg.entries = normalized
            if req.slots is not None:
                cfg.slots = req.slots.model_copy(deep=True)
                cfg.slots.image_gen = ""
            if req.strategy is not None:
                cfg.strategy = req.strategy
            if req.custom_endpoints is not None:
                cfg.custom_endpoints = _normalize_custom_endpoints(req.custom_endpoints)
            self._refresh_runtime_fields(cfg)
            self._config = cfg
            self._persist(cfg)
            return cfg.model_copy(deep=True)

    def _normalize_entry(self, entry: ModelEntry, existing: ModelEntry | None) -> ModelEntry:
        updated = entry.model_copy(deep=True)
        default_base, default_env = PROVIDER_DEFAULTS.get(updated.provider, ("", ""))

        if updated.provider == "cli":
            updated.transport = "cli"
        elif updated.transport != "cli":
            updated.transport = "http"

        if existing is not None and existing.provider != updated.provider:
            if not updated.custom_base_url:
                updated.base_url = default_base
            if not updated.custom_api_key_env:
                updated.api_key_env = default_env
        else:
            if not updated.custom_base_url and not updated.base_url:
                updated.base_url = default_base
            if not updated.custom_api_key_env and not updated.api_key_env:
                updated.api_key_env = default_env

        if (
            updated.provider == "custom_openai"
            and is_loopback_url(updated.base_url)
            and not updated.custom_api_key_env
            and updated.api_key_env == default_env
        ):
            updated.api_key_env = ""

        if updated.provider in LOCAL_KEYLESS_PROVIDERS:
            updated.timeout_sec = max(180.0, float(updated.timeout_sec))

        updated.key_present = _compute_key_present(updated)
        return updated

    def upsert_entry(self, entry: ModelEntry) -> ModelPoolConfig:
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            idx = next((i for i, e in enumerate(cfg.entries) if e.model_id == entry.model_id), None)
            existing = cfg.entries[idx] if idx is not None else None
            normalized = self._normalize_entry(entry, existing)
            if idx is None:
                cfg.entries.append(normalized)
            else:
                cfg.entries[idx] = normalized
            self._refresh_runtime_fields(cfg)
            self._config = cfg
            self._persist(cfg)
            return cfg.model_copy(deep=True)

    def delete_entry(self, model_id: str) -> ModelDeleteResponse:
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            before = len(cfg.entries)
            cfg.entries = [e for e in cfg.entries if e.model_id != model_id]
            deleted = len(cfg.entries) < before
            self._cooldowns.pop(model_id, None)
            if deleted:
                for slot in CAPABILITY_SLOTS:
                    if getattr(cfg.slots, slot) == model_id:
                        setattr(cfg.slots, slot, "")
                self._refresh_runtime_fields(cfg)
                self._config = cfg
                self._persist(cfg)
            else:
                self._refresh_runtime_fields(cfg)
            return ModelDeleteResponse(
                deleted=deleted,
                model_id=model_id,
                pool=cfg.model_copy(deep=True),
            )

    def _pick_best_for_slot(
        self,
        entries: list[ModelEntry],
        slot: CapabilitySlot,
        strategy: RoutingStrategy,
        *,
        avoid_families: set[str] | None = None,
        avoid_model_ids: set[str] | None = None,
    ) -> ModelEntry | None:
        enabled = [e for e in entries if e.enabled]
        if not enabled:
            return None
        avoid = {f.lower() for f in (avoid_families or set()) if f}
        avoid_ids = avoid_model_ids or set()

        def score(entry: ModelEntry) -> tuple[int, int, int, int, int, int, int, int, int]:
            capable = 1 if (slot in entry.capabilities or not entry.capabilities) else 0
            ready = 1 if entry.key_present else 0
            not_failed = 1 if entry.last_probe_ok is not False else 0
            not_avoided = 1 if entry.family.lower() not in avoid else 0
            not_used = 0 if entry.model_id in avoid_ids else 1
            vision = 1 if (slot == "independent_qa" and entry.supports_vision) else 0
            is_flash_slot = slot in ("creative_review", "fast_utility")
            flash_hint = 1 if self._is_fast_flash_model(entry) else 0
            if strategy == "quality_first":
                slot_pref = 0
                primary, secondary = entry.quality_tier, entry.speed_tier
            elif strategy == "fast_budget":
                slot_pref = flash_hint
                primary, secondary = entry.speed_tier, entry.quality_tier
            elif is_flash_slot:
                # 创意发牌与轻量工具优先选用高速 Flash / 小模型以支撑并发 Roll 牌与预加载
                slot_pref = flash_hint
                primary, secondary = entry.speed_tier, entry.quality_tier
            else:
                # 主架构 / 程序 / 内容 / 独立审校优先高质主力模型，避免抢占 Flash 发牌小模型
                slot_pref = 1 - flash_hint
                primary, secondary = entry.quality_tier, entry.speed_tier
            return (ready, not_failed, capable, not_avoided, slot_pref, not_used, vision, primary, secondary)

        ranked = sorted(enabled, key=score, reverse=True)
        return ranked[0] if ranked else None

    @staticmethod
    def _is_fast_flash_model(entry: ModelEntry) -> bool:
        hay = f"{entry.model_id} {entry.model_name} {entry.display_name}".lower()
        fast_tokens = (
            "flash",
            "mini",
            "haiku",
            "lite",
            "nano",
            "fast",
            "turbo",
            "small",
            "8b",
            "7b",
            "4b",
            "3b",
            "instant",
            "spark",
        )
        return entry.speed_tier >= 4 or any(tok in hay for tok in fast_tokens)

    def list_fast_flash_models(
        self,
        slot: str = "creative_review",
        max_models: int = 6,
    ) -> list[ModelEntry]:
        """Return enabled, ready, non-cooled-down models ordered with Flash/fast small models first
        and spread across distinct families for parallel multi-model Roll-card dealing.
        """
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            self._refresh_runtime_fields(cfg)
            qa_family = ""
            if cfg.cross_family_isolated and slot != "independent_qa":
                qa_entry = next(
                    (e for e in cfg.entries if e.model_id == cfg.slots.independent_qa),
                    None,
                )
                qa_family = str(getattr(qa_entry, "family", "") or "").lower()
            candidates = [
                e
                for e in cfg.entries
                if e.enabled
                and e.key_present
                and e.last_probe_ok is not False
                and not self.is_cooled_down(e)
                and (
                    not getattr(e, "capabilities", None)
                    or slot in e.capabilities
                )
                and not (
                    qa_family
                    and str(getattr(e, "family", "") or "").lower() == qa_family
                )
            ]
            if not candidates:
                return []

            primary_id = getattr(cfg.slots, slot, "") if hasattr(cfg.slots, slot) else ""

            def rank(entry: ModelEntry) -> tuple[int, int, int, int, int]:
                flash_score = 1 if self._is_fast_flash_model(entry) else 0
                capable = 1 if (slot in entry.capabilities or not entry.capabilities) else 0
                probed_ok = 1 if entry.last_probe_ok is True else 0
                is_primary = 1 if entry.model_id == primary_id else 0
                return (flash_score, probed_ok, capable, entry.speed_tier, is_primary + entry.quality_tier)

            ranked = sorted(candidates, key=rank, reverse=True)
            flash_only = [e for e in ranked if self._is_fast_flash_model(e)]
            pool_slice = flash_only if flash_only else ranked

            # Round-robin across families first for richer multi-model creative diversity,
            # while strictly keeping Flash/fast small models ahead of heavy models.
            selected: list[ModelEntry] = []
            seen_families: set[str] = set()
            remainder: list[ModelEntry] = []
            for entry in pool_slice:
                fam = (entry.family or entry.provider or "").lower()
                if fam not in seen_families:
                    selected.append(entry)
                    seen_families.add(fam)
                else:
                    remainder.append(entry)
            selected.extend(remainder)
            return selected[: max(1, max_models)]

    def apply_strategy(self, strategy: RoutingStrategy, single_model_id: str = "") -> ModelPoolConfig:
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            self._refresh_runtime_fields(cfg)
            cfg.strategy = strategy

            if strategy == "single_model":
                emap = self._entry_map(cfg)
                target = emap.get(single_model_id) if single_model_id else None
                if target is None:
                    enabled = [e for e in cfg.entries if e.enabled]
                    if enabled:
                        target = max(
                            enabled,
                            key=lambda e: (
                                1 if e.key_present else 0,
                                1 if e.last_probe_ok is not False else 0,
                                e.quality_tier + e.speed_tier,
                            ),
                        )
                if target is None:
                    raise WorkbenchError(
                        "MODEL_UNAVAILABLE",
                        meaning="模型池中没有已启用的模型，无法切换至单模型接管模式。",
                    )
                for slot in CAPABILITY_SLOTS:
                    setattr(cfg.slots, slot, target.model_id)
                cfg.slots.image_gen = ""
            else:
                # Assign production & planning slots first, distributing across distinct
                # usable models before reusing one (old UI showed distinct recommendations
                # per role instead of binding every slot to the same first model).
                used_ids: set[str] = set()
                for slot in ("architect", "system_code", "content_design", "creative_review", "fast_utility"):
                    picked = self._pick_best_for_slot(
                        cfg.entries, slot, strategy, avoid_model_ids=used_ids
                    )
                    if picked is not None:
                        setattr(cfg.slots, slot, picked.model_id)
                        used_ids.add(picked.model_id)
                # Assign independent_qa avoiding system_code & content_design families.
                emap = self._entry_map(cfg)
                avoid: set[str] = set()
                for prod_slot in ("system_code", "content_design"):
                    prod_entry = emap.get(getattr(cfg.slots, prod_slot))
                    if prod_entry is not None:
                        avoid.add(prod_entry.family)
                qa_pick = self._pick_best_for_slot(
                    cfg.entries,
                    "independent_qa",
                    strategy,
                    avoid_families=avoid,
                    avoid_model_ids=used_ids,
                )
                if qa_pick is not None:
                    cfg.slots.independent_qa = qa_pick.model_id
                cfg.slots.image_gen = ""

            self._refresh_runtime_fields(cfg)
            self._config = cfg
            self._persist(cfg)
            return cfg.model_copy(deep=True)

    async def _probe_http_models(self, url: str) -> tuple[bool, list[str], str]:
        trust_env = not is_loopback_url(url)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(2.0),
                trust_env=trust_env,
                transport=self._scan_http_transport,
            ) as client:
                resp = await client.get(url)
            if resp.status_code != 200:
                return False, [], f"HTTP {resp.status_code}"
            payload = resp.json()
            ids: list[str] = []
            if isinstance(payload, dict):
                for m in payload.get("data") or []:
                    if isinstance(m, dict):
                        name = str(m.get("id") or "").strip()
                        if name:
                            ids.append(name)
            return True, ids, ""
        except Exception as exc:
            return False, [], str(exc) or "连接失败"

    async def scan_available(self, req: ModelScanRequest | None = None) -> ModelScanResponse:
        discovered_ids: list[str] = []
        notes: list[str] = []
        sources: list[ModelSourceStatus] = []

        allow_cli = req.allow_cli if req is not None else True
        allow_local_gateways = req.allow_local_gateways if req is not None else True

        def _add_discovered(mid: str) -> None:
            if mid and mid not in discovered_ids:
                discovered_ids.append(mid)

        # Snapshot config safely
        with self._lock:
            snapshot_entries = [e.model_copy(deep=True) for e in self._config.entries]
            saved_custom_endpoints = list(self._config.custom_endpoints)

        if req is not None and req.custom_endpoints is not None:
            custom_endpoints = _normalize_custom_endpoints(req.custom_endpoints)
        else:
            custom_endpoints = _normalize_custom_endpoints(saved_custom_endpoints)

        # 1. Check cloud env vars.
        for env_var, label in _CLOUD_ENV_SOURCES:
            present = bool(os.environ.get(env_var, "").strip())
            matched = [
                e for e in snapshot_entries
                if e.transport == "http"
                and e.provider not in LOCAL_KEYLESS_PROVIDERS
                and e.api_key_env == env_var
            ]
            if present:
                for e in matched:
                    _add_discovered(e.model_id)
                notes.append(f"检测到云端环境变量 {env_var}（{len(matched)} 个配置模型）")
            sources.append(
                ModelSourceStatus(
                    source_id=f"env:{env_var.lower()}",
                    name=label,
                    kind="cloud_env",
                    online=present,
                    endpoint=env_var,
                    model_count=len(matched) if present else 0,
                    detail="环境变量已就绪" if present else f"未设置 {env_var}",
                )
            )
        # Also detect any non-standard custom cloud env vars configured on entries.
        known_envs = {env for env, _ in _CLOUD_ENV_SOURCES}
        for entry in snapshot_entries:
            if (
                entry.transport == "http"
                and entry.provider not in LOCAL_KEYLESS_PROVIDERS
                and entry.api_key_env
                and entry.api_key_env not in known_envs
                and os.environ.get(entry.api_key_env, "").strip()
            ):
                _add_discovered(entry.model_id)
                notes.append(f"检测到自定义环境变量 {entry.api_key_env}（{entry.display_name}）")

        # 2. Probe local Ollama.
        ollama_models: list[str] = []
        if allow_local_gateways:
            ollama_online = False
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(2.0),
                    trust_env=False,
                    transport=self._scan_http_transport,
                ) as client:
                    resp = await client.get("http://127.0.0.1:11434/api/tags")
                if resp.status_code == 200:
                    ollama_online = True
                    payload = resp.json()
                    for m in payload.get("models") or []:
                        if isinstance(m, dict):
                            name = str(m.get("name") or "").strip()
                            if name:
                                ollama_models.append(name)
                    if ollama_models:
                        notes.append(f"Ollama 在线，发现 {len(ollama_models)} 个本地模型：{', '.join(ollama_models[:5])}")
                    else:
                        notes.append("Ollama 在线，但当前未拉取任何本地模型")
                    sources.append(
                        ModelSourceStatus(
                            source_id="ollama",
                            name="Ollama",
                            kind="local_http",
                            online=True,
                            endpoint="http://127.0.0.1:11434/v1",
                            model_count=len(ollama_models),
                            detail=f"发现 {len(ollama_models)} 个本地模型" if ollama_models else "在线但无已拉取模型",
                        )
                    )
                else:
                    sources.append(
                        ModelSourceStatus(
                            source_id="ollama",
                            name="Ollama",
                            kind="local_http",
                            online=False,
                            endpoint="http://127.0.0.1:11434/v1",
                            model_count=0,
                            detail=f"HTTP {resp.status_code}",
                        )
                    )
            except Exception:
                notes.append("未检测到本地 Ollama 服务（127.0.0.1:11434）")
                sources.append(
                    ModelSourceStatus(
                        source_id="ollama",
                        name="Ollama",
                        kind="local_http",
                        online=ollama_online,
                        endpoint="http://127.0.0.1:11434/v1",
                        model_count=0,
                        detail="未检测到本地服务",
                    )
                )

        # 3. Probe local LM Studio.
        lmstudio_models: list[str] = []
        if allow_local_gateways:
            ok, ids, err = await self._probe_http_models("http://127.0.0.1:1234/v1/models")
            if ok:
                lmstudio_models = ids
                if lmstudio_models:
                    notes.append(f"LM Studio 在线，发现 {len(lmstudio_models)} 个本地模型：{', '.join(lmstudio_models[:5])}")
                else:
                    notes.append("LM Studio 在线，但当前未加载任何模型")
                sources.append(
                    ModelSourceStatus(
                        source_id="lmstudio",
                        name="LM Studio",
                        kind="local_http",
                        online=True,
                        endpoint="http://127.0.0.1:1234/v1",
                        model_count=len(lmstudio_models),
                        detail=f"发现 {len(lmstudio_models)} 个本地模型" if lmstudio_models else "在线但无已加载模型",
                    )
                )
            else:
                notes.append("未检测到本地 LM Studio 服务（127.0.0.1:1234）")
                sources.append(
                    ModelSourceStatus(
                        source_id="lmstudio",
                        name="LM Studio",
                        kind="local_http",
                        online=False,
                        endpoint="http://127.0.0.1:1234/v1",
                        model_count=0,
                        detail="未检测到本地服务" if "连接" in err or "All connection" in err else err,
                    )
                )

        # 4. Probe local Magpie proxy (3425 primary, 8045 legacy) and user-configured gateways.
        gateway_discoveries: list[tuple[str, str, str, list[str]]] = []
        seen_gw: set[str] = set()
        magpie_online = False
        magpie_base_online = ""
        magpie_error = ""
        if allow_local_gateways:
            for candidate in _DEFAULT_MAGPIE_ENDPOINTS:
                magpie_base = _normalize_custom_base_url(candidate)
                seen_gw.add(magpie_base)
                ok, ids, err = await self._probe_http_models(f"{magpie_base}/models")
                if ok:
                    magpie_online = True
                    magpie_base_online = magpie_base
                    gateway_discoveries.append(("magpie", "Magpie 本地网关", magpie_base, ids))
                    if ids:
                        notes.append(
                            f"Magpie 本地网关（{magpie_base}）在线，发现 {len(ids)} 个模型：{', '.join(ids[:5])}"
                        )
                    else:
                        notes.append(f"Magpie 本地网关（{magpie_base}）在线，但未返回模型列表")
                    sources.append(
                        ModelSourceStatus(
                            source_id="gateway:magpie",
                            name="Magpie 本地网关",
                            kind="local_http",
                            online=True,
                            endpoint=magpie_base,
                            model_count=len(ids),
                            detail=f"发现 {len(ids)} 个模型" if ids else "在线但无可用模型",
                        )
                    )
                    break
                magpie_error = err
            if not magpie_online:
                sources.append(
                    ModelSourceStatus(
                        source_id="gateway:magpie",
                        name="Magpie 本地网关",
                        kind="local_http",
                        online=False,
                        endpoint=_normalize_custom_base_url(_DEFAULT_MAGPIE_ENDPOINTS[0]),
                        model_count=0,
                        detail="未检测到本地服务（3425 / 8045）",
                    )
                )

        for idx, ep in enumerate(custom_endpoints):
            norm = _normalize_custom_base_url(ep)
            if not norm or norm in seen_gw:
                continue
            seen_gw.add(norm)
            tag = _endpoint_tag(norm)
            label = "本地网关" if is_loopback_url(norm) else f"自定义网关 #{idx + 1}"
            ok, ids, err = await self._probe_http_models(f"{norm}/models")
            if ok:
                gateway_discoveries.append((tag, label, norm, ids))
                if ids:
                    notes.append(f"{label}（{norm}）在线，发现 {len(ids)} 个模型：{', '.join(ids[:5])}")
                else:
                    notes.append(f"{label}（{norm}）在线，但未返回模型列表")
                sources.append(
                    ModelSourceStatus(
                        source_id=f"gateway:{tag}",
                        name=label,
                        kind="custom_http",
                        online=True,
                        endpoint=norm,
                        model_count=len(ids),
                        detail=f"发现 {len(ids)} 个模型" if ids else "在线但无可用模型",
                    )
                )
            else:
                notes.append(f"自定义网关不可达（{norm}）：{err}")
                sources.append(
                    ModelSourceStatus(
                        source_id=f"gateway:{tag}",
                        name=label,
                        kind="custom_http",
                        online=False,
                        endpoint=norm,
                        model_count=0,
                        detail="未检测到本地服务" if is_loopback_url(norm) else err,
                    )
                )

        # 5. Probe local CLIs individually (agy, claude, codex, gemini).
        found_clis: list[tuple[str, str]] = []
        if allow_cli:
            for exe in _COMMON_CLI_BINARIES:
                spec = _CLI_SPECS[exe]
                path = shutil.which(exe)
                if path:
                    found_clis.append((exe, path))
                    notes.append(f"检测到本地 CLI：{exe}（{path}）")
                    sources.append(
                        ModelSourceStatus(
                            source_id=f"cli:{exe}",
                            name=spec["display_name"],
                            kind="cli",
                            online=True,
                            endpoint=path,
                            model_count=1,
                            detail=f"可执行文件：{path}",
                        )
                    )
                else:
                    sources.append(
                        ModelSourceStatus(
                            source_id=f"cli:{exe}",
                            name=spec["display_name"],
                            kind="cli",
                            online=False,
                            endpoint="",
                            model_count=0,
                            detail=f"本机 PATH 未找到 {exe}",
                        )
                    )

        # Persist discoveries into model pool (ZERO keys persisted).
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            if req is not None and req.custom_endpoints is not None:
                cfg.custom_endpoints = custom_endpoints
            emap = self._entry_map(cfg)

            # Ollama
            if ollama_models:
                if "ollama_local" in emap:
                    emap["ollama_local"].model_name = ollama_models[0]
                    emap["ollama_local"].enabled = True
                    emap["ollama_local"].source_name = "Ollama 本地"
                    _add_discovered("ollama_local")
                for mname in ollama_models[:_MAX_DISCOVERED_PER_SOURCE]:
                    mid = _slugify_model_id("ollama", mname)
                    if mid in emap:
                        existing = emap[mid]
                        existing.base_url = "http://127.0.0.1:11434/v1"
                        existing.model_name = mname
                        existing.source_name = "Ollama 本地"
                    else:
                        new_entry = ModelEntry(
                            model_id=mid,
                            display_name=f"Ollama · {mname}",
                            provider="ollama",
                            family=_guess_family(mname, "ollama"),
                            transport="http",
                            model_name=mname,
                            base_url="http://127.0.0.1:11434/v1",
                            api_key_env="",
                            enabled=False,
                            supports_vision=False,
                            supports_json_mode=True,
                            max_output_tokens=8192,
                            timeout_sec=180.0,
                            quality_tier=3,
                            speed_tier=3,
                            capabilities=[
                                "creative_review",
                                "system_code",
                                "content_design",
                                "independent_qa",
                                "fast_utility",
                            ],
                            origin="discovered",
                            source_name="Ollama 本地",
                        )
                        cfg.entries.append(new_entry)
                        emap[mid] = new_entry
                    _add_discovered(mid)

            # LM Studio
            if lmstudio_models:
                if "lmstudio_local" in emap:
                    emap["lmstudio_local"].model_name = lmstudio_models[0]
                    emap["lmstudio_local"].enabled = True
                    emap["lmstudio_local"].source_name = "LM Studio 本地"
                    _add_discovered("lmstudio_local")
                for mname in lmstudio_models[:_MAX_DISCOVERED_PER_SOURCE]:
                    mid = _slugify_model_id("lmstudio", mname)
                    if mid in emap:
                        existing = emap[mid]
                        existing.base_url = "http://127.0.0.1:1234/v1"
                        existing.model_name = mname
                        existing.source_name = "LM Studio 本地"
                    else:
                        new_entry = ModelEntry(
                            model_id=mid,
                            display_name=f"LM Studio · {mname}",
                            provider="lmstudio",
                            family=_guess_family(mname, "lmstudio"),
                            transport="http",
                            model_name=mname,
                            base_url="http://127.0.0.1:1234/v1",
                            api_key_env="",
                            enabled=False,
                            supports_vision=False,
                            supports_json_mode=True,
                            max_output_tokens=8192,
                            timeout_sec=180.0,
                            quality_tier=3,
                            speed_tier=3,
                            capabilities=[
                                "creative_review",
                                "system_code",
                                "content_design",
                                "fast_utility",
                            ],
                            origin="discovered",
                            source_name="LM Studio 本地",
                        )
                        cfg.entries.append(new_entry)
                        emap[mid] = new_entry
                    _add_discovered(mid)

            # Magpie & custom OpenAI-compatible gateways
            for gw_tag, gw_label, gw_base, ids in gateway_discoveries:
                is_local = is_loopback_url(gw_base)
                source_label = "本地网关" if is_local else gw_label
                api_key_env = "" if is_local else "CUSTOM_OPENAI_API_KEY"
                auto_enable_budget = 8 if is_local else 0
                auto_enabled = 0
                for mname in ids[:_MAX_DISCOVERED_PER_SOURCE]:
                    mid = _slugify_model_id(gw_tag, mname)
                    should_enable = False
                    if mid in emap:
                        existing = emap[mid]
                        existing.base_url = gw_base
                        existing.model_name = mname
                        existing.source_name = source_label
                        existing.custom_base_url = True
                    else:
                        should_enable = auto_enabled < auto_enable_budget
                        new_entry = ModelEntry(
                            model_id=mid,
                            display_name=f"{gw_label} · {mname}"[:120],
                            provider="custom_openai",
                            family=_guess_family(mname, gw_tag),
                            transport="http",
                            model_name=mname,
                            base_url=gw_base,
                            api_key_env=api_key_env,
                            custom_base_url=True,
                            enabled=should_enable,
                            supports_vision=False,
                            supports_json_mode=True,
                            max_output_tokens=8192,
                            timeout_sec=120.0,
                            quality_tier=4,
                            speed_tier=4,
                            capabilities=[
                                "architect",
                                "creative_review",
                                "system_code",
                                "content_design",
                                "independent_qa",
                                "fast_utility",
                            ],
                            origin="discovered",
                            source_name=source_label,
                        )
                        cfg.entries.append(new_entry)
                        emap[mid] = new_entry
                        if should_enable:
                            auto_enabled += 1
                    _add_discovered(mid)

            # Individual local CLIs
            if found_clis:
                for exe, _path in found_clis:
                    spec = _CLI_SPECS[exe]
                    cid = spec["model_id"]
                    if cid in emap:
                        existing = emap[cid]
                        existing.cli_command = exe
                        existing.model_name = exe
                        existing.transport = "cli"
                        existing.provider = "cli"
                        existing.source_name = "本地 CLI"
                        existing.cli_args = list(spec["cli_args"])
                    else:
                        new_entry = ModelEntry(
                            model_id=cid,
                            display_name=spec["display_name"],
                            provider="cli",
                            family=spec["family"],
                            transport="cli",
                            model_name=exe,
                            base_url="",
                            api_key_env="",
                            cli_command=exe,
                            cli_args=list(spec["cli_args"]),
                            enabled=True,
                            supports_vision=False,
                            supports_json_mode=False,
                            max_output_tokens=8192,
                            timeout_sec=180.0,
                            quality_tier=spec["quality_tier"],
                            speed_tier=spec["speed_tier"],
                            capabilities=[
                                "architect",
                                "creative_review",
                                "system_code",
                                "content_design",
                                "independent_qa",
                                "fast_utility",
                            ],
                            origin="discovered",
                            source_name="本地 CLI",
                        )
                        cfg.entries.append(new_entry)
                        emap[cid] = new_entry
                    _add_discovered(cid)

                # Preserve backward compatibility with legacy cli_local_agent entry
                if "cli_local_agent" in emap:
                    cli_entry = emap["cli_local_agent"]
                    if not shutil.which(cli_entry.cli_command or cli_entry.model_name):
                        cli_entry.cli_command = found_clis[0][0]
                        cli_entry.model_name = found_clis[0][0]
                    _add_discovered("cli_local_agent")

            cfg.sources = sources
            cfg.last_scanned_at = _utc_now_iso()
            self._refresh_runtime_fields(cfg)
            self._config = cfg
            self._persist(cfg)
            return ModelScanResponse(
                discovered_count=len(discovered_ids),
                discovered_ids=discovered_ids,
                notes=notes,
                sources=list(sources),
                pool=cfg.model_copy(deep=True),
            )

    def _transport_supports_deep_probe(self) -> bool:
        try:
            sig = inspect.signature(self._transport.probe_entry)
            return "deep_probe" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            return False

    async def probe_models(
        self,
        model_ids: list[str] | None = None,
        *,
        disable_failed: bool = False,
        deep_probe: bool = True,
    ) -> ModelProbeResponse:
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            target_set = set(model_ids) if model_ids else None
            targets = [
                e.model_copy(deep=True)
                for e in cfg.entries
                if (target_set is None and e.enabled) or (target_set is not None and e.model_id in target_set)
            ]

        supports_deep = self._transport_supports_deep_probe()
        sem = asyncio.Semaphore(4)

        async def _probe_one(entry: ModelEntry) -> ModelProbeItem:
            async with sem:
                if supports_deep:
                    ok, latency_ms, message = await self._transport.probe_entry(entry, deep_probe=deep_probe)
                else:
                    ok, latency_ms, message = await self._transport.probe_entry(entry)
                return ModelProbeItem(
                    model_id=entry.model_id,
                    ok=ok,
                    latency_ms=latency_ms,
                    message=message,
                )

        results = list(await asyncio.gather(*(_probe_one(e) for e in targets)))
        ok_cnt = sum(1 for r in results if r.ok)
        fail_cnt = len(results) - ok_cnt
        summary = ModelProbeSummary(total=len(results), ok=ok_cnt, fail=fail_cnt)
        probed_at = _utc_now_iso()

        res_map = {r.model_id: r for r in results}
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            for entry in cfg.entries:
                r = res_map.get(entry.model_id)
                if r is not None:
                    entry.last_probe_ok = r.ok
                    entry.last_probe_latency_ms = r.latency_ms
                    entry.last_probe_error = "" if r.ok else r.message
                    entry.last_probed_at = probed_at
                    if disable_failed and not r.ok:
                        entry.enabled = False
            self._refresh_runtime_fields(cfg)
            self._config = cfg
            self._persist(cfg)
            return ModelProbeResponse(
                results=results,
                summary=summary,
                pool=cfg.model_copy(deep=True),
            )

    def get_stats(self) -> list[ModelStatItem]:
        rows = self._db.list_model_stats()
        return [ModelStatItem.model_validate(r) for r in rows]

    def get_slot_calibration(self, slot: str) -> tuple[float, float]:
        """Return (latency_factor, rework_factor) derived from db.list_model_stats()."""
        rows = [r for r in self._db.list_model_stats() if r["slot"] == slot and r["total_calls"] > 0]
        if not rows:
            return (1.0, 0.15)

        with self._lock:
            bound_id = getattr(self._config.slots, slot, "")
        bound_rows = [r for r in rows if r["model_id"] == bound_id]
        selected = bound_rows if bound_rows else rows

        total_calls = sum(int(r["total_calls"]) for r in selected)
        if total_calls <= 0:
            return (1.0, 0.15)
        weighted_latency = sum(float(r["avg_latency_sec"]) * int(r["total_calls"]) for r in selected) / total_calls
        weighted_fpr = sum(float(r["first_pass_rate"]) * int(r["total_calls"]) for r in selected) / total_calls

        baseline = SLOT_BASELINE_LATENCY_SEC.get(slot, 15.0)
        latency_factor = round(max(0.5, min(3.0, weighted_latency / baseline)), 3)
        rework_factor = round(max(0.0, min(1.5, (1.0 - weighted_fpr) * 1.25)), 3)
        return (latency_factor, rework_factor)

    def set_cooldown(self, model_id: str, seconds: float, reason: str) -> None:
        with self._lock:
            dur = max(1.0, float(seconds))
            exp_mono = time.monotonic() + dur
            exp_iso = datetime.fromtimestamp(time.time() + dur, tz=timezone.utc).isoformat()
            self._cooldowns[model_id] = (exp_mono, exp_iso, reason)

    def is_cooled_down(self, entry: ModelEntry) -> bool:
        with self._lock:
            cd = self._cooldowns.get(entry.model_id)
            if cd is None:
                return False
            if cd[0] <= time.monotonic():
                self._cooldowns.pop(entry.model_id, None)
                return False
            return True

    def resolve_slot_model(self, slot: str) -> ModelEntry | None:
        with self._lock:
            model_id = getattr(self._config.slots, slot, "")
            if not model_id:
                return None
            emap = self._entry_map(self._config)
            entry = emap.get(model_id)
            if entry is None or not entry.enabled:
                return None
            copy = entry.model_copy(deep=True)
            copy.key_present = _compute_key_present(copy)
            if self.is_cooled_down(copy):
                return None
            return copy

    def list_fallback_candidates(
        self,
        slot: str,
        exclude_ids: set[str],
        avoid_families: set[str] | None = None,
    ) -> list[ModelEntry]:
        """Return enabled non-cooled-down pool entries ordered for fallback.

        Strictly within enabled pool entries; allows HTTP <-> CLI cross-transport;
        prefers cross-family for independent_qa or when avoid_families is supplied.
        """
        with self._lock:
            emap = self._entry_map(self._config)
            effective_avoid = {f.lower() for f in (avoid_families or set()) if f}
            producer_qa_family = ""
            if (
                slot != "independent_qa"
                and getattr(self._config, "cross_family_isolated", False)
            ):
                qa_entry = emap.get(getattr(self._config.slots, "independent_qa", ""))
                producer_qa_family = str(
                    getattr(qa_entry, "family", "") or ""
                ).lower()
            if slot == "independent_qa":
                for prod_slot in ("system_code", "content_design"):
                    prod_entry = emap.get(getattr(self._config.slots, prod_slot, ""))
                    if prod_entry is not None:
                        effective_avoid.add(prod_entry.family.lower())

            candidates: list[ModelEntry] = []
            for entry in self._config.entries:
                if not entry.enabled:
                    continue
                if entry.model_id in exclude_ids:
                    continue
                if self.is_cooled_down(entry):
                    continue
                capabilities = list(getattr(entry, "capabilities", None) or [])
                if capabilities and slot not in capabilities:
                    continue
                if (
                    producer_qa_family
                    and str(getattr(entry, "family", "") or "").lower()
                    == producer_qa_family
                ):
                    continue
                copy = entry.model_copy(deep=True)
                copy.key_present = _compute_key_present(copy)
                candidates.append(copy)

        def rank(e: ModelEntry) -> tuple[int, int, int, int, int, int, int]:
            ready = 1 if e.key_present else 0
            capable = 1 if (slot in e.capabilities or not e.capabilities) else 0
            cross_family = 1 if e.family.lower() not in effective_avoid else 0
            probe_score = 2 if e.last_probe_ok is True else (1 if e.last_probe_ok is None else 0)
            vision = 1 if (slot == "independent_qa" and e.supports_vision) else 0
            return (ready, capable, cross_family, probe_score, vision, e.quality_tier, e.speed_tier)

        candidates.sort(key=rank, reverse=True)
        return candidates

    def hot_switch_slot(self, slot: str, new_model_id: str) -> ModelPoolConfig:
        if slot not in CAPABILITY_SLOTS:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                meaning=f"未知的模型能力槽位：{slot}",
            )
        with self._lock:
            cfg = self._config.model_copy(deep=True)
            emap = self._entry_map(cfg)
            target = emap.get(new_model_id)
            if target is None or not target.enabled:
                raise WorkbenchError(
                    "MODEL_UNAVAILABLE",
                    meaning=f"目标模型 {new_model_id} 不存在或未启用，无法热切。",
                )
            setattr(cfg.slots, slot, new_model_id)
            self._refresh_runtime_fields(cfg)
            self._config = cfg
            self._persist(cfg)
            return cfg.model_copy(deep=True)
