# -*- coding: utf-8 -*-
"""Export unified model-pool role claims (model-claims/v1) to JSON without secrets.

Usage:
    python tools/export_model_claims.py --settings path/to/_model_pool.json --no-discover -o claims.json
    python tools/export_model_claims.py  # stdout
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict, Optional

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHEMA_VERSION = "model-claims/v1"

_CLAIM_METADATA_FIELDS = (
    "role_id",
    "model_id",
    "model",
    "adapter",
    "provider",
    "runtime",
    "api_base",
    "api_key_env",
    "vendor",
    "source",
    "reason",
)

_ROUTING_METADATA_FIELDS = ("runtime", "api_base", "api_key_env")

VALID_STRATEGIES = ("free_diverse", "speed_first", "cli_first", "single_model")

_SECRET_EXACT_KEYS = {
    "api_key",
    "apikey",
    "secret",
    "password",
    "access_token",
    "auth_token",
    "authorization",
    "bearer",
    "token",
    "credential",
    "credentials",
}


def _is_secret_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if low in _SECRET_EXACT_KEYS:
        return True
    return low.endswith(("_api_key", "_secret", "_token", "_password"))


def _strip_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_secrets(v)
            for k, v in value.items()
            if not _is_secret_key(str(k))
        }
    if isinstance(value, list):
        return [_strip_secrets(item) for item in value]
    return value


def _sanitize_claims(raw_claims: Dict[str, Any]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for layer, role_map in (raw_claims or {}).items():
        if not isinstance(role_map, dict):
            continue
        sanitized_roles: Dict[str, Dict[str, Any]] = {}
        for role_key, meta in role_map.items():
            if not isinstance(meta, dict):
                continue
            sanitized_roles[str(role_key)] = {
                field: _strip_secrets(meta[field])
                for field in _CLAIM_METADATA_FIELDS
                if field in meta
            }
        out[str(layer)] = sanitized_roles
    return out


def _strip_route_for_ban_check(name: Any) -> str:
    """Strip routing prefixes (::, channel/, free-, auto-) for ban matching."""
    raw = str(name or "").strip().lower()
    if "::" in raw:
        raw = raw.rsplit("::", 1)[-1].strip()
    while "/" in raw:
        raw = raw.rsplit("/", 1)[-1].strip()
    while True:
        if raw.startswith("free-"):
            raw = raw[len("free-"):].strip()
        elif raw.startswith("auto-"):
            raw = raw[len("auto-"):].strip()
        else:
            break
    return raw


def _parse_enable_models_csv(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for part in str(raw).split(","):
        item = part.strip()
        if item and item not in out:
            out.append(item)
    return out


def _matches_enable_target(entry: Dict[str, Any], targets_lower: set[str]) -> bool:
    if not targets_lower:
        return False
    mid = str(entry.get("id") or "").strip().lower()
    model = str(entry.get("model") or "").strip().lower()
    model_no_auto = model
    while model_no_auto.startswith("auto/"):
        model_no_auto = model_no_auto[len("auto/"):].strip()
    candidates = {mid, model, model_no_auto}
    if "::" in mid:
        candidates.add(mid.rsplit("::", 1)[-1].strip())
    return any(c and c in targets_lower for c in candidates)


def _enrich_routing_metadata(
    raw_claims: Dict[str, Any],
    models: list[Dict[str, Any]],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Backfill non-secret routing metadata when older ModelPoolStore omits it."""
    by_id = {
        str(m.get("id") or ""): m
        for m in (models or [])
        if isinstance(m, dict) and m.get("id")
    }
    enriched: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for layer, role_map in (raw_claims or {}).items():
        if not isinstance(role_map, dict):
            continue
        layer_out: Dict[str, Dict[str, Any]] = {}
        for role_key, meta in role_map.items():
            if not isinstance(meta, dict):
                continue
            item = dict(meta)
            src = by_id.get(str(item.get("model_id") or ""))
            if src is not None and str(item.get("adapter") or "").strip().lower() != "mock":
                for field in _ROUTING_METADATA_FIELDS:
                    if field not in item and field in src:
                        item[field] = src[field]
            layer_out[str(role_key)] = item
        enriched[str(layer)] = layer_out
    return enriched


def build_model_claims_snapshot(
    settings_path: Optional[pathlib.Path] = None,
    *,
    auto_discover: bool = True,
    allow_cli: bool = False,
    allow_expensive: bool = False,
    allow_non_magpie: bool = False,
    strategy: Optional[str] = None,
    enable_models: Optional[list[str]] = None,
) -> Dict[str, Any]:
    """Build a secret-free ``model-claims/v1`` snapshot from ``ModelPoolStore``."""
    from model_library import ModelPoolStore
    from se_contracts.model_pool import BANNED_MODELS

    resolved_path: Optional[pathlib.Path] = None
    if settings_path is not None:
        resolved_path = pathlib.Path(settings_path)
        if not resolved_path.is_file():
            raise SystemExit(f"模型池配置文件不存在: {resolved_path}")

    if strategy is not None and strategy not in VALID_STRATEGIES:
        raise SystemExit(f"不支持的路由策略: {strategy}（可选: {', '.join(VALID_STRATEGIES)}）")

    store = ModelPoolStore(
        settings_path=resolved_path,
        auto_discover=False,
        allow_cli=bool(allow_cli),
        exclude_expensive=not bool(allow_expensive),
        allow_non_magpie=bool(allow_non_magpie),
    )
    if auto_discover:
        # 显式传入的 CLI 开关优先覆盖磁盘上的 discovery_filter_prefs。
        store.refresh_local_models(
            save=False,
            allow_cli=True if allow_cli else None,
            exclude_expensive=False if allow_expensive else None,
            allow_non_magpie=True if allow_non_magpie else None,
        )
    if strategy:
        store.strategy = strategy
    targets_lower = {str(x).strip().lower() for x in (enable_models or []) if str(x).strip()}
    if targets_lower:
        banned_lower = {str(b).strip().lower() for b in BANNED_MODELS}
        for entry in store.models:
            if not isinstance(entry, dict):
                continue
            if _strip_route_for_ban_check(entry.get("model")) in banned_lower:
                continue
            if _matches_enable_target(entry, targets_lower):
                entry["enabled"] = True

    raw = store.export_role_claims()
    claims_with_routing = _enrich_routing_metadata(raw.get("claims") or {}, store.models)
    return {
        "schema_version": SCHEMA_VERSION,
        "strategy": _strip_secrets(raw.get("strategy", "")),
        "single_model_id": _strip_secrets(raw.get("single_model_id", "")),
        "banned_models": list(raw.get("banned_models") or []),
        "claims": _sanitize_claims(claims_with_routing),
        "diagnostics": _strip_secrets(raw.get("diagnostics") or {}),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="导出统一模型池的三层角色认领快照 (model-claims/v1)，绝不包含明文 API key"
    )
    parser.add_argument(
        "--settings",
        type=pathlib.Path,
        default=None,
        help="ModelPoolStore 持久化 JSON 路径（如 .deliberation/_model_pool.json）",
    )
    parser.add_argument(
        "--no-discover",
        action="store_true",
        help="禁用本机网关/CLI 自动发现，仅基于持久化配置导出",
    )
    parser.add_argument(
        "--allow-cli",
        action="store_true",
        help="开启本地 CLI 探测（如 agy-cli 中的 gemini-helium-high/medium）",
    )
    parser.add_argument(
        "--allow-expensive",
        action="store_true",
        help="允许高价/多渠道模型进入池（禁用模型仍硬拦截）",
    )
    parser.add_argument(
        "--allow-non-magpie",
        action="store_true",
        help="允许非 magpie 来源进入模型池",
    )
    parser.add_argument(
        "--strategy",
        choices=list(VALID_STRATEGIES),
        default=None,
        help="可选覆盖路由策略（仅作用于本次导出，不写回配置文件）",
    )
    parser.add_argument(
        "--enable-models",
        type=str,
        default="",
        help="逗号分隔的 model 名或 id，强制在池中勾选启用（禁用模型仍跳过）",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=pathlib.Path,
        default=None,
        help="输出 JSON 文件路径（缺省打印到 stdout）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    snapshot = build_model_claims_snapshot(
        settings_path=args.settings,
        auto_discover=not args.no_discover,
        allow_cli=bool(args.allow_cli),
        allow_expensive=bool(args.allow_expensive),
        allow_non_magpie=bool(args.allow_non_magpie),
        strategy=args.strategy,
        enable_models=_parse_enable_models_csv(args.enable_models),
    )
    rendered = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
