# -*- coding: utf-8 -*-
"""SE Godot 全链路真跑：L1 讨论 -> L2 建图/派单 -> L3 生产合流 -> 发布硬门。

在 make_exec/make_engine/ROSTER/契约/波次循环之上补 L1 驱动与 dag_architect 开启。

密钥与路径（只认环境变量，不读任何文件找密钥，不写本机绝对路径）：
- SE_API_BASE / SE_REAL_API_KEY：真实 API 网关与密钥；QA_API_KEY 缺省沿用 SE_REAL_API_KEY。
  任一缺失立即报错退出。配置里只写 api_key_env 变量名，绝不打印、不落盘密钥值。
- SE_GODOT_EXECUTABLE：Godot 4 可执行文件；缺省尝试 PATH 中的 godot4/godot，找不到明确报错。
- SE_RUN_DIR：运行现场目录，缺省为仓库根下 run_state/。
--dry-config 不读密钥、不调 API、不 import 产品代码。

模型口径：优先读取 `--model-claims` / SE_MODEL_CLAIMS_FILE 导出的统一模型认领；
未认领角色依次从 SE_MODEL_<ROLE>、SE_MODEL_DEFAULTS_FILE / SE_MODEL_DEFAULTS_JSON
覆盖与内置默认模型池（MODEL_ROLE_DEFAULTS）读取；任一角色缺配置即明确报错，绝不盲发
未配置模型。真实运行启动时先核对 `{SE_API_BASE}/models`，过期或不存在的模型在消耗
任何调用前即失败。禁令模型见 FORBIDDEN。

人工关口：全部显式自动审批并留痕（approved_by/actor/note/audit_id 写明
operator_auto_approval），不冒充人工逐项审过。Step4 熔断豁免默认不自动，
须加 --allow-step4-fuse-waiver 才继续冻结。
"""
import argparse
import json
import os
import pathlib
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from uuid import uuid4

ROOT = pathlib.Path(__file__).resolve().parents[1]      # 仓库根（tools 的上级）
RUN = pathlib.Path(os.environ.get("SE_RUN_DIR") or ROOT / "run_state")
if not RUN.is_absolute(): RUN = ROOT / RUN
ENGINE_ID = "godot4-2d"
PROJECT_ID = os.environ.get("SE_PROJECT_ID", "one-click-door-godot")
BATCH = os.environ.get("SE_BATCH_LABEL", PROJECT_ID)
#: 禁令模型：与 ``se_contracts.model_pool.BANNED_MODELS`` 保持一致；--dry-config 不 import 产品代码。
FORBIDDEN = {"qwen3.7-plus", "deepseek-v4-pro"}
AUTO = "operator_auto_approval"  # 自动审批留痕标识，不冒充 human_director 逐项审
#: 真实运行启动时由 refresh_model_catalog() 填充；dry-config/单测保持 None。
MODEL_CATALOG = None


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# ---------------------------------------------------------------- 密钥与工具链
def require_env(*names):
    """必需环境变量缺失即明确报错退出；只报告变量名，绝不打印值。"""
    missing = [name for name in names if not (os.environ.get(name) or "").strip()]
    if missing:
        raise SystemExit(
            f"缺少必需环境变量: {', '.join(missing)}。"
            "密钥只经环境变量注入（SE_API_BASE / SE_REAL_API_KEY），本脚本不从任何文件读取密钥。")


def inject_keys():
    """密钥只认环境变量：SE_API_BASE / SE_REAL_API_KEY 必填，QA_API_KEY 缺省同主密钥。"""
    require_env("SE_API_BASE", "SE_REAL_API_KEY")
    os.environ.setdefault("QA_API_KEY", os.environ["SE_REAL_API_KEY"])
    return os.environ["SE_API_BASE"].rstrip("/")


def refresh_model_catalog(api_base, env="SE_REAL_API_KEY"):
    """核对 `{api_base}/models` 并启用启动期模型存在性校验。

    网关同时返回渠道全名（如 渠道名/模型名）和可被兼容接口直接
    调用的裸名；这里收录两种形式。只用于阻止过期模型进入真实调用，不改路由。
    """
    global MODEL_CATALOG
    key = os.environ.get(env, "")
    req = urllib.request.Request(api_base.rstrip("/") + "/models",
                                 headers={"Authorization": f"Bearer {key}"})
    host = (urllib.parse.urlsplit(api_base).hostname or "").strip().lower()
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from se_llm.http_limits import read_body
        if is_loopback:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            ctx = opener.open(req, timeout=30)
        else:
            ctx = urllib.request.urlopen(req, timeout=30)
        with ctx as resp:
            payload = json.loads(read_body(resp, timeout=30).decode("utf-8"))
    except Exception as exc:
        raise SystemExit(f"无法读取模型清单 {api_base}/models: {type(exc).__name__}: {exc}")
    ids = {str(item.get("id") or "") for item in payload.get("data", []) if isinstance(item, dict)}
    ids.discard("")
    bare = {name.rsplit("/", 1)[-1] for name in ids if not name.startswith("auto/")}
    if not bare:
        raise SystemExit(f"模型清单为空或不可识别: {api_base}/models")
    MODEL_CATALOG = ids | bare
    return sorted(x for x in MODEL_CATALOG if x and "/" not in x)


def godot_executable():
    """SE_GODOT_EXECUTABLE 优先；缺省尝试 PATH 中的 godot4 / godot；找不到明确报错。"""
    configured = (os.environ.get("SE_GODOT_EXECUTABLE") or "").strip()
    if configured:
        path = pathlib.Path(configured).expanduser()
        if not path.is_file():
            raise SystemExit(f"SE_GODOT_EXECUTABLE 指向的文件不存在: {configured}")
        return str(path)
    for name in ("godot4", "godot"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit(
        "未找到 Godot 4 可执行文件：请设置 SE_GODOT_EXECUTABLE，"
        "或把 godot4/godot 放进 PATH。")


# ---------------------------------------------------------------- 模型装配
_VALID_NON_MAGPIE_API_PROVIDERS = {"openai", "deepseek", "google", "anthropic", "compatible"}
_CLI_DEFAULT_KEY_ENV = {
    "agy-cli": "GEMINI_API_KEY",
    "gemini-cli": "GEMINI_API_KEY",
    "claude-cli": "ANTHROPIC_API_KEY",
    "codex-cli": "OPENAI_API_KEY",
}
#: 默认模型池：所有角色的后备模型集中在此，可被 --model-claims / 环境变量覆盖。
#: 新部署优先用 --model-claims 注入实际可用模型；默认池仅用于本地 dry-config
#: 与未认领角色的明确回退，缺失角色会在 _default_model 处显式报错。
MODEL_ROLE_DEFAULTS = {
    # L1 讨论层
    "l1.lead_designer": "qwen4-max",
    "l1.card_pool:0": "qwen3.8-flash",
    "l1.card_pool:1": "qwen4-max",
    "l1.card_pool:2": "glm-5.4",
    "l1.feasibility_and_fusion_judge": "glm-5.4",
    "l1.reviewer:commercial_player": "qwen4-max",
    "l1.reviewer:narrative": "glm-5.4",
    "l1.reviewer:tech": "deepseek-v4.1-flash",
    "l1.reviewer:art": "kimi-k3.1-pro",
    "l1.conflict_triage": "deepseek-v4.1-flash",
    "l1.specialist:system": "qwen4-max",
    "l1.specialist:narrative": "glm-5.4",
    "l1.specialist:art": "kimi-k3.1-pro",
    "l1.specialist:audio": "deepseek-v4.1-flash",
    "l1.post_write_auditor": "glm-5.4",
    # L2 编排层
    "l2.dag_architect": "deepseek-v4.1-flash",
    "l2.dag_architect_fallback": "kimi-k3.1-pro",
    "l2.qa_verifier": "glm-5.4",
    "l2.qa_verifier_fallback": "qwen4-max",
    # L3 执行层
    "l3.reviewer:system": "deepseek-v4.1-flash",
    "l3.reviewer:narrative": "glm-5.4",
    "l3.reviewer:art": "kimi-k3.1-pro",
    "l3.reviewer:audio": "glm-5.4",
    "l3.total_qa": "glm-5.4",
    "l3.total_qa_fallback": "qwen4-max",
    "l3.producer": "qwen3.8-max",
    "l3.producer:system": "qwen3.8-max",
    "l3.producer:narrative": "qwen3.8-max",
    "l3.producer:art": "qwen3.8-max",
    "l3.producer:audio": "qwen3.8-max",
    "l3.producer_fallback:system": "kimi-k3.1-pro",
    "l3.producer_fallback:narrative": "kimi-k3.1-pro",
    "l3.producer_fallback:art": "deepseek-v4.1-flash",
    "l3.producer_fallback:audio": "kimi-k3.1-pro",
    "l3.dispatch": "qwen3.8-flash",
    "l3.merge": "kimi-k3.1-pro",
    "l3.escalation": "qwen4-max",
}
#: 兜底候选顺序：按默认池中跨家族角色的顺序去重（可用环境变量覆盖）。
_FALLBACK_ROLE_ORDER = (
    "l3.merge",
    "l3.reviewer:system",
    "l1.lead_designer",
    "l2.qa_verifier",
    "l3.producer:system",
    "l3.dispatch",
)


def _role_env_suffix(role):
    return re.sub(r"[^A-Za-z0-9]+", "_", str(role)).strip("_").upper()


def _model_default_overrides():
    """Read env/JSON overrides for MODEL_ROLE_DEFAULTS (role key -> model name)."""
    merged = {}
    raw_json = str(os.environ.get("SE_MODEL_DEFAULTS_JSON") or "").strip()
    if raw_json:
        try:
            data = json.loads(raw_json)
        except Exception as exc:
            raise SystemExit(
                f"SE_MODEL_DEFAULTS_JSON 不是合法 JSON: {type(exc).__name__}: {exc}")
        if not isinstance(data, dict):
            raise SystemExit("SE_MODEL_DEFAULTS_JSON 必须是 JSON 对象（角色键 -> 模型名）")
        merged.update({str(k): str(v) for k, v in data.items()})
    path = str(os.environ.get("SE_MODEL_DEFAULTS_FILE") or "").strip()
    if path:
        p = pathlib.Path(path).expanduser()
        if not p.is_file():
            raise SystemExit(f"SE_MODEL_DEFAULTS_FILE 指向的文件不存在: {p}")
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SystemExit(
                f"无法解析模型默认池覆盖文件 {p}: {type(exc).__name__}: {exc}")
        if not isinstance(data, dict):
            raise SystemExit(
                f"模型默认池覆盖文件必须是 JSON 对象（角色键 -> 模型名）: {p}")
        merged.update({str(k): str(v) for k, v in data.items()})
    return merged


def _resolve_default_model_name(role):
    """Look up a role's fallback model: env override -> defaults JSON -> pool."""
    env_key = "SE_MODEL_" + _role_env_suffix(role)
    raw = str(os.environ.get(env_key) or "").strip()
    if not raw:
        overrides = _model_default_overrides()
        if role in overrides:
            raw = str(overrides[role] or "").strip()
        else:
            short = role.rsplit(".", 1)[-1]
            if short in overrides:
                raw = str(overrides[short] or "").strip()
    if not raw:
        raw = str(MODEL_ROLE_DEFAULTS.get(role) or "").strip()
    if not raw:
        raise SystemExit(
            f"模型角色 '{role}' 缺少默认配置：请通过 --model-claims / "
            f"SE_MODEL_CLAIMS_FILE 提供认领，或设置环境变量 {env_key} / "
            "SE_MODEL_DEFAULTS_FILE / SE_MODEL_DEFAULTS_JSON 指定模型。")
    return _normalize_claim_model(raw)


def _default_model(role):
    """Resolve and validate a role default; raises clearly when missing/invalid."""
    return _check_model(_resolve_default_model_name(role))


def _fallback_candidates():
    out = []
    for role in _FALLBACK_ROLE_ORDER:
        try:
            name = _resolve_default_model_name(role)
        except SystemExit:
            continue
        if name and name not in out:
            out.append(name)
    return tuple(out)


# Backwards-compatible snapshot of built-in fallback candidates (before env overrides).
_FALLBACK_CANDIDATES = tuple(
    dict.fromkeys(MODEL_ROLE_DEFAULTS[r] for r in _FALLBACK_ROLE_ORDER if r in MODEL_ROLE_DEFAULTS)
)


def _bare_model_for_forbidden(name):
    """剥离路由前缀（::、channel/、free-、auto-）以执行全渠道禁用模型校验。"""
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


def _normalize_claim_model(name):
    """剥离 magpie auto/ 前缀；保留显式渠道名（如 渠道名/模型名）。"""
    raw = str(name or "").strip()
    while raw.lower().startswith("auto/"):
        raw = raw[len("auto/"):].strip()
    return raw


def _resolve_api_provider(claim):
    if not claim:
        return "compatible"
    prov = str(claim.get("provider") or "").strip().lower()
    if prov in _VALID_NON_MAGPIE_API_PROVIDERS:
        return prov
    return "compatible"


def _resolve_cli_runtime(claim):
    for val in ((claim or {}).get("runtime"), (claim or {}).get("provider")):
        text = str(val or "").strip()
        if text and text.lower() not in ("api", "cli", "mock", "compatible", "magpie"):
            return text
    return "agy-cli"


def _pick_fallback_model(preferred, *, exclude=()):
    """挑选不与主模型/验收/QA 冲突的 API fallback_model（无冲突时保留 preferred）。"""
    blocked = {str(x or "").strip().lower() for x in exclude if str(x or "").strip()}
    pref = str(preferred or "").strip()
    if pref and pref.lower() not in blocked and _bare_model_for_forbidden(pref) not in FORBIDDEN:
        if MODEL_CATALOG is None or pref in MODEL_CATALOG:
            return _check_model(pref)
    for cand in _fallback_candidates():
        if cand.lower() in blocked:
            continue
        if _bare_model_for_forbidden(cand) in FORBIDDEN:
            continue
        if MODEL_CATALOG is not None and cand not in MODEL_CATALOG:
            continue
        return _check_model(cand)
    return ""


def load_model_claims(path):
    """加载统一模型池导出的 model-claims/v1 JSON 文件（不 import 产品代码）。"""
    p = pathlib.Path(path)
    if not p.is_file():
        raise SystemExit(f"模型认领文件不存在: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"无法解析模型认领文件 {p}: {type(exc).__name__}: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("claims"), dict):
        raise SystemExit(f"模型认领文件格式无效（缺少 claims 对象）: {p}")
    return data


def _claim_entry(model_claims, layer, *keys):
    """按层与角色键读取认领字典（含 adapter/provider/runtime/model/api_base/api_key_env）。

    未认领、缺失或 adapter=='mock' 时返回 None。
    """
    if not model_claims:
        return None
    layer_map = (model_claims.get("claims") or {}).get(layer) or {}
    if not isinstance(layer_map, dict):
        return None
    for key in keys:
        entry = layer_map.get(key)
        if entry is None:
            continue
        if isinstance(entry, dict):
            adapter = str(entry.get("adapter") or "api").strip().lower()
            if adapter == "mock":
                continue
            raw_model = str(entry.get("model") or "").strip()
            if not raw_model:
                continue
            provider = str(entry.get("provider") or "").strip()
            runtime = str(entry.get("runtime") or "").strip()
            return {
                "adapter": adapter,
                "provider": provider,
                "runtime": runtime or (provider if adapter == "cli" else "api"),
                "model": _normalize_claim_model(raw_model),
                "api_base": str(entry.get("api_base") or "").strip(),
                "api_key_env": str(entry.get("api_key_env") or "").strip(),
            }
        raw_model = str(entry or "").strip()
        if not raw_model:
            continue
        return {
            "adapter": "api",
            "provider": "",
            "runtime": "api",
            "model": _normalize_claim_model(raw_model),
            "api_base": "",
            "api_key_env": "",
        }
    return None


def _claim_model(model_claims, layer, *keys, default):
    """按层与角色键读取认领模型名（自动剥离 auto/ 前缀），缺省或 mock 回退默认值。"""
    entry = _claim_entry(model_claims, layer, *keys)
    return entry["model"] if entry else default


def _check_model(name, *, is_cli=False):
    raw = str(name or "").strip()
    bare_forbidden = _bare_model_for_forbidden(raw)
    if bare_forbidden in FORBIDDEN:
        raise SystemExit(f"禁止模型: {raw}")
    if raw.lower().startswith("auto/"):
        raise SystemExit(f"magpie 模型名未换百炼名: {raw}")
    if not is_cli and MODEL_CATALOG is not None and raw not in MODEL_CATALOG:
        raise SystemExit(
            f"模型 {raw} 不在网关 /models 清单中；请用 --model-claims / "
            "SE_MODEL_CLAIMS_FILE / 默认模型池指定网关实际可用的模型，"
            "或在真实网关恢复该模型后再运行。")
    return raw


def l3_model(api_base, name, env="SE_REAL_API_KEY", strong=False):
    """L3 roster 角色（与 run_slice.py model() 同形：流式 + reasoning 控制）。"""
    return {"adapter": "api", "provider": "compatible", "model": _check_model(name),
            "api_base": api_base, "api_key_env": env, "timeout_sec": 300,
            "max_attempts": 2, "max_tokens": 32768,
            "reasoning_effort": "none", "stream": True,
            "stream_idle_timeout": 600, "reasoning_guard_sec": 600,
            "reasoning_stall_sec": 120}


def _l3_spec_from_claim(api_base, claim, default_model=None, *,
                        default_role="", env="SE_REAL_API_KEY", strong=False):
    if claim and claim.get("adapter") == "cli":
        rt = _resolve_cli_runtime(claim)
        key_env = claim.get("api_key_env") or _CLI_DEFAULT_KEY_ENV.get(rt, "GEMINI_API_KEY")
        return {
            "adapter": "cli",
            "provider": rt,
            "model": _check_model(claim["model"], is_cli=True),
            "api_base": "",
            "api_key_env": key_env,
            "timeout_sec": 300,
            "max_attempts": 2,
        }
    if claim:
        name = claim["model"]
    elif default_model:
        name = default_model
    elif default_role:
        name = _default_model(default_role)
    else:
        raise SystemExit("模型角色缺少配置：既无认领也无默认模型池角色键。")
    resolved_base = (claim.get("api_base") if claim else "") or api_base
    provider = _resolve_api_provider(claim)
    spec = l3_model(resolved_base, name, env=env, strong=strong)
    spec["provider"] = provider
    return spec


def _claims_api_models(model_claims) -> list:
    models = []
    if not isinstance(model_claims, dict):
        return models
    for layer_map in (model_claims.get("claims") or {}).values():
        if not isinstance(layer_map, dict):
            continue
        for entry in layer_map.values():
            if isinstance(entry, dict) and entry.get("adapter") == "api" and entry.get("model"):
                name = str(entry["model"]).strip()
                if name.startswith("auto/"):
                    name = name[len("auto/"):]
                if name and name not in models:
                    models.append(name)
    return models


def _pick_pool_fallback(model_claims, default_fb, *, exclude=()):
    """When --model-claims is provided, pick fallback strictly from in-pool API models."""
    if model_claims is not None:
        excluded = {str(x) for x in exclude if x}
        excluded_bare = {_bare_model_for_forbidden(x) for x in excluded}
        for cand in _claims_api_models(model_claims):
            bare = _bare_model_for_forbidden(cand)
            if cand not in excluded and bare not in excluded_bare and bare not in FORBIDDEN:
                return _check_model(cand)
        return ""
    return _pick_fallback_model(default_fb, exclude=exclude)


def build_roster(api_base, *, model_claims=None):
    """11 角色：4 执行 + 4 验收 + 分派 + 合流 + 总合流 QA + 程序/美术升级档。"""
    ec = lambda role_id: _claim_entry(  # noqa: E731
        model_claims, "execution", f"exec::{role_id}", role_id)
    reviewers = {  # 与同工种执行跨家族（模型表硬规则，ai_settings 保存时拦截同模型同提供商）
        "system": _l3_spec_from_claim(api_base, ec("reviewer:system"), default_role="l3.reviewer:system", strong=True),
        "narrative": _l3_spec_from_claim(api_base, ec("reviewer:narrative"), default_role="l3.reviewer:narrative", strong=True),
        "art": _l3_spec_from_claim(api_base, ec("reviewer:art"), default_role="l3.reviewer:art", strong=True),
        "audio": _l3_spec_from_claim(api_base, ec("reviewer:audio"), default_role="l3.reviewer:audio", strong=True),
    }
    total_qa_claim = ec("total_qa")
    total_qa_spec = _l3_spec_from_claim(
        api_base, total_qa_claim, default_role="l3.total_qa", env="QA_API_KEY", strong=True)
    if total_qa_spec["adapter"] != "cli":
        total_qa_spec["max_tokens"] = 16384
        total_qa_fb = _pick_pool_fallback(
            model_claims,
            "" if model_claims is not None else _default_model("l3.total_qa_fallback"),
            exclude=(total_qa_spec["model"],),
        )
        if total_qa_fb:
            total_qa_spec["fallback_model"] = total_qa_fb

    producers = []
    producer_specs = {}
    for disc in ("system", "narrative", "art", "audio"):
        spec = _l3_spec_from_claim(
            api_base, ec(f"producer:{disc}"), default_role=f"l3.producer:{disc}", strong=True)
        producer_specs[disc] = spec
        entry = {"id": disc, "discipline": disc, **spec}
        # CLI 槽位绝不附加不兼容的 API fallback_model；API 槽位避免与主模型/reviewer/total_qa 冲突。
        if spec["adapter"] != "cli":
            excludes = [spec["model"]]
            rev_spec = reviewers[disc]
            if rev_spec["adapter"] != "cli":
                excludes.append(rev_spec["model"])
            if total_qa_spec["adapter"] != "cli":
                excludes.append(total_qa_spec["model"])
            fb = _pick_pool_fallback(
                model_claims,
                "" if model_claims is not None else _default_model(
                    f"l3.producer_fallback:{disc}"
                ),
                exclude=excludes,
            )
            if fb:
                entry["fallback_model"] = fb
        producers.append(entry)

    escalation = {}
    for disc in ("system", "art"):
        p_spec = producer_specs[disc]
        r_spec = reviewers[disc]
        if p_spec["adapter"] == "cli":
            escalation[disc] = {"enabled": False, "rework_threshold": 2, "model": ""}
        elif model_claims is not None:
            esc_model = _pick_pool_fallback(
                model_claims, "", exclude=(p_spec["model"], r_spec["model"], total_qa_spec["model"])
            )
            escalation[disc] = {
                "enabled": bool(esc_model),
                "rework_threshold": 2,
                "model": esc_model,
            }
        else:
            escalation[disc] = {
                "enabled": True,
                "rework_threshold": 2,
                "model": _default_model("l3.escalation"),
            }

    return {
        "mode": "live",
        "producers": producers,
        "reviewers": reviewers,
        "dispatch": _l3_spec_from_claim(
            api_base, ec("dispatch"), default_role="l3.dispatch"),
        "merge": _l3_spec_from_claim(
            api_base, ec("merge"), default_role="l3.merge", strong=True),
        # QA 与生产/验收模型跨家族异构；fallback 与主模型异构。
        # fallback 只在传输失败时降级，判卷标准不变。
        "total_qa": total_qa_spec,
        "escalation": escalation,
    }


def l1_spec(api_base, name, *, claim=None):
    """L1 runtime_adapters 角色。注意 _normalize_spec 只保留
    adapter/provider/runtime/model/api_base/api_key_env/api_key(+fallback)，
    写 timeout/stream/max_tokens 会被静默丢弃，故不写。"""
    if claim and claim.get("adapter") == "cli":
        rt = _resolve_cli_runtime(claim)
        raw_prov = str(claim.get("provider") or "").strip()
        provider = (
            raw_prov
            if raw_prov and raw_prov.lower() not in ("api", "cli", "mock", "compatible", "magpie")
            else rt
        )
        key_env = claim.get("api_key_env") or _CLI_DEFAULT_KEY_ENV.get(rt, "GEMINI_API_KEY")
        return {
            "adapter": "cli",
            "provider": provider,
            "runtime": rt,
            "model": _check_model(claim["model"], is_cli=True),
            "api_base": "",
            "api_key_env": key_env,
        }
    model_name = claim["model"] if claim else name
    resolved_base = (claim.get("api_base") if claim else "") or api_base
    provider = _resolve_api_provider(claim)
    return {"adapter": "api", "provider": provider, "runtime": "api",
            "model": _check_model(model_name), "api_base": resolved_base,
            "api_key_env": "SE_REAL_API_KEY"}


def build_l1_config(api_base, *, model_claims=None):
    """deliberation_runtime.yaml 的等价装配：本机网关 adapter 全部换成兼容接口
    （provider=compatible, api_base=SE_API_BASE, 裸模型名），CLI 角色保持 cli。
    state/handoff/memory 全指向 run_state/l1，避免持久化 settings 覆盖
    （_runtime_settings.json / _model_pool.json 在 state_root 下）。"""
    def s(role_key):
        claim = _claim_entry(model_claims, "deliberation", role_key)
        default = "" if claim else _default_model(f"l1.{role_key}")
        return l1_spec(api_base, default, claim=claim)

    return {
        "state_root": str(RUN / "l1" / ".deliberation"),
        "handoff_root": str(RUN / "l1" / "handoff"),
        "memory_root": str(RUN / "l1" / ".deliberation" / "memory"),
        "angle_deck_path": str(ROOT / "data" / "angle_cards.yaml"),
        "runtime_adapters": {
            "lead_designer": s("lead_designer"),
            "card_draw_pool": [
                s("card_pool:0"),
                s("card_pool:1"),
                s("card_pool:2"),
            ],
            "feasibility_and_fusion_judge": s("feasibility_and_fusion_judge"),
            "roundtable_reviewers": {
                "commercial_player": s("reviewer:commercial_player"),
                "narrative": s("reviewer:narrative"),
                "tech": s("reviewer:tech"),
                "art": s("reviewer:art"),
            },
            "conflict_triage": s("conflict_triage"),
            "tree_fill_specialists": {
                "system": s("specialist:system"),
                "narrative": s("specialist:narrative"),
                "art": s("specialist:art"),
                "audio": s("specialist:audio"),
            },
            "post_write_auditor": s("post_write_auditor"),
        },
        "policy": {"max_skeleton_revisions": 2, "max_pile_b_rounds": 2,
                   "max_step4_patch_rounds": 2, "max_first_5min_concepts": 3,
                   "max_anchor_systems": 2},
        "safety": {"api_backoff": {"max_retries": 3, "base_sec": 2.0}},
        "test_mode": {"all_adapters_mock": False},
        # 关自动发现：否则 ModelPoolStore 扫本机网关/CLI，可能把角色带回 magpie
        "model_pool": {"auto_discover": False, "auto_discover_allow_cli": False,
                       "exclude_expensive": False, "auto_discover_allow_non_magpie": False},
    }


def build_l2_config(api_base, state_dir, ws_dir, shared, exec_state, port, *, dag_mode="api",
                    model_claims=None):
    """orchestrator_runtime.yaml 等价装配（不读 yaml，运行现场配置独立；
    fresh state_root 避开 _architect_settings.json 持久化覆盖）。
    dag_mode='api' 开 LLM 建图；'off' 则 _plan_and_compile_architecture 返回 None，
    走 dag_builder 确定性基线（HTML 真跑用的就是 off）。"""
    arch_claim = _claim_entry(
        model_claims, "orchestrator", "orch::ROLE_DAG_ARCHITECT", "ROLE_DAG_ARCHITECT")
    qa_claim = _claim_entry(
        model_claims, "orchestrator", "orch::ROLE_QA_INTEG", "ROLE_QA_INTEG")

    if arch_claim and arch_claim.get("adapter") == "cli":
        arch_rt = _resolve_cli_runtime(arch_claim)
        arch_key_env = arch_claim.get("api_key_env") or _CLI_DEFAULT_KEY_ENV.get(arch_rt, "GEMINI_API_KEY")
        dag_architect = {
            "mode": "cli" if dag_mode != "off" else "off",
            "enabled": dag_mode != "off",
            "provider": arch_rt,
            "runtime": arch_rt,
            "model": _check_model(arch_claim["model"], is_cli=True),
            "fallback_model": "",
            "api_base": "",
            "api_key_env": arch_key_env,
            "timeout_sec": 600, "max_tokens": 32768, "temperature": 0.2,
            "reasoning_effort": "none",
            "max_attempts": 1, "max_repair_rounds": 5,
            "fallback": "deterministic", "record_plan": True,
            "pilot_gate": "auto",
        }
    else:
        arch_model = _check_model(
            arch_claim["model"] if arch_claim else _default_model("l2.dag_architect"))
        arch_base = (arch_claim.get("api_base") if arch_claim else "") or api_base
        arch_provider = _resolve_api_provider(arch_claim)
        arch_fallback = _pick_pool_fallback(
            model_claims,
            "" if model_claims is not None else _default_model("l2.dag_architect_fallback"),
            exclude=(arch_model,),
        )
        dag_architect = {
            "mode": dag_mode, "enabled": dag_mode == "api",
            # 建图模型由 claims/默认池提供；max_tokens 给足 32768
            # （ARCHITECT_MAX_TOKENS_LIMIT），fallback 与 L2 QA 保持异构。
            "provider": arch_provider, "model": arch_model,
            "fallback_model": arch_fallback,
            "api_base": arch_base, "api_key_env": "SE_REAL_API_KEY",
            # 大 handoff 的架构 JSON 生成实测超过 300s；用足架构师通道允许的 600s 单次预算，
            # 避免第一次到点被掐断、第二次重跑同样内容再次超时。
            "timeout_sec": 600, "max_tokens": 32768, "temperature": 0.2,
            # 真跑实测：默认推理会把预算耗在 reasoning 而 content 为空；
            # 该网关对 none 明确支持，确保完整 handoff 的建图正文有预算。
            "reasoning_effort": "none",
            "max_attempts": 1, "max_repair_rounds": 5,
            "fallback": "deterministic", "record_plan": True,
            "pilot_gate": "auto",  # R-02 扩面闸默认开；off 是运营开关，真跑不关
        }

    if qa_claim and qa_claim.get("adapter") == "cli":
        qa_rt = _resolve_cli_runtime(qa_claim)
        qa_key_env = qa_claim.get("api_key_env") or _CLI_DEFAULT_KEY_ENV.get(qa_rt, "GEMINI_API_KEY")
        qa_verifier = {
            "mode": "cli",
            "adapter": "cli",
            "provider": qa_rt,
            "runtime": qa_rt,
            "model": _check_model(qa_claim["model"], is_cli=True),
            "fallback_model": "",
            "api_base": "",
            "api_key_env": qa_key_env,
            "timeout_sec": 180,
            "max_attempts": 3,
        }
    else:
        qa_model = _check_model(
            qa_claim["model"] if qa_claim else _default_model("l2.qa_verifier"))
        qa_base = (qa_claim.get("api_base") if qa_claim else "") or api_base
        qa_provider = _resolve_api_provider(qa_claim)
        qa_fallback = _pick_pool_fallback(
            model_claims,
            "" if model_claims is not None else _default_model("l2.qa_verifier_fallback"),
            exclude=(qa_model,),
        )
        # L2 QA（终检/合流复验）与主模型异构（流式，QA 超时上限 180 秒）；fallback 只在传输失败时降级。
        qa_verifier = {"mode": "api", "provider": qa_provider,
                       "model": qa_model, "fallback_model": qa_fallback,
                       "api_base": qa_base, "api_key_env": "QA_API_KEY", "stream": True,
                       "timeout_sec": 180, "max_attempts": 3, "max_tokens": 16384}

    return {
        "acceptance_governance": {"new_project_basis_version": "acceptance-basis/v3",
                                  "executable_xinteg_enabled": True},
        "state_root": str(state_dir), "workspace_root": str(ws_dir),
        "execution_url": f"http://127.0.0.1:{port}",
        "shared_blob_dir": str(shared),
        "delegated_git_root": str(exec_state / "total_integration"),
        # owner=execution + 委托模式：L2 不保留旧 E8 合流门，只审委托回执。
        # 必须显式写 False——默认值 True 曾让 receive 在 pending 为空时
        # 误报「旧路径已禁用」，掩盖总合流拒收（fullchain14）。
        "delegation": {"target_branch": "new-SE", "l2_keeps_e8_gate": False},
        "dag_architect": dag_architect,
        "qa_verifier": qa_verifier,
        "policy": {"max_attempts": 3, "human_spot_check": []},  # yaml 默认 ["AUD"]，真跑清空
        # 预算：首派 slice=剩余/候选数，单候选时预留顶满 cap，settle 不释放
        # （HTML 日志 reserved 涨到 cap 后 dispatch 被拒）。起步给大 cap，
        # 每波 dispatch 前再 bump 到 reserved 之上（见 bump_budget）。
        "budget": {"project_cost_cap": 100000.0, "project_call_cap": 100000,
                   "per_attempt_call_cap": 60},
        "ingest": {"auxiliary_files": "compat"},
        "test_mode": {"all_workers_mock": False},
    }


def build_exec_config(state_dir, shared, contracts=None):
    cfg = {"state_root": str(state_dir), "execution_http_bridge": True,
           "shared_blob_dir": str(shared), "integration_owner": "execution",
           "delegation": {"target_branch": "new-SE"}, "autorun_max_item_retries": 30}
    if contracts is not None:
        cfg["total_release_contracts"] = contracts
    return cfg


def assert_no_forbidden(obj, path="$"):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("model", "fallback_model") and isinstance(v, str) and v.strip():
                assert _bare_model_for_forbidden(v) not in FORBIDDEN, f"{path}.{k}={v}"
            assert_no_forbidden(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            assert_no_forbidden(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        assert obj not in FORBIDDEN and not obj.startswith("auto/"), f"{path}={obj}"


# ---------------------------------------------------------------- L1 驱动
def run_l1(api_base, *, allow_fuse_waiver=False, model_claims=None):
    """Step0->Step5 全自动驱动（人工关口显式自动审批+留痕）。返回 handoff 目录。
    顺序照 tests/test_deliberation_v2.py::_run_to_frozen_v1（mock 已验证路径）。"""
    sys.path.insert(0, str(ROOT))
    from deliberation.engine import DeliberationEngine
    from deliberation.schemas import Step0FormInput

    eng = DeliberationEngine(build_l1_config(api_base, model_claims=model_claims),
                             base_dir=ROOT, force_mock=False)
    assert not eng.is_mock_mode()
    try:
        sess = eng.get_session(PROJECT_ID)
        log("L1 resume existing session stage", sess.stage.value)
    except Exception:
        sess = None
    if sess is None:
        sess = eng.create_project(Step0FormInput(
            project_id=PROJECT_ID, project_name="一键开门 Godot",
            input_mode="form",
            seed_idea="最小 2D 游戏：玩家面对一扇石门，点击按钮推开石门即获胜；"
                      "一屏、一按钮、一句叙事文本，无失败条件、无存档。"
                      "验收接口：主场景根脚本暴露 se_state（开局 playing，推开石门后 won）"
                      "与 se_drive(action)（action=finish 时驱动真实开门逻辑使 se_state 变为 won）。",
            negatives=["禁 3D", "禁多关卡", "禁联网", "禁复杂数值系统"],
            scope_tier="micro_2d", lead_pillars=["gameplay"], ideation_mode="refine",
            # 注意：preferred_engine_plugin 只存进 boundary，step5 manifest 不带它，
            # L2 引擎靠 load_project(engine_plugin_id=...) 显式传（见 run_l2l3）。
            preferred_engine_plugin=ENGINE_ID,
        ))
    log("L1 step0/1 stage", sess.stage)

    # Step1 逐柱选卡：GREEN 主卡+副卡 -> 融合检验 -> 锁定（自动审批）
    for _ in range(8):
        if str(sess.stage) != "DeliberationStage.STEP1_CARD_PICK" and sess.stage.value != "STEP1_CARD_PICK":
            break
        ps = sess.pillar_states[sess.active_pillar_index]
        greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
        if not greens:
            sess = eng.step1_reroll(PROJECT_ID)
            continue
        combos = [[greens[0].card_id] + ([greens[1].card_id] if len(greens) > 1 else []),
                  [greens[0].card_id]] + [[c.card_id] for c in greens[1:3]]
        for combo in combos:
            sess, res = eng.step1_check_fusion(
                PROJECT_ID, main_card_id=combo[0], sub_card_ids=combo[1:])
            if res.overall != "INCOMPATIBLE":
                break
        else:
            raise RuntimeError("Step1 所有 GREEN 组合 INCOMPATIBLE，需人工选卡")
        sess = eng.step1_confirm_pillar(PROJECT_ID)
        log("L1 pillar locked, stage", sess.stage.value)

    # Step2 起草可能遇到模型空响应/传输抖动（step1_confirm_pillar 已把失败
    # 记进会话而不清 Step1 锁柱）；若未产出骨架则沿用引擎的草稿重试入口，
    # 不清空已锁维度，也不让后续合稿反复报 NO_SKELETON。
    for _draft_try in range(3):
        if sess.step2.current_skeleton is not None:
            break
        log("L1 step2 draft retry", _draft_try, "last_error", str(sess.step2.last_error)[:160])
        try:
            sess = eng.step2_retry_draft(PROJECT_ID)
        except Exception as e:
            log("L1 step2 draft retry failed", _draft_try, str(e)[:160])
            if _draft_try == 2:
                raise

    # 圆桌评审失败者单独重试（IncompleteRead 等传输失败不拖死全链）
    for _try in range(4):
        failed = list(getattr(sess.step2, "failed_reviewers", []) or [])
        if not failed:
            break
        for role in failed:
            log("L1 step2 retry reviewer", role, "try", _try)
            sess = eng.step2_retry_reviewer(PROJECT_ID, reviewer_role=role)
    # Step2 堆 A 全采纳、堆 B 折中（等人工 A/B 时自动选 A），全部留痕于事件流
    decided = {d.proposal_id for d in sess.step2.pile_a_decisions}
    for p in list(sess.step2.pile_a_proposals):
        if p.proposal_id in decided:
            continue
        sess = eng.step2_decide_pile_a(PROJECT_ID, proposal_id=p.proposal_id, action="ACCEPT",
                                       lead_note=f"{AUTO}: 堆A自动采纳")
    for c in list(sess.step2.pile_b_conflicts):
        if c.status == "RESOLVED":
            continue
        sess = eng.step2_resolve_pile_b(PROJECT_ID, conflict_id=c.conflict_id,
                                        preferred_exit="COMPROMISE_THIRD_WAY")
        cur = next(x for x in sess.step2.pile_b_conflicts if x.conflict_id == c.conflict_id)
        if cur.status == "AWAITING_HUMAN_AB":
            sess = eng.step2_resolve_pile_b(PROJECT_ID, conflict_id=c.conflict_id,
                                            human_choice="A")
    for _round in range(0 if sess.step2.frozen_skeleton is not None else 25):
        for _mt in range(3):
            try:
                sess = eng.step2_merge_and_verify(PROJECT_ID); break
            except Exception as e:
                log("L1 step2 merge retry", _mt, str(e)[:160])
                if _mt == 2: raise
        log("L1 step2 merge round", _round, "stage", sess.stage.value)
        if sess.stage.value == "STEP2_FROZEN":
            break
        # 修订上限触发人类 A/B 逃生阀：自动选 A（裁剪争议保红线）并留痕，再合稿
        waiting = [c for c in sess.step2.pile_b_conflicts if c.status == "AWAITING_HUMAN_AB"]
        if not waiting:
            continue
        for c in waiting:
            sess = eng.step2_resolve_pile_b(PROJECT_ID, conflict_id=c.conflict_id,
                                            human_choice="A")
            log("L1 step2 human AB auto A", c.conflict_id)
    if sess.stage.value not in ("STEP2_FROZEN", "STEP5_AWAITING_SIGNOFF"):
        assert sess.stage.value == "STEP2_FROZEN", sess.stage

    if not sess.step3.system_fills:
        sess = eng.step3_run_tree_fill(PROJECT_ID)
    sess, report = eng.step4_run_audit(PROJECT_ID)
    log("L1 step4 passed", report.passed, "fuse", report.fuse_tripped_for_human,
        "issues", len(report.issues))
    for _ in range(4):
        if report.passed:
            break
        sess, report = eng.step4_auto_fix(PROJECT_ID)
        log("L1 step4 auto_fix passed", report.passed, "fuse", report.fuse_tripped_for_human)
    if not report.passed:
        if not (report.fuse_tripped_for_human and allow_fuse_waiver):
            raise RuntimeError("Step4 未通过且未授权熔断豁免，停在 L1（不冻结）")
        log("L1 step4 熔断豁免已显式授权，继续冻结")

    sess, out_dir, sha = eng.step5_freeze_handoff(
        PROJECT_ID, approved_by=AUTO,
        note=f"{AUTO}: 全链路真跑自动审批 Step1选卡/Step2堆AB/Step5冻结，未经人工逐项审"
             + (" [WAIVE_STEP4_SYMBOLS]" if allow_fuse_waiver and not report.passed else ""))
    log("L1 handoff frozen", out_dir, sha[:16])
    return pathlib.Path(out_dir)


# ---------------------------------------------------------------- L2/L3
def make_exec(state_dir, shared, contracts=None):
    from execution_plane.server import StandaloneExecutionRuntime, ExecutionHTTPServer
    rt = StandaloneExecutionRuntime(build_exec_config(state_dir, shared, contracts),
                                    base_dir=ROOT, force_mock=False)
    srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return rt, srv


def make_engine(api_base, base, port, *, dag_mode="api", model_claims=None):
    from orchestrator.engine import OrchestratorEngine
    return OrchestratorEngine(
        build_l2_config(api_base, base / "orch", base / "ws", base / "shared",
                        base / "exec", port, dag_mode=dag_mode, model_claims=model_claims),
        base_dir=ROOT, force_mock=False, integration_owner="execution")


def enable_godot_plugin():
    """外部插件默认停用；resolve(显式id) 不看 enabled，但 get() 看。
    显式启用并留痕（写 ROOT/.studio_engine_plugins.json）。"""
    sys.path.insert(0, str(ROOT))
    from engine_plugins.registry import get_engine_plugin_registry
    reg = get_engine_plugin_registry(ROOT)
    snap = reg.set_enabled(ENGINE_ID, True)
    log("engine plugin enabled", ENGINE_ID,
        [p["plugin_id"] for p in snap.get("plugins", []) if p.get("enabled")])


def bump_budget(engine, pid):
    """预算预留不释放的已验证 workaround：每波 dispatch 前把 cap 抬到
    reserved+余量，operator 动作写日志（HTML resume 同法）。"""
    sess = engine.get_session(pid)
    b = sess.budget
    b.cost_cap = max(b.cost_cap, b.cost_reserved + b.cost_used + 500.0)
    b.calls_cap = max(b.calls_cap, b.calls_reserved + b.calls_used + 5000)
    engine.store.save_session(sess)
    log("budget cap bumped (operator)", b.cost_cap, b.calls_cap,
        "reserved", b.cost_reserved, b.calls_reserved)


def _check_published_seams(published):
    basis = (published.get("acceptance") or {}).get("acceptance_basis") or {}
    fields = {key: bool(basis.get(key)) for key in
              ("seam_contract", "seam_checkpoints", "trusted_seam_runner_digests")}
    checkpoints = basis.get("seam_checkpoints") or []
    pairs = [(cp.get("checkpoint_id"), cp.get("trigger_groups"))
             for cp in checkpoints if isinstance(cp, dict)]
    log("basis seam", fields, "checkpoint_id / trigger_groups", pairs)
    if (not all(fields.values()) or len(pairs) != len(checkpoints)
            or any(not cid or not groups for cid, groups in pairs)
            or published.get("seam_checkpoints") != checkpoints):
        raise RuntimeError("STOP: 发布计划接缝缺失或与冻结依据不一致，请核对 v3、XINTEG 与 G2 冻结结果")


def plan_and_contract(api_base, handoff, base, *, dag_mode="api",
                      allow_arch_fallback=False, model_claims=None):
    """第一遍：exec 无契约 + engine dag 开，load+G1 后读 published plan 定契约。
    与 HTML 的 phase0(mock, dag off) 不同：LLM 建图结果不可预知，契约必须
    在真 plan 出来之后定；第二遍同 state 目录 RESUME 重启带契约的 exec，
    plan_sha 不变才继续（load_mode=RESUME 不重建图）。"""
    from se_contracts.hashing import stable_json_sha256
    shared = base / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    exec_rt, srv = make_exec(base / "exec", shared)
    try:
        engine = make_engine(api_base, base, srv.server_port, dag_mode=dag_mode,
                             model_claims=model_claims)
        session, mode = engine.load_project(handoff, engine_plugin_id=ENGINE_ID)
        pid, spec = session.project_id, session.spec_version
        tp = session.tech_profile
        log("L2 load", mode, pid, spec, "engine", tp.engine_plugin_id,
            "source", tp.engine_selection_source)
        assert tp.engine_plugin_id == ENGINE_ID
        arch = engine.get_architecture(pid) or {}
        meta = (arch.get("meta") or {}) if isinstance(arch, dict) else {}
        log("L2 arch source", meta.get("source"), "model", meta.get("model"),
            "fallback_reason", str(meta.get("fallback_reason"))[:300])
        if dag_mode == "api" and meta.get("source") == "deterministic_fallback" \
                and not allow_arch_fallback:
            raise RuntimeError("LLM 建图失败回退确定性基线，未授权继续（--allow-arch-fallback）")
        try:
            engine.apply_gate_decision(pid, "G1", {
                "action": "confirm", "actor": AUTO,
                "note": f"{AUTO}: G1 技术档案自动确认 engine={ENGINE_ID}",
                "tech_profile": tp.model_dump(mode="json")})
        except Exception as e:  # RESUME 时已 RUNNING，G1 不可重做
            log("G1 skip (resume)", str(e)[:200])
        # 场景冻结批准（新批次首派前 / 旧批次迁移）：dispatch 返回提案后
        # 运营自动批准并留痕；迁移时 L2 同步 ADOPT_PLAN_MIGRATION 给 L3。
        # 冻结场景引用契约外输入（旧派生 ID）时重新著写并纠正迁移批准
        from se_contracts.release_plan import approved_scenario_files as _asf0
        from se_contracts.hashing import stable_json_sha256 as _sha0
        _sess0 = engine.get_session(pid)
        _pub00 = engine._load_e1_e8_state(_sess0)["plan"]["published_plan"]
        _files00 = _asf0(_pub00)
        _cinputs = {i.id for i in _sess0.state_events.inputs}
        _invalid = False
        if _files00:
            import yaml as _yaml
            for _f in _files00.values():
                for _sc in (_yaml.safe_load(_f["content"]) or {}).get("scenarios", []):
                    for _step in _sc.get("steps", []):
                        for _act in _step.get("actions", []):
                            if "input" in _act and _act["input"] not in _cinputs:
                                _invalid = True
                    # 期望惩罚事件却无 mode=similar：与三方约定矛盾，纠正迁移
                    if "EVT_RHYTHM_PENALTY" in ((_sc.get("expect") or {}).get("events_include") or []):
                        _modes = [_a.get("mode") for _s in _sc.get("steps", [])
                                  for _a in _s.get("actions", [])]
                        if "similar" not in _modes:
                            _invalid = True
        if _invalid:
            from se_contracts.scenario_runner import author_scenarios_for_sys
            _bundle0 = engine._get_bundle(_sess0)
            _root0 = engine.workspace_mgr.main_workspace(pid)
            for _item in _bundle0.system_requirements.stage_deliverables:
                _errs = []
                author_scenarios_for_sys(
                    _bundle0, _item, _sess0.state_events, _root0,
                    spec_version=spec, is_mock_mode=True,  # 著写模型两次超时，运营选确定性兜底（留痕）
                    qa_config=None,
                    force_revision_note="契约输入 ID 纠正：只用契约声明输入，数值按单一事实源约定",
                    error_out=_errs)
                log("re-authored scenarios", _item.req_id, "errors", _errs)
            _st00 = engine._load_e1_e8_state(engine.get_session(pid))
            _new_files = engine._scenario_approval_files(
                engine.get_session(pid), _bundle0, _st00["plan"]["groups"])
            engine.apply_gate_decision(pid, "G2", {
                "action": "approve_scenarios", "actor": AUTO,
                "note": f"{AUTO}: 冻结场景引用契约外输入，纠正迁移批准",
                "manifest_sha256": _sha0(_new_files)})
            exec_rt.poll_protocol(pid)
            log("scenarios correction migration approved")
        # 检查配置漂移主动重冻结（无候选时 dispatch 不触发漂移校验）
        from se_contracts.check_registry import build_project_check_config as _bcc
        from se_contracts.release_plan import approved_scenario_files as _asf
        from se_contracts.hashing import stable_json_sha256 as _sha2
        _sess = engine.get_session(pid)
        _st0 = engine._load_e1_e8_state(_sess)
        _pub0 = _st0["plan"]["published_plan"]
        _files0 = _asf(_pub0)
        if _files0:
            _basis0 = _pub0["acceptance"]["acceptance_basis"]
            _cur0 = _bcc(_sess, engine._get_bundle(_sess), engine.config, ROOT)
            if _cur0["config_sha256"] != _basis0["check_registry"]["check_config_sha256"] or _cur0.get("checks") != _basis0.get("deterministic_checks"):
                engine.apply_gate_decision(pid, "G2", {
                    "action": "approve_scenarios", "actor": AUTO,
                    "note": f"{AUTO}: 检查配置口径修正后重冻结场景依据",
                    "manifest_sha256": _sha2(_files0)})
                exec_rt.poll_protocol(pid)
                log("scenarios re-frozen after check-config fix (proactive)")
        for _try in range(3):
            try:
                prop = engine.dispatch_ready_groups(pid)
            except Exception as e:
                if "QA_FAILED" in str(e):
                    # QA-FINAL 前置 NO_VERDICT 置 QA_FAILED：运营
                    # resume 恢复（actor=AUTO 留痕，根因已修后续跑）。
                    log("project QA_FAILED, operator resume",
                        engine.control(pid, "resume", actor=AUTO))
                    continue
                if "ERR_ACCEPTANCE_CHECK_DRIFT" not in str(getattr(e, "code", "")) \
                        and "检查配置已变更" not in str(e):
                    raise
                # 检查配置口径修正后重冻结（场景内容不变，supersedes 续链）
                from se_contracts.release_plan import approved_scenario_files
                from se_contracts.hashing import stable_json_sha256 as _sha
                _st = engine._load_e1_e8_state(engine.get_session(pid))
                _files = approved_scenario_files(_st["plan"]["published_plan"])
                engine.apply_gate_decision(pid, "G2", {
                    "action": "approve_scenarios", "actor": AUTO,
                    "note": f"{AUTO}: 检查配置口径修正后重冻结场景依据",
                    "manifest_sha256": _sha(_files)})
                exec_rt.poll_protocol(pid)
                log("scenarios re-frozen after check-config fix")
                continue
            log("scenario approval proposal", prop.get("scenario_approval_required"),
                str(prop.get("manifest_sha256") or "")[:16],
                list((prop.get("scenario_files") or {}).keys()))
            if not prop.get("scenario_approval_required"):
                break
            if not prop.get("manifest_sha256"):
                raise RuntimeError("场景著写失败，无批准提案")
            engine.apply_gate_decision(pid, "G2", {
                "action": "approve_scenarios", "actor": AUTO,
                "note": f"{AUTO}: 运营自动批准冻结场景（旧批次迁移含 supersedes 链）",
                "manifest_sha256": prop["manifest_sha256"]})
            try:
                exec_rt.poll_protocol(pid)
            except Exception as e:
                log("poll skip (exec未加载新项目)", str(e)[:120])
            log("scenarios approved (operator auto)")
        state = engine._load_e1_e8_state(engine.get_session(pid))
        published = state["plan"]["published_plan"]
        _check_published_seams(published)
        _ap = (((published.get("acceptance") or {}).get("acceptance_basis") or {})
               .get("scenario_approval") or {})
        if _ap.get("supersedes_plan_sha256"):
            # 迁移同步重发（幂等）：批准时同步失败/进程中断后 resume 补发。
            engine._send_execution_control(
                pid, spec, action="ADOPT_PLAN_MIGRATION",
                reason="旧批次场景冻结迁移同步（resume 重发）", decided_by=AUTO,
                attachment={"published_plan": published})
            exec_rt.poll_protocol(pid)
            log("plan migration sync sent")
        pilot = state["plan"].get("pilot")
        log("published plan", published["plan_sha256"][:16],
            "groups", {g: v.get("required") for g, v in published["groups"].items()},
            "pilot", bool(pilot))
        required = sorted(g for g, v in published["groups"].items() if v.get("required"))
        optional = sorted(g for g, v in published["groups"].items() if not v.get("required"))
        integ = [g for g in required if "INTEG" in g]
        contract = {
            "project_id": pid, "spec_version": spec,
            # approval_id 按 project 稳定派生，不随 SE_BATCH_LABEL 漂移：
            # 标签一变 contract identity 就变，已合流回执会被发布门误拒
            # （2026-12-22 batch2 实证；产品侧 binding_matches 兜底旧标签）。
            "approval_id": f"godot-fullchain-release-review-{pid}",
            "plan_sha256": published["plan_sha256"],
            "required_groups": required, "optional_groups": optional,
            # Godot 入口文件（harness 骨架: game/project.godot + scenes/main.tscn + src/main.gd）
            "group_required_files": {g: ["game/project.godot", "game/scenes/main.tscn",
                                         "game/src/main.gd"] for g in integ},
            "engine": ENGINE_ID,
            "scenario_files": {}, "scenario_sha256": stable_json_sha256({}),
            "html_cases": [],
            "godot_cases": [{"id": "outcome", "steps": [
                {"id": "finish", "action": "finish",
                 "before": "playing", "after": "won", "outcome": "win"}]}],
            "godot_executable": godot_executable(),
            "browser_executable": None,
            "audit_backfill": {},
            "superseded_plan_sha256s": [],
        }
        _approval = (((published.get("acceptance") or {}).get("acceptance_basis") or {})
                     .get("scenario_approval") or {})
        if _approval.get("supersedes_plan_sha256"):
            import sqlite3 as _sq0, json as _json0
            _db0 = _sq0.connect(str(base / "exec" / "execution.sqlite3"))
            _row0 = _db0.execute("SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                                 (pid, spec)).fetchone()
            _db0.close()
            _migs = (_json0.loads(_row0[0]).get("plan_migrations") or []) if _row0 else []
            contract["superseded_plan_sha256s"] = sorted(
                {m["from_plan_sha256"] for m in _migs}
                | {_approval["supersedes_plan_sha256"]})
            # 旧组回执绑定旧契约/无冻结依据：运营显式列入 audit_backfill，
            # QA-FINAL 时按冻结场景逐组真复验重建回执（不静默沿用）。
            import sqlite3 as _sq
            _db = _sq.connect(str(base / "exec" / "execution.sqlite3"))
            contract["audit_backfill"] = {
                commit: f"{AUTO}-backfill-{gid}"
                for gid, commit in _db.execute(
                    "SELECT group_id, candidate_commit FROM total_packages "
                    "WHERE project_id=? AND spec_version=? AND status='MERGED' "
                    "AND candidate_commit IS NOT NULL", (pid, spec))}
            _db.close()
            log("migration contract superseded", contract["superseded_plan_sha256s"],
                "audit_backfill groups", len(contract["audit_backfill"]))
        (RUN / "release_contract_godot.json").write_text(
            json.dumps(contract, ensure_ascii=False, indent=2))
        return pid, spec, contract
    finally:
        srv.shutdown(); srv.server_close()
        try:
            exec_rt.close()
        except Exception:
            pass


class WaveFailures:
    def __init__(self):
        self.last = {}
        self.counts = {}

    def machine_failure(self, wave, gid, delivery):
        failure = delivery.get("total_last_machine_failure") or {}
        if (delivery.get("status") == "DELIVERED"
                and delivery.get("total_submission") != "submitted" and failure.get("code")):
            return self.record(wave, gid, failure["code"])
        return None

    def record(self, wave, gid, error):
        raw = str(error)
        code = "E8_L2_QA_MODEL_FAILED" if "E8_L2_QA_MODEL_FAILED" in raw else str(error)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,80}", code):
            code = "OTHER"
        key = (gid, code)
        previous = self.last.get(key)
        if previous == wave:
            return False
        self.last[key] = wave
        self.counts[code] = self.counts.get(code, 0) + 1
        log("wave failure", wave, gid, code)
        stop = code == "E8_L2_QA_MODEL_FAILED" and previous == wave - 1
        if stop:
            log("STOP: 连续两波 QA 无裁决，保留交付待诊断", gid)
        return stop


class StaleWaveGuard:
    """连续停滞早停守卫：连续 N 波既无新任务 APPROVED 也无新组激活时提前止损。"""

    def __init__(self, max_stale_waves: int = 3):
        self.max_stale_waves = max(0, int(max_stale_waves or 0))
        self.consecutive = 0

    def record(self, *, progressed_groups: bool, approved_before, approved_after):
        if self.max_stale_waves <= 0:
            self.consecutive = 0
            return False, 0
        before_set = set(approved_before or ())
        after_set = set(approved_after or ())
        if progressed_groups or bool(after_set - before_set):
            self.consecutive = 0
            return False, 0
        self.consecutive += 1
        return self.consecutive >= self.max_stale_waves, self.consecutive


def parse_stop_after_groups(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw]
    else:
        items = [part.strip() for part in str(raw).split(",")]
    out = []
    for gid in items:
        if gid and gid not in out:
            out.append(gid)
    return out


def canary_targets_satisfied(activated, stop_after_groups) -> bool:
    targets = parse_stop_after_groups(stop_after_groups)
    if not targets:
        return False
    active_set = set(activated or ())
    return all(gid in active_set for gid in targets)


def approved_task_ids_from_snapshot(snapshot, group_ids=None) -> set:
    groups = (snapshot or {}).get("groups") or {}
    target_gids = list(group_ids) if group_ids is not None else list(groups.keys())
    approved = set()
    for gid in target_gids:
        grp = groups.get(gid) or {}
        for tid, item in (grp.get("items") or {}).items():
            if isinstance(item, dict) and item.get("state") == "APPROVED":
                approved.add(f"{gid}/{tid}")
    return approved


def released(integration):
    qa = integration.get("qa_final") or {}
    delivery = integration.get("final_delivery") or {}
    receipt = delivery.get("release_receipt") or {}
    return (integration.get("state") == "RELEASED" and qa.get("passed") is True
            and qa.get("verification_mode") == "real" and qa.get("release_eligible") is True
            and bool(receipt.get("qa_final_sha256"))
            and all(receipt.get(k) and receipt[k] == delivery.get(k) == qa.get(k)
                    for k in ("head_commit", "head_tree"))
            and bool(delivery.get("release_tag"))
            and receipt.get("release_tag") == delivery["release_tag"])


# ---------------------------------------------------------- 返工恢复判据
# reject_total 打回后 _reopen_release_group 置 release_rework_receipt，
# 快照 mutable=False（service._snapshot: mutable 含
# not release_rework_receipt），delivery/candidate 撤销、item 回 QUEUED。
# mutable 恢复的唯一正式路径是 L2 sync 返工状态后 dispatch_ready_groups
# 重派新 E1 授权（回执校验 release_rework_id/代次/任务集）。旧脚本在
# 波次 actionable 检查之后才 dispatch，打回组全不可动时先 STOP
# mutable=False，返工生产永远发生不了（2026-12-22 batch2 QA-FINAL
# 打回联调组实证）。判据抽纯函数供定向测试。
def group_needs_rework_redispatch(grp):
    """组被 reject_total 打回、等 L2 新授权（mutable=False 的返工形态）。"""
    if not grp:
        return False
    return bool(grp.get("release_rework_receipt")
                or grp.get("authorization_blocker") == "rework_authorization_required")


def group_snapshot_actionable(grp):
    if not grp:
        return False
    if (grp.get("delivery") or {}).get("status") in (
            "MILESTONE_ACTIVE", "DELIVERED", "TECH_ACCEPTED"):
        return True
    if grp.get("candidate") or grp.get("pending_review"):
        return True
    if not grp.get("mutable"):
        return False
    items = list((grp.get("items") or {}).values())
    if items and all(it.get("state") == "APPROVED" for it in items):
        return True
    return any(it.get("state") in (
        "QUEUED", "REJECTED_BY_GOD", "SCREEN_REJECTED", "PENDING_GOD",
        "EXECUTING") for it in items)


def _feedback_texts(grp):
    texts = []
    for item in (grp.get("items") or {}).values():
        feedback = item.get("feedback")
        if isinstance(feedback, str):
            texts.append(feedback)
        elif isinstance(feedback, (list, tuple)):
            for entry in feedback:
                if isinstance(entry, str):
                    texts.append(entry)
                elif isinstance(entry, dict):
                    texts.append(str(entry.get("reason") or entry.get("detail") or ""))
    return texts


def restore_merged_blocked_reason(gid, grp, qa_rejected_groups=()):
    """--restore-merged 不得恢复的组（返回原因，None=可恢复）。

    QA-FINAL 真缺陷打回的组：已合流 MERGED 包正是撞真实入口门的缺陷版，
    restore 回旧版只会再撞同一门，必须走返工生产。同运行内以
    qa_rejected_groups 精确记账；跨重启以 item feedback 里的打回原因
    识别（QA-FINAL + finish/真实入口）。误判 collateral 组（feedback
    非 QA-FINAL 真缺陷）不在此列，仍可 restore。未重派
    （release_rework_receipt 在）时 mutable=False 本就不可 restore，
    显式点名原因、不静默跳过。
    """
    if gid in set(qa_rejected_groups or ()):
        return "本运行 QA-FINAL 已打回该组，须返工生产，不 restore 旧版"
    if group_needs_rework_redispatch(grp):
        return "等 L2 返工新授权（release_rework_receipt），先重派再判"
    for text in _feedback_texts(grp or {}):
        if "QA-FINAL" in text and any(
                needle in text for needle in ("finish", "真实入口", "real_entry")):
            return "feedback 为 QA-FINAL 真实入口打回，须返工生产，不 restore 旧版"
    return None


def run_l2l3(api_base, handoff, *, dag_mode="api", allow_arch_fallback=False, max_waves=24,
             restore_merged=False, max_stale_waves=3, allow_operator_reopen=False,
             stop_after_groups=(), model_claims=None):
    base = RUN / "real"
    pid, spec, contract = plan_and_contract(
        api_base, handoff, base, dag_mode=dag_mode,
        allow_arch_fallback=allow_arch_fallback, model_claims=model_claims)

    # 第二遍：同 state 重启，exec 带发布契约，engine RESUME 校验 plan 不变
    shared = base / "shared"
    failures = WaveFailures()
    stale_guard = StaleWaveGuard(max_stale_waves=max_stale_waves)
    canary_targets = parse_stop_after_groups(stop_after_groups)
    waves_used = 0
    exec_rt, srv = make_exec(base / "exec", shared, contracts=[contract])
    try:
        engine = make_engine(api_base, base, srv.server_port, dag_mode=dag_mode,
                             model_claims=model_claims)
        session, mode = engine.load_project(handoff, engine_plugin_id=ENGINE_ID)
        assert session.project_id == pid
        state = engine._load_e1_e8_state(engine.get_session(pid))
        real_sha = state["plan"]["published_plan"]["plan_sha256"]
        log("resume load", mode, "plan match", real_sha == contract["plan_sha256"])
        if real_sha != contract["plan_sha256"]:
            log("STOP: plan 摘要与契约不一致，发布契约失效")
            return 3
        exec_rt.load_handoff(handoff, engine_plugin_id=ENGINE_ID,
                             selection_source="l3_handoff_explicit")
        cur = exec_rt.ai_settings(pid)
        exec_rt.ai_settings(pid, {"revision": cur["revision"],
            "roster": build_roster(api_base, model_claims=model_claims),
            "force": True, "actor": AUTO,
            "reason": f"{AUTO}: 批次 {BATCH} 运营强制装配本轮 roster（审计留痕）"})
        eff = exec_rt.ai_settings(pid)
        log("roster effective_mode", eff.get("effective_mode"))
        assert eff.get("effective_mode") == "live"

        operator_reopens = {}
        qa_rejected_groups = set()  # 本运行 QA-FINAL 打回组：禁 restore 旧版
        def operator_reopen_parked(gid):
            """收敛硬闸/NO_VERDICT 挂起的运营裁决解挂（approval_mode=operator）。

            默认关闭（allow_operator_reopen=False），仅显式传 --allow-operator-reopen 时解挂；
            每任务每脚本运行最多解挂 2 次，防无限重开烧轮次。"""
            if not allow_operator_reopen:
                return False
            snap = exec_rt.get_snapshot(pid)
            grp = ((snap.get("groups") or {}).get(gid) or {})
            reopened = False
            for tid, item in (grp.get("items") or {}).items():
                block = item.get("blocking") or {}
                if item.get("state") != "WAITING_DISPOSITION" or \
                        block.get("kind") not in ("convergence_gate", "no_verdict", None):
                    continue
                if operator_reopens.get(tid, 0) >= 2:
                    log(gid, tid, "operator reopen 上限已达，保持挂起")
                    continue
                snap = exec_rt.get_snapshot(pid); grp = snap["groups"][gid]
                res = exec_rt.apply_command(pid, "retryround", {
                    "command_id": str(uuid4()), "spec_version": spec,
                    "group_id": gid,
                    "authorization_id": grp["manifest"]["authorization_id"],
                    "task_id": tid, "expected_revision": grp["state_revision"],
                    "block_id": block.get("block_id"),
                    "reason": (f"{AUTO}: 检查器口径已修复（Godot TECH package.json/"
                               "SYS 契约口径）后运营裁决解挂，验收标准不变"),
                    "approval_mode": "operator",
                    "approval_source": f"boss_authorized_limited_attempts_{BATCH}"})
                operator_reopens[tid] = operator_reopens.get(tid, 0) + 1
                log(gid, tid, "operator retryround 解挂", operator_reopens[tid], str(res)[:200])
                reopened = True
            return reopened


        # ---- 2026-12-21 reject_total 全组停滞恢复助手 ----
        # mutable = 基线匹配 且 前置组已生效(active) 且 未冻结；reject 后
        # 全部 delivery 撤销 => active 为空 => 下游全 mutable=False，
        # rebind 也被「等待前置生效」拦。恢复顺序只能 TECH 先行逐组解锁。
        def snap_group(gid):
            return ((exec_rt.get_snapshot(pid).get("groups") or {}).get(gid) or {})

        def try_rebind(gid):
            """所有 baseline 不匹配组走正式 rebind（含联调、不看 delivery）。

            产品护栏自行拒绝不合规情形（已交付/待裁决/前置未生效）；
            被拒只记 defer，待上游生效后在波次内重试，不空转 autorun。
            """
            grp = snap_group(gid)
            if not grp or grp.get("baseline_matches"):
                return False
            try:
                res = exec_rt.apply_command(pid, "rebind_baseline", {
                    "command_id": str(uuid4()), "spec_version": spec, "group_id": gid,
                    "authorization_id": grp["manifest"]["authorization_id"],
                    "expected_revision": grp["state_revision"], "confirm_rebind": True,
                    "old_baseline": grp.get("baseline"),
                    "new_baseline": grp.get("current_baseline"),
                    "reason": f"{AUTO}: 基线过期，运营确认重绑（reject_total 恢复）"})
                log(gid, "operator rebind_baseline", str(res)[:200])
                return True
            except Exception as e:
                log(gid, "rebind defer", str(e)[:300])
                return False

        restore_attempted = set()
        def restore_merged_group(gid):
            """--restore-merged：把已合流包的源版本经正式 restore 通道恢复。

            仅运营显式开启时启用（误判打回的 collateral 组恢复）；源版本
            取 total_packages 中该组最新 MERGED 包的 artifact version
            （只读查库，不改 DB）。restore 重跑确定性检查、携带源
            AI.REVIEW，之后 candidate/deliver/receive 作为改版包重新
            过总合流 L2 QA，不降标准。每组每运行只尝试一次。
            """
            if not restore_merged or gid in restore_attempted:
                return False
            grp = snap_group(gid)
            blocked = restore_merged_blocked_reason(gid, grp, qa_rejected_groups)
            if blocked:
                # QA-FINAL 真缺陷打回组已合流包正是缺陷版，restore 只会
                # 再撞同一真实入口门；走返工生产（波前恢复派发重开）。
                # 仅等授权（receipt）不算已尝试：重派后 collateral 组
                # 仍可 restore，不能在此标 attempted 堵死恢复路径。
                log(gid, "restore-merged blocked:", blocked)
                if not group_needs_rework_redispatch(grp):
                    restore_attempted.add(gid)
                return False
            if (not grp or not grp.get("mutable") or grp.get("delivery")
                    or grp.get("candidate") or grp.get("pending_review")):
                return False
            import sqlite3 as _sqlite3
            db = _sqlite3.connect(
                f"file:{base / 'exec' / 'execution.sqlite3'}?mode=ro", uri=True)
            try:
                row = db.execute(
                    "SELECT payload FROM total_packages WHERE project_id=? "
                    "AND spec_version=? AND group_id=? AND status='MERGED' "
                    "ORDER BY updated_at DESC LIMIT 1", (pid, spec, gid)).fetchone()
            finally:
                db.close()
            if not row:
                log(gid, "restore-merged skip: 无 MERGED 包")
                restore_attempted.add(gid)
                return False
            artifacts = (json.loads(row[0]).get("artifacts") or {})
            restored = False
            for tid, item in (grp.get("items") or {}).items():
                if item.get("state") not in ("QUEUED", "REJECTED_BY_GOD"):
                    continue
                source_version = (artifacts.get(tid) or {}).get("version")
                if not isinstance(source_version, int):
                    log(gid, tid, "restore-merged skip: MERGED 包无源版本")
                    continue
                grp = snap_group(gid)
                try:
                    res = exec_rt.apply_command(pid, "restore_version", {
                        "command_id": str(uuid4()), "spec_version": spec,
                        "group_id": gid,
                        "authorization_id": grp["manifest"]["authorization_id"],
                        "task_id": tid, "expected_revision": grp["state_revision"],
                        "source_version": source_version,
                        "actor": AUTO, "audit_id": f"godot-restore-merged-{gid}",
                        "reason": (f"{AUTO}: reject_total 误判打回恢复，"
                                   f"回退已合流源版本 v{source_version} 重新过合流复验")})
                    log(gid, tid, "restore_version", source_version, str(res)[:200])
                    restored = True
                except Exception as e:
                    log(gid, tid, "restore_version error", str(e)[:300])
            restore_attempted.add(gid)
            return restored

        def group_actionable(gid):
            return group_snapshot_actionable(snap_group(gid))

        def dispatch_ready():
            """sync 返工状态后派发（QA_FAILED 运营 resume 同波次内口径）。"""
            engine.sync_execution(pid)  # 同步 L3 返工状态，允许重派
            try:
                disp = engine.dispatch_ready_groups(pid)
            except Exception as exc:
                if "QA_FAILED" not in str(exc):
                    raise
                log("project QA_FAILED, operator resume", engine.control(
                    pid, "resume", actor=AUTO))
                disp = engine.dispatch_ready_groups(pid)
            exec_rt.poll_protocol(pid)
            return disp

        def recover_dispatch(pending):
            """波前恢复派发：打回待重派/未派发组先派发再判可动。

            reject_total 后组 mutable=False（release_rework_receipt 等
            L2 新授权），不先 dispatch 就判 actionable 会 STOP
            mutable=False、返工永不发生。只在确有待重派/未派发组时
            派发，不给真挂起（WAITING_DISPOSITION 等）空转烧调用。
            """
            need = [g for g in pending
                    if not snap_group(g)
                    or group_needs_rework_redispatch(snap_group(g))]
            if not need:
                return False
            log("recover dispatch (rework/undispatched)", need)
            disp = dispatch_ready()
            log("recover dispatched", disp.get("dispatched_groups"),
                "reason", str(disp.get("reason") or "")[:200])
            for gid in need:
                try_rebind(gid)
                operator_reopen_parked(gid)
            return True

        def group_order(gids):
            return sorted(gids, key=lambda g: (g == "TG-INTEG-RUNTIME", g))

        # resume：已 MILESTONE_ACTIVE 的组不再重跑 autorun/receive。
        l2_state = engine._load_e1_e8_state(engine.get_session(pid))
        activated = {g for g, v in (l2_state.get("dispatched") or {}).items()
                     if v.get("status") == "MILESTONE_ACTIVE"}
        # reject_total 打回后 L2 dispatched 摘要 status 可能仍为旧值，
        # 以执行层快照 delivery 为准剔除已撤销组。
        snap0 = exec_rt.get_snapshot(pid)
        if released(snap0.get("integration") or {}):
            log("RELEASED", snap0["integration"]["final_delivery"]["release_tag"])
            return 0
        # 已合流组 delivery 为 None（150轮误判全组待跑）；只剔除
        # reject_total 打回组（rework_scope 非空）。
        activated = {g for g in activated
                     if (((snap0.get("groups") or {}).get(g) or {}).get("delivery") or {}).get("status") == "MILESTONE_ACTIVE"
                     and not ((snap0.get("groups") or {}).get(g) or {}).get("rework_scope")}
        if activated:
            log("resume already activated", sorted(activated))
        # 前奏（不计波次）：按依赖序逐组 rebind -> 解挂 -> (restore) ->
        # autorun 清脏/收尾。mutable=False 的组绝不 autorun 空转，
        # 延到上游生效后的波次内重试（2026-12-21 波27 全组空转实证）。
        for gid in group_order(contract["required_groups"]):
            try_rebind(gid)
            _sg = snap_group(gid)
            log(gid, "pre-dirty", _sg.get("mutable"), _sg.get("baseline_matches"),
                {tid: it.get("state") for tid, it in (_sg.get("items") or {}).items()})
            operator_reopen_parked(gid)
            _sg = snap_group(gid)
            if ((_sg.get("delivery") or {}).get("status") == "MILESTONE_ACTIVE"
                    and not _sg.get("rework_scope")):
                log(gid, "pre-dirty skip: L3 MILESTONE_ACTIVE")
                exec_rt.poll_protocol(pid); engine.sync_execution(pid)
                continue
            restored = restore_merged_group(gid)
            _sg = snap_group(gid)
            if not _sg.get("mutable") and not (
                    (_sg.get("delivery") or {}).get("status") == "MILESTONE_ACTIVE"):
                log(gid, "pre-dirty skip: mutable=False，待上游生效后波次内重试",
                    "baseline_matches", _sg.get("baseline_matches"))
                continue
            try:
                out = exec_rt.autorun_group(pid, group_id=gid, approve_pending=True,
                                            allow_live=True, max_workers=1, reset_retries=True)
                log(gid, "dirty-reverify autorun", out.get("delivered"),
                    "restored", restored,
                    str(out.get("errors"))[:300], str(out.get("stopped_reason") or "")[:200])
            except Exception as e:
                log(gid, "dirty-reverify error", str(e)[:300])
            exec_rt.poll_protocol(pid); engine.sync_execution(pid)
            # 不在此标 activated：L2 回执 receive/activate 仍走波次内
            # 既有路径（delivery 已生效时只 sync/receive，不重产）。
        rejects = {}
        for outer in range(1, 5):
            for wave in range(1, max_waves + 1):
                if canary_targets_satisfied(activated, canary_targets):
                    log("CANARY PASS: 目标组全部激活完成", canary_targets, "activated", sorted(activated),
                        "waves_used", waves_used)
                    return 0
                pending = group_order(
                    g for g in contract["required_groups"] if g not in activated)
                if not pending:
                    break
                # 进波前恢复动作（不计波次）：rebind/解挂/restore 后
                # 至少一组 actionable 才进波；全组 mutable=False 时
                # 空转首波即停，保住剩余波次（2026-12-21 波27 实证）。
                for gid in pending:
                    try_rebind(gid)
                    operator_reopen_parked(gid)
                    restore_merged_group(gid)
                # 先恢复派发再判可动：新批次首派、pilot 释放未派发组、
                # QA-FINAL 打回组等 L2 新授权（mutable=False）都靠这一步
                # 重开；旧口径先判 actionable 打回后直接 STOP。
                try:
                    recover_dispatch(pending)
                except Exception as e:
                    log("recover dispatch check", str(e)[:300])
                if not any(group_actionable(g) for g in pending):
                    log("STOP: 待推进组全不可动（mutable=False/挂起），"
                        "不进波次空转", pending,
                        {g: (snap_group(g).get("mutable"),
                             snap_group(g).get("baseline_matches"),
                             {t: i.get("state") for t, i in
                              (snap_group(g).get("items") or {}).items()})
                         for g in pending})
                    return 7
                if waves_used >= max_waves:
                    log("STOP: 波次预算耗尽", waves_used, "/", max_waves)
                    return 6
                waves_used += 1
                log("wave budget", waves_used, "/", max_waves)
                bump_budget(engine, pid)
                # QA-FINAL 前置失败（NO_VERDICT）会把项目置 QA_FAILED，
                # dispatch 直接抛错整波崩溃（波78）；dispatch_ready 内
                # 运营 resume 通道恢复 RUNNING（actor=AUTO 留痕，不冒充
                # 人工逐项审；失败根因已修后才续跑，判卷标准不变）。
                disp = dispatch_ready()
                log(f"wave {wave} dispatched", disp.get("dispatched_groups"),
                    "pilot", (disp.get("pilot_gate") or {}).get("status"),
                    "reason", str(disp.get("reason") or "")[:200])
                pending = group_order(
                    g for g in contract["required_groups"] if g not in activated)
                if not pending:
                    break
                progressed = False
                wave_revision_before = sum(
                    int(snap_group(g).get("state_revision") or 0) for g in pending)
                wave_approved_before = approved_task_ids_from_snapshot(
                    exec_rt.get_snapshot(pid), pending)
                for gid in pending:
                    # pilot 闸未过时扩面组未派发，autorun 会无单可跑；切片组先行，
                    # 切片激活后下一波 dispatch 自动释放扩面组。
                    exec_rt.poll_protocol(pid)
                    _sg = ((exec_rt.get_snapshot(pid).get("groups") or {}).get(gid) or {})
                    log(gid, "pre-autorun", {k: str(_sg.get(k))[:160] for k in ("mutable","baseline_matches","current_baseline","baseline")}, {tid:{kk:it.get(kk) for kk in ("state","can_claim","autorun_retry_count")} for tid,it in (_sg.get("items") or {}).items()}, {k: str(_sg.get(k))[:160] for k in
                        ("status", "mutable", "blockers", "rework_scope", "pending_review", "delivery", "candidate") if _sg.get(k)})
                    operator_reopen_parked(gid)
                    _sg = snap_group(gid)
                    if not group_actionable(gid):
                        log(gid, "skip autorun: 不可动（mutable",
                            _sg.get("mutable"), "baseline_matches",
                            _sg.get("baseline_matches"), "）")
                        continue
                    _dirty = ((exec_rt.get_snapshot(pid).get("integration") or {})
                              .get("counts") or {}).get("dirty") or 0
                    if ((_sg.get("delivery") or {}).get("status") == "MILESTONE_ACTIVE"
                            and not _sg.get("rework_scope") and not _dirty):
                        # L3 已激活且无 DIRTY：不 autorun 空转。有 DIRTY
                        # 时必须 autorun 走 receive 复验清脏（波42-43）。
                        out = {"delivered": True, "errors": [], "stopped_reason": "",
                               "snapshot": exec_rt.get_snapshot(pid)}
                        log(gid, "skip autorun: L3 MILESTONE_ACTIVE, receive/activate only")
                    else:
                      try:
                        out = exec_rt.autorun_group(pid, group_id=gid, approve_pending=True,
                                                    allow_live=True, max_workers=1, reset_retries=True)
                      except Exception as e:
                        if failures.record(waves_used, gid, e):
                            return 8
                        rejects[gid] = rejects.get(gid, 0) + 1
                        continue
                    # autorun 的 delivered 只是「group.delivery 非空」，总合流
                    # 拒收（TECH_REJECTED）也为 True（fullchain14 根因之一）；
                    # 必须以 L3 delivery 状态 + L2 pending_deliveries 为准：
                    # 委托组只有总合流 MERGED 后执行层才发
                    # task_package_delivered，sync 后 pending 才有回执可审。
                    snap_g = ((out.get("snapshot") or {}).get("groups") or {}).get(gid) or {}
                    delivery = snap_g.get("delivery") or {}
                    if "E8_L2_QA_MODEL_FAILED" in str(out.get("errors")):
                        if failures.record(waves_used, gid, "E8_L2_QA_MODEL_FAILED"):
                            return 8
                        continue
                    log(gid, "autorun delivered", out.get("delivered"),
                        "delivery_status", delivery.get("status"),
                        "stopped_reason", str(out.get("stopped_reason") or "")[:200],
                        "errors", str(out.get("errors"))[:300])
                    exec_rt.poll_protocol(pid)
                    sync = engine.sync_execution(pid)
                    log(gid, "sync received_deliveries", sync.get("received_deliveries"),
                        "errors", str(sync.get("errors"))[:300])
                    l2_state = engine._load_e1_e8_state(engine.get_session(pid))
                    has_pending = gid in (l2_state.get("pending_deliveries") or {})
                    if delivery.get("status") == "MILESTONE_ACTIVE" and not has_pending:
                        activated.add(gid); progressed = True; continue
                    # L3 已 MILESTONE_ACTIVE 但 L2 仍有 pending 回执时必须走
                    # receive+activate 把 L2 状态推进到 MILESTONE_ACTIVE，
                    # 否则 pilot 扩面闸永远 waiting_pilot、联调组不派发
                    # （2026-12-21 第7-10波实证：7组 L3 激活、L2 全 DELIVERED）。
                    if not has_pending:
                        # 无回执可审：不调 receive（调了只会报 pending 为空）。
                        stop = failures.machine_failure(waves_used, gid, delivery)
                        if stop is not None:
                            if stop:
                                return 8
                            continue
                        failure = (delivery.get("failure")
                                   or (snap_g.get("last_total_rejection") or {}).get("failure")
                                   or {})
                        if delivery.get("status") == "TECH_REJECTED" or failure:
                            code = failure.get("code") or "TECH_REJECTED"
                            if failures.record(waves_used, gid, code):
                                return 8
                            if code == "E8_L2_QA_MODEL_FAILED":
                                continue
                            log(gid, "total merge rejected, no receipt to receive",
                                failure.get("code"), str(failure.get("detail"))[:200],
                                str(failure.get("evidence"))[:300])
                            rejects[gid] = rejects.get(gid, 0) + 1
                            pending_review = snap_g.get("pending_review") or {}
                            if pending_review:
                                # 判责置信度不足停在 ASK_GOD：正式恢复是
                                # apply_command("resolve", review_id=..., scope=...)
                                # 由上帝/运营裁定，脚本不冒充裁决、不空转波次。
                                evidence = str(pending_review.get("proposed_evidence") or failure.get("evidence") or "")
                                if (".godot/" in evidence or evidence.endswith((".import",".uid"))
                                        or evidence.startswith("game/tests/scenarios/")):
                                    # 运营自动裁决（留痕）：引擎生成件归属已修，
                                    # scope=total_merge 重打包重合流，不打回生产。
                                    snap = exec_rt.get_snapshot(pid)
                                    grp = snap["groups"][gid]
                                    res = exec_rt.apply_command(pid, "resolve", {
                                        "command_id": str(uuid4()), "spec_version": spec,
                                        "group_id": gid,
                                        "authorization_id": grp["manifest"]["authorization_id"],
                                        "expected_revision": grp["state_revision"],
                                        "candidate_id": grp["candidate"]["candidate_id"],
                                        "package_sha256": grp["candidate"]["package_sha256"],
                                        "review_id": pending_review.get("review_id"),
                                        "scope": "total_merge", "evidence": evidence,
                                        "reason": f"{AUTO}: Godot 生成件 .godot 归属已修，运营裁定重走总合流"})
                                    log(gid, "operator resolve total_merge", str(res)[:300])
                                    progressed = True
                                    continue
                                # 运营自动裁决（留痕）：QA 真实失败判 item 返工，
                                # evidence 即任务 ID 时打回该子项重做。
                                snap = exec_rt.get_snapshot(pid)
                                grp = snap["groups"][gid]
                                if evidence.startswith("代码使用了契约外标识符"):
                                    res = exec_rt.apply_command(pid, "resolve", {
                                        "command_id": str(uuid4()), "spec_version": spec,
                                        "group_id": gid,
                                        "authorization_id": grp["manifest"]["authorization_id"],
                                        "expected_revision": grp["state_revision"],
                                        "candidate_id": grp["candidate"]["candidate_id"],
                                        "package_sha256": grp["candidate"]["package_sha256"],
                                        "review_id": pending_review.get("review_id"),
                                        "scope": "merge_itself", "evidence": evidence[:200], "confirm_rebind": True, "old_baseline": grp.get("baseline"), "new_baseline": grp.get("current_baseline") or grp.get("baseline"),
                                        "reason": f"{AUTO}: 契约注册表已修，运营裁定重打包复验"})
                                    log(gid, "operator resolve contract", str(res)[:200])
                                    progressed = True
                                    continue
                                if evidence.startswith("INTEG."):
                                    _cand_items = (grp.get("candidate") or {}).get("items") or (grp.get("items") or {})
                                    if "INTEG-RUNTIME" in _cand_items:
                                        _detail_snip = str(failure.get("detail") or evidence)[:500]
                                        res = exec_rt.apply_command(pid, "resolve", {
                                            "command_id": str(uuid4()), "spec_version": spec,
                                            "group_id": gid,
                                            "authorization_id": grp["manifest"]["authorization_id"],
                                            "expected_revision": grp["state_revision"],
                                            "candidate_id": grp["candidate"]["candidate_id"],
                                            "package_sha256": grp["candidate"]["package_sha256"],
                                            "review_id": pending_review.get("review_id"),
                                            "scope": "item", "target_task_id": "INTEG-RUNTIME",
                                            "evidence": evidence,
                                            "reason": f"{AUTO}: 联调检查失败，运营裁定 INTEG-RUNTIME 返工修复：{_detail_snip}"})
                                        log(gid, "operator resolve item rework INTEG-RUNTIME", evidence, str(res)[:200])
                                    else:
                                        res = exec_rt.apply_command(pid, "resolve", {
                                            "command_id": str(uuid4()), "spec_version": spec,
                                            "group_id": gid,
                                            "authorization_id": grp["manifest"]["authorization_id"],
                                            "expected_revision": grp["state_revision"],
                                            "candidate_id": grp["candidate"]["candidate_id"],
                                            "package_sha256": grp["candidate"]["package_sha256"],
                                            "review_id": pending_review.get("review_id"),
                                            "scope": "merge_itself", "evidence": evidence,
                                            "reason": f"{AUTO}: 联调检查失败，运营裁定重打包返工"})
                                        log(gid, "operator resolve merge_itself", evidence, str(res)[:200])
                                    progressed = True
                                    continue
                                # 2026-12-20: L1 回放失败 evidence 为场景 ID
                                # (SYS-002-SC1...)，归属任务即前缀 SYS-002，
                                # 运营裁定该子项返工（留痕）。
                                # 判责提案可能误归美术：以确定性 FAIL finding 的 task 为准
                                _fails = [f.get("task_id") for f in (failure.get("evidence") or {}).get("findings", [])
                                          if (f.get("finding") or {}).get("result") == "FAIL"]
                                if not _fails:
                                    import re as _re2
                                    _m = _re2.findall(r"\[([A-Z][A-Z0-9\-]{2,})\]",
                                                      str(failure.get("detail") or ""))
                                    _items = (grp.get("candidate") or {}).get("items", {})
                                    _fails = [x for x in _m if x in _items]
                                if _fails:
                                    evidence = sorted(_fails, key=lambda x: (not str(x).startswith("SYS-"), x))[0]
                                _sc_task = evidence.split("-SC")[0] if "-SC" in evidence else None
                                if not _sc_task and evidence.startswith("SYS-"):
                                    _sc_task = evidence.split(":")[0].rsplit("-S", 1)[0]
                                if _sc_task and _sc_task in (grp.get("candidate") or {}).get("items", {}):
                                    evidence = _sc_task
                                if evidence in (grp.get("candidate") or {}).get("items", {}):
                                    res = exec_rt.apply_command(pid, "resolve", {
                                        "command_id": str(uuid4()), "spec_version": spec,
                                        "group_id": gid,
                                        "authorization_id": grp["manifest"]["authorization_id"],
                                        "expected_revision": grp["state_revision"],
                                        "candidate_id": grp["candidate"]["candidate_id"],
                                        "package_sha256": grp["candidate"]["package_sha256"],
                                        "review_id": pending_review.get("review_id"),
                                        "scope": "item", "target_task_id": evidence,
                                        "evidence": evidence,
                                        "reason": f"{AUTO}: QA 真实失败，运营裁定子项返工"})
                                    log(gid, "operator resolve item rework", evidence, str(res)[:200])
                                    progressed = True
                                    continue
                                log("STOP: 待上帝裁决 pending_review", gid,
                                    "review_id", pending_review.get("review_id"),
                                    "proposed_scope", pending_review.get("proposed_scope"),
                                    "evidence", pending_review.get("proposed_evidence"),
                                    "confidence", pending_review.get("confidence"))
                                return 5
                        elif not out.get("delivered"):
                            failures.record(waves_used, gid, "NOT_DELIVERED")
                            rejects[gid] = rejects.get(gid, 0) + 1
                        continue
                    try:
                        rec = engine.receive_e8_package(pid, gid)
                        log(gid, "receive", rec.get("verdict"), str(rec)[:300])
                        if rec.get("verdict") == "TECH_ACCEPTED":
                            log(gid, "activate",
                                str(engine.activate_milestone(pid, gid))[:300])
                            activated.add(gid)
                            progressed = True
                        else:
                            if failures.record(waves_used, gid, rec.get("code") or rec.get("verdict")):
                                return 8
                            rejects[gid] = rejects.get(gid, 0) + 1
                    except Exception as e:
                        if "approve_spot_check" in str(e):
                            # 运营自动审批抽检（留痕）：解析任务列表逐个 G2 放行后重试激活
                            import ast as _ast, re as _re
                            m = _re.search(r"\[(.*?)\]", str(e))
                            tids = _ast.literal_eval("[" + m.group(1) + "]") if m else []
                            for tid in tids:
                                try:
                                    engine.apply_gate_decision(pid, "G2", {
                                        "task_id": tid, "action": "approve_spot_check",
                                        "note": f"{AUTO}: 运营抽检放行", "actor": AUTO})
                                    log(gid, "operator approve_spot_check", tid)
                                except Exception as ge:
                                    log(gid, "spot_check approve error", tid, str(ge)[:200])
                            log(gid, "activate after spot",
                                str(engine.activate_milestone(pid, gid))[:300])
                            activated.add(gid)
                            progressed = True
                            continue
                        # 已生效组重复接收会抛错（HTML 日志同款），视为已激活
                        if "已生效" in str(e):
                            activated.add(gid)
                            progressed = True
                        else:
                            rejects[gid] = rejects.get(gid, 0) + 1
                        if failures.record(waves_used, gid, e):
                            return 8
                if canary_targets_satisfied(activated, canary_targets):
                    log("CANARY PASS: 目标组全部激活完成", canary_targets, "activated", sorted(activated),
                        "waves_used", waves_used)
                    return 0
                wave_approved_after = approved_task_ids_from_snapshot(
                    exec_rt.get_snapshot(pid), pending)
                stale_stop, stale_count = stale_guard.record(
                    progressed_groups=progressed,
                    approved_before=wave_approved_before,
                    approved_after=wave_approved_after,
                )
                if stale_stop:
                    log("STOP: 连续停滞波次达上限（无新任务 APPROVED 且无新组激活），提前止损",
                        f"{stale_count}/{stale_guard.max_stale_waves}", pending, rejects)
                    return 4
                if not progressed and all(rejects.get(g, 0) >= 4 for g in pending):
                    log("STOP: 待激活组连续不收敛", pending, rejects)
                    return 4
                wave_revision_after = sum(
                    int(snap_group(g).get("state_revision") or 0) for g in pending)
                qa_waiting = any(code == "E8_L2_QA_MODEL_FAILED" and last == waves_used
                                 for (_, code), last in failures.last.items())
                if not progressed and wave_revision_after == wave_revision_before and not qa_waiting:
                    log("STOP: 本波零状态变化（空转），停保剩余波次",
                        pending, rejects)
                    return 7
            log("activated", sorted(activated))
            if canary_targets_satisfied(activated, canary_targets):
                log("CANARY PASS: 目标组全部激活完成", canary_targets, "activated", sorted(activated),
                    "waves_used", waves_used)
                return 0
            missing = [g for g in contract["required_groups"] if g not in activated]
            if missing:
                # 未全激活不许 declare_complete（fullchain14 在此误闯终检）。
                log("STOP: 必备组未全激活，不 declare_complete", missing, rejects)
                return 4

            def cmd(action, **vals):
                r = exec_rt.apply_command(pid, action,
                                          {"command_id": str(uuid4()), "spec_version": spec, **vals})
                log(action, str(r)[:800])
                return r

            # expected_groups 强一致：正式完成范围=全部必备组，
            # 不靠 declared 模式缩小范围（此前 expected=None）。
            cmd("set_expected_groups",
                expected_groups=list(contract["required_groups"]))
            try:
                cmd("declare_complete", declared_by=AUTO, audit_id=f"godot-fullchain-declare-{BATCH}")
            except Exception as e:
                # DIRTY/未合流阻塞：清脏复验走波次内 receive 路径，
                # 不崩脚本、不误闯终检（波41 实证）。
                log("declare_complete blocked, continue waves", str(e)[:400])
                snap_i = exec_rt.get_snapshot(pid).get("integration") or {}
                log("integration counts", snap_i.get("counts"))
                for g in list(activated):
                    activated.discard(g)
                continue
            try:
                cmd("run_qa_final", triggered_by=AUTO, audit_id=f"godot-fullchain-qa-{BATCH}")
            except Exception as e:
                # 回填复验失败必须按结构化 evidence.group_id 精确判责：
                # 旧版硬编码归因 TECH 双前缀，2026-12-21 实际失败组是
                # TG-M05（SYS 语义误杀），误打 TECH+联调并经下游闭包
                # 推倒全部 8 组。判责不明绝不猜、绝不 reject_total。
                details = getattr(e, "details", None) or {}
                evidence = details.get("evidence") or {}
                fail_gid = evidence.get("group_id")
                if "E8_L2_QA_MODEL_FAILED" in str(details) or "NO_VERDICT" in str(details):
                    failures.record(waves_used, fail_gid or "QA-FINAL", "NO_VERDICT")
                    return 8
                if (fail_gid not in contract["required_groups"]
                        or outer >= 4):
                    log("STOP: QA-FINAL 回填失败判责不明或外层耗尽，"
                        "不猜判责不打回", str(e)[:500], details)
                    raise
                cmd("reject_total", rejected_by=AUTO,
                    audit_id=f"godot-fullchain-reject-backfill-{fail_gid}",
                    reason=("QA-FINAL 审计回填复验失败组 " + fail_gid + "："
                            + str(evidence.get("failure") or e)[:1500]),
                    rejected_group_ids=[fail_gid])
                activated.discard(fail_gid)
                qa_rejected_groups.add(fail_gid)
                rejects.pop(fail_gid, None)
                continue
            snap = exec_rt.get_snapshot(pid)
            (RUN / "snapshot_qa_final_godot.json").write_text(
                json.dumps(snap, ensure_ascii=False, indent=2, default=str))
            integ = snap.get("integration") or {}
            log("after QA-FINAL state", integ.get("state"),
                "blockers", (integ.get("qa_final") or {}).get("blocking_reasons"))
            if integ.get("state") == "AWAITING_TOTAL_ACCEPTANCE":
                cmd("accept_total", approved_by=AUTO, audit_id=f"godot-fullchain-accept-{BATCH}")
                snap = exec_rt.get_snapshot(pid)
                log("FINAL state", (snap.get("integration") or {}).get("state"))
                break
            blockers = (integ.get("qa_final") or {}).get("blocking_reasons") or []
            for blocker in blockers:
                failures.record(waves_used, "QA-FINAL", str(blocker).upper())
            if outer < 4 and any(b in blockers for b in
                                 ("real_entry_failed", "l1_checks_failed")):
                # 终检真缺陷打回联调组返工（运营自动裁决留痕），不改库不绕门。
                cmd("reject_total", rejected_by=AUTO,
                    audit_id=f"godot-fullchain-reject-qa-final-{BATCH}",
                    reason=("QA-FINAL 阻塞 " + ",".join(blockers) +
                            "：真实入口 finish 后状态未达 won，联调 main.gd "
                            "se_drive 须显式处理 finish 别名：按 SYS 声明模拟"
                            "真实输入序列（如 IN_BTN_PRESS 多次达阈值再 "
                            "IN_BTN_RELEASE）经 transitions 到达 won，禁止"
                            "直写 se_state=won 绕玩法（见 integ 规则）。"),
                    rejected_group_ids=["TG-INTEG-RUNTIME"])
                activated.discard("TG-INTEG-RUNTIME")
                qa_rejected_groups.add("TG-INTEG-RUNTIME")
                rejects.pop("TG-INTEG-RUNTIME", None)
                continue
            break
        final = exec_rt.get_snapshot(pid).get("integration") or {}
        if released(final):
            log("RELEASED", final["final_delivery"]["release_tag"])
            return 0
        failures.record(waves_used, "QA-FINAL", "NOT_RELEASED")
        return 9
    finally:
        log("波次及失败分类汇总", waves_used, "/", max_waves, failures.counts)
        srv.shutdown(); srv.server_close()
        try:
            exec_rt.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 入口
def dry_config(model_claims=None):
    """只装配+校验配置（假 api_base），不读密钥、不 import 产品、不调 API。"""
    if model_claims is None:
        env_claims = (os.environ.get("SE_MODEL_CLAIMS_FILE") or "").strip()
        if env_claims:
            model_claims = load_model_claims(env_claims)
    fake = "https://example.invalid/v1"
    cfg = {"l1": build_l1_config(fake, model_claims=model_claims),
           "l2": build_l2_config(fake, RUN / "real/orch", RUN / "real/ws",
                                 RUN / "real/shared", RUN / "real/exec", 0,
                                 model_claims=model_claims),
           "roster": build_roster(fake, model_claims=model_claims),
           "exec": build_exec_config(RUN / "real/exec", RUN / "real/shared")}
    assert_no_forbidden(cfg)
    print(json.dumps(cfg, ensure_ascii=False, indent=1))
    print("DRY-CONFIG OK: 无禁止模型、无 auto/* magpie 名、密钥只以 env 名出现")
    return 0


def build_arg_parser():
    ap = argparse.ArgumentParser(description="SE Godot 全链路真跑草案")
    ap.add_argument("phase", choices=["dry-config", "l1", "l2l3", "all"], nargs="?",
                    default="dry-config")
    ap.add_argument("--handoff", type=pathlib.Path, help="l2l3 阶段的 handoff 目录")
    ap.add_argument("--model-claims", type=str, default="",
                    help="统一模型池导出的 model-claims/v1 JSON 路径（也可用环境变量 SE_MODEL_CLAIMS_FILE）")
    ap.add_argument("--model-defaults", type=str, default="",
                    help="默认模型池覆盖 JSON（角色键 -> 模型名；也可用 SE_MODEL_DEFAULTS_FILE；"
                         "单角色可用 SE_MODEL_<ROLE>，如 SE_MODEL_L1_LEAD_DESIGNER）")
    ap.add_argument("--dag-mode", choices=["api", "off"], default="api")
    ap.add_argument("--allow-arch-fallback", action="store_true",
                    help="LLM 建图回退确定性基线时仍继续")
    ap.add_argument("--max-waves", type=int, default=24,
                    help="波次预算上限（老大限定尝试次数时用）")
    ap.add_argument("--max-stale-waves", type=int, default=3,
                    help="连续无新任务 APPROVED 且无新组激活的最大停滞波次（默认 3，0 表示关闭早停）")
    ap.add_argument("--allow-operator-reopen", action="store_true", default=False,
                    help="允许自动调用 operator_reopen_parked 解挂收敛硬闸（默认关闭）")
    ap.add_argument("--stop-after-groups", type=str, default="",
                    help="逗号分隔的目标组列表（如 TG-BOOTSTRAP-TECH,TG-M01-A）；全部激活后以退出码 0 提前完成 Canary 验收")
    ap.add_argument("--allow-step4-fuse-waiver", action="store_true",
                    help="L1 Step4 熔断时豁免冻结")
    ap.add_argument("--restore-merged", action="store_true",
                    help="误判 reject_total 恢复：已合流组经 restore_version "
                         "回退源版本并重新过合流复验（运营显式开启）")
    return ap


def main(argv=None):
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    if args.model_defaults:
        os.environ["SE_MODEL_DEFAULTS_FILE"] = str(args.model_defaults)
    claims_path = (args.model_claims or os.environ.get("SE_MODEL_CLAIMS_FILE") or "").strip()
    model_claims = load_model_claims(claims_path) if claims_path else None
    if args.phase == "dry-config":
        return dry_config(model_claims=model_claims)
    RUN.mkdir(parents=True, exist_ok=True)
    if os.environ.get("SE_FRESH") == "1" and args.phase == "all":
        existing = [x.name for x in RUN.iterdir() if x.name not in ()]
        assert not existing, f"fresh 现场非空: {existing}"
    api_base = inject_keys()
    refresh_model_catalog(api_base)
    enable_godot_plugin()
    handoff = args.handoff
    if args.phase in ("l1", "all"):
        handoff = run_l1(api_base, allow_fuse_waiver=args.allow_step4_fuse_waiver,
                         model_claims=model_claims)
        (RUN / "handoff_path.txt").write_text(str(handoff))
        if args.phase == "l1":
            return 0
    if handoff is None and (RUN / "handoff_path.txt").exists():
        handoff = pathlib.Path((RUN / "handoff_path.txt").read_text().strip())
    assert handoff and pathlib.Path(handoff).is_dir(), "缺 handoff 目录"
    return run_l2l3(api_base, pathlib.Path(handoff), dag_mode=args.dag_mode,
                    allow_arch_fallback=args.allow_arch_fallback,
                    max_waves=args.max_waves,
                    restore_merged=args.restore_merged,
                    max_stale_waves=args.max_stale_waves,
                    allow_operator_reopen=args.allow_operator_reopen,
                    stop_after_groups=parse_stop_after_groups(args.stop_after_groups),
                    model_claims=model_claims)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
