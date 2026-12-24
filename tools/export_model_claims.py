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
    "vendor",
    "source",
    "reason",
)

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


def build_model_claims_snapshot(
    settings_path: Optional[pathlib.Path] = None,
    *,
    auto_discover: bool = True,
) -> Dict[str, Any]:
    """Build a secret-free ``model-claims/v1`` snapshot from ``ModelPoolStore``."""
    from model_library import ModelPoolStore

    resolved_path: Optional[pathlib.Path] = None
    if settings_path is not None:
        resolved_path = pathlib.Path(settings_path)
        if not resolved_path.is_file():
            raise SystemExit(f"模型池配置文件不存在: {resolved_path}")

    store = ModelPoolStore(settings_path=resolved_path, auto_discover=auto_discover)
    raw = store.export_role_claims()
    return {
        "schema_version": SCHEMA_VERSION,
        "strategy": _strip_secrets(raw.get("strategy", "")),
        "single_model_id": _strip_secrets(raw.get("single_model_id", "")),
        "banned_models": list(raw.get("banned_models") or []),
        "claims": _sanitize_claims(raw.get("claims") or {}),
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
