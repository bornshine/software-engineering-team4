"""Adaptation layer: orchestration-facing execution state -> total merger.

This is the single seam where the (still undecided) orchestration ->
execution handoff shape is translated into the total merger's normalized
inputs (group_entry / artifacts / plan_groups).  The merger core never
sees raw E1 / task-table / handoff structures; when the orchestration
interface changes (e.g. a future new-SE interface), only this module and
its callers in service.py should need to change.

new-SE v6 (arch-directive/v1 + quality-directives/v1 +
delivery-directive/v1) is adapted here as well:

- ``parse_e1_directives`` extracts the four new E1 top-level fields
  (architecture_directive / quality_directives / delivery_directive /
  capabilities) plus plan-v3 manifest extras; an E1 without them parses
  to ``None`` and every legacy path is byte-for-byte unchanged.
- Delegated delivery requires an explicit, non-protected execution target
  branch (generic default new-SE, the current git branch, configured
  branches or SE_DELEGATED_TARGET_BRANCHES). The old bornshinenew name is
  kept only as a historical compatibility branch. The merger publishes the
  target branch in its local baseline repository for L2 to audit.
- ``task_prompt_notes`` renders substeps / acceptance_focus / quality
  tier / contract-symbol guardrails into produce+review prompt notes
  (TECH/bootstrap skeleton scope still wins over SYS business rules).
- ``check_symbol_guard`` / ``evaluate_xintegr_check`` are the
  deterministic self-checks the total verifier runs on the candidate
  tree (contract symbols must not be deleted/renamed before XINTEG;
  free-text xintegr checks are retained for QA-FINAL review).
- ``build_verification_evidence`` / ``build_merge_audit_receipt`` /
  ``validate_merge_audit_receipt`` implement the merge-audit-receipt/v1
  contract (field set mirrors new-SE ``orchestrator/
  delegation_contract.py`` REQUIRED_RECEIPT_FIELDS; this module never
  imports orchestrator).
"""

from __future__ import annotations

import copy
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from se_contracts.hashing import stable_json_sha256
from se_contracts.context import CONTRACT_ID_PATTERN

#: Branches that may never be used as a delegated self-merge target.
PROTECTED_TARGET_BRANCHES = frozenset({"main", "master"})
#: Generic defaults for new delegated deliveries.
DEFAULT_DELEGATED_TARGET_BRANCHES = frozenset({"new-SE"})
#: Historical compatibility only: the old HTML delivery branch name is kept
#: so existing fixtures/receipts keep validating. It is never the only
#: accepted branch; new branches resolve via current git branch, explicit
#: configured target, or env.
LEGACY_DELEGATED_TARGET_BRANCHES = frozenset({"bornshinenew"})
# Backwards-compatible module aliases for callers that imported them.
ALLOWED_DELEGATED_TARGET_BRANCH = "bornshinenew"
DELEGATED_TARGET_BRANCHES = DEFAULT_DELEGATED_TARGET_BRANCHES | LEGACY_DELEGATED_TARGET_BRANCHES


def _normalize_target_branch(name: Any) -> Optional[str]:
    text = str(name or "").strip()
    if text.lower().startswith("refs/heads/"):
        text = text[len("refs/heads/"):].strip()
    return text or None


def _is_protected_branch(name: Any) -> bool:
    text = _normalize_target_branch(name)
    return bool(text and text.lower() in PROTECTED_TARGET_BRANCHES)


def _is_valid_target_branch(name: Any) -> bool:
    """Safe, non-protected branch name usable as a git ref target."""
    text = _normalize_target_branch(name)
    if not text or _is_protected_branch(text):
        return False
    if text.lower().startswith("refs/"):
        return False
    if text.startswith(("-", "/")) or text.endswith(("/", ".")):
        return False
    if ".." in text or "//" in text or "@{" in text:
        return False
    if any(ord(ch) < 32 or ch in " ~^:?*[\\" for ch in text):
        return False
    return True


def _current_git_branch() -> Optional[str]:
    """Best-effort detection of the integration working copy's branch."""
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(Path(__file__).resolve().parents[1]),
                "rev-parse",
                "--abbrev-ref",
                "HEAD",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    branch = _normalize_target_branch(proc.stdout if proc.returncode == 0 else "")
    return branch if _is_valid_target_branch(branch) else None


def _env_target_branches(key: str) -> List[str]:
    raw = str(os.getenv(key) or "").strip()
    if not raw:
        return []
    out: List[str] = []
    for item in raw.replace(";", ",").split(","):
        name = _normalize_target_branch(item)
        if name and _is_valid_target_branch(name) and name not in out:
            out.append(name)
    return out


def resolve_delegated_target_branches(
    *,
    extra: Iterable[str] = (),
) -> frozenset[str]:
    """Return supported delegated target branches.

    Generic defaults + historical compatibility branch + current git branch +
    SE_DELEGATED_TARGET_BRANCHES / SE_DELEGATION_TARGET_BRANCH + explicit
    ``extra`` branches. Protected branches (main/master) are always excluded.
    """
    branches: set[str] = set(DEFAULT_DELEGATED_TARGET_BRANCHES) | set(
        LEGACY_DELEGATED_TARGET_BRANCHES
    )
    current = _current_git_branch()
    if current:
        branches.add(current)
    branches.update(_env_target_branches("SE_DELEGATED_TARGET_BRANCHES"))
    branches.update(_env_target_branches("SE_DELEGATION_TARGET_BRANCH"))
    for item in extra or ():
        name = _normalize_target_branch(item)
        if name and _is_valid_target_branch(name):
            branches.add(name)
    return frozenset(name for name in branches if _is_valid_target_branch(name))


DELIVERY_DIRECTIVE_SCHEMA = "delivery-directive/v1"
MERGE_AUDIT_RECEIPT_SCHEMA = "merge-audit-receipt/v1"
VERIFICATION_EVIDENCE_SCHEMA = "verification-evidence/v1"
DELEGATION_CAPABILITIES = ("self_verify", "self_merge", "self_commit")
REQUIRED_RECEIPT_FIELDS = (
    "candidate_id",
    "group_id",
    "authorization_id",
    "revision_seq",
    "integration_base",
    "git_commit_sha",
    "git_tree_sha",
    "target_branch",
    "merged_by",
    "merged_at",
    "task_ids",
    "verification_summary",
    "evidence_sha256",
    "artifact_manifest_sha256",
)
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def contract_symbol_regex(pattern: Optional[re.Pattern] = None) -> re.Pattern:
    """Shared contract-ID matcher with ASCII boundaries and mixed-case suffixes.

    Uses ``se_contracts.context.CONTRACT_ID_PATTERN`` verbatim when it already
    supports mixed case; older upper-case-only pattern builds are widened here
    (preserving the shared boundary assertions) so ``ST_Mode`` /
    ``EVT_WaveStarted`` / ``IN_PrimaryFire`` are never silently missed.
    """
    src = pattern or CONTRACT_ID_PATTERN
    raw = src.pattern
    if "[A-Za-z" in raw or "[a-zA-Z" in raw:
        return src
    widened = raw.replace("[A-Z0-9_]", "[A-Za-z0-9_]")
    try:
        return re.compile(widened, src.flags)
    except re.error:
        return src


CONTRACT_SYMBOL_RE = contract_symbol_regex(CONTRACT_ID_PATTERN)
_SYMBOL_RE = CONTRACT_SYMBOL_RE
_PATH_RE = re.compile(r"\b(?:game|contracts)/[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,8}\b")
#: Manifest entry keys added by E1 plan v3; tolerated (stripped before
#: the legacy manifest-equality check, preserved on the group).
MANIFEST_V3_ENTRY_KEYS = ("architecture_module_id", "xintegr_targets")


# ---------------------------------------------------------------------------
# Normalized merger inputs (pre-v6 seam, unchanged semantics)
# ---------------------------------------------------------------------------

def build_group_entry(
    plan: Dict[str, Any] | None,
    group: Dict[str, Any],
    *,
    configured_target_branch: Optional[str] = None,
) -> Dict[str, Any]:
    """Normalized group descriptor for TotalMerger.submit_package/run_merge."""
    entry = (plan or {}).get("groups", {}).get(group["group_id"], {})
    manifest_group = group["manifest"]["groups"][0]
    normalized: Dict[str, Any] = {
        "group_id": group["group_id"],
        "group_kind": entry.get("group_kind") or manifest_group.get("group_kind") or "production",
        "gdd_ref": entry.get("gdd_ref") or manifest_group.get("gdd_ref"),
        "task_ids": list(entry.get("task_ids") or [tid for tid in group["items"]]),
        "item_policies": copy.deepcopy(entry.get("item_policies") or {}),
        "depends_on": list(entry.get("depends_on") or manifest_group.get("depends_on") or []),
        "checkpoint": entry.get("checkpoint") or group.get("checkpoint"),
    }
    v6 = group.get("v6")
    manifest = group["manifest"]
    normalized["release_authorization"] = {
        "authorization_id": manifest.get("authorization_id"),
        "revision_seq": manifest.get("revision_seq"),
        "graph_sha256": manifest.get("graph_sha256"),
        "manifest_sha256": stable_json_sha256(manifest),
    }
    if isinstance(v6, dict) and v6:
        normalized["v6"] = build_v6_context(
            v6,
            group=group,
            task_ids=normalized["task_ids"],
            configured_target_branch=configured_target_branch,
        )
    items = group.get("items") if isinstance(group.get("items"), dict) else {}
    qa_final_checklists = {
        str(tid): copy.deepcopy(item.get("qa_final_rework_checklist"))
        for tid, item in items.items()
        if isinstance(item, dict) and item.get("qa_final_rework_checklist")
    }
    if qa_final_checklists:
        # Optional field: only present for QA-FINAL rework items so ordinary
        # first-round group_entry stays byte-identical (hash compatible).
        normalized["qa_final_rework_checklists"] = qa_final_checklists
    return normalized


def build_artifacts(group: Dict[str, Any]) -> Dict[str, Any]:
    """Latest artifact version per task in the group."""
    return {
        tid: copy.deepcopy(item["versions"][-1])
        for tid, item in group["items"].items() if item.get("versions")
    }


def build_plan_groups(plan: Dict[str, Any] | None) -> Dict[str, Any]:
    """Group dependency map for downstream-unlock / dirty propagation."""
    return {
        gid: {"depends_on": list(entry.get("depends_on") or [])}
        for gid, entry in (plan or {}).get("groups", {}).items()
    }


# ---------------------------------------------------------------------------
# E1 v6 directive parsing
# ---------------------------------------------------------------------------

def parse_e1_directives(
    payload: Dict[str, Any] | None,
    attachment: Dict[str, Any] | None = None,
) -> Optional[Dict[str, Any]]:
    """Extract v6 directives from an E1 ``group_dispatched`` message.

    Top-level payload fields are authoritative (new-SE design §7.1);
    the attachment is consulted as a fallback for transports that nest
    them there.  Returns ``None`` when no v6 field is present at all
    (legacy E1).  Malformed fields are dropped and recorded in
    ``parse_errors`` instead of crashing dispatch -- a malformed
    delivery directive simply cannot enable delegated mode.
    """
    payload = payload if isinstance(payload, dict) else {}
    attachment = attachment if isinstance(attachment, dict) else {}
    errors: List[str] = []
    found: Dict[str, Any] = {}
    for key in ("architecture_directive", "quality_directives", "delivery_directive"):
        raw = payload.get(key, attachment.get(key))
        if raw is None:
            continue
        if not isinstance(raw, dict):
            errors.append(f"{key} 必须是对象，已忽略")
            continue
        found[key] = copy.deepcopy(raw)
    capabilities = payload.get("capabilities", attachment.get("capabilities"))
    if capabilities is not None:
        if isinstance(capabilities, list):
            found["capabilities"] = [str(c) for c in capabilities]
        else:
            errors.append("capabilities 必须是数组，已忽略")
    plan_version = (
        payload.get("plan_version")
        or attachment.get("plan_version")
        or (payload.get("manifest") or {}).get("plan_version")
        if isinstance(payload.get("manifest"), dict)
        else payload.get("plan_version") or attachment.get("plan_version")
    )
    manifest_entry: Dict[str, Any] = {}
    manifest = payload.get("manifest")
    if isinstance(manifest, dict):
        groups = manifest.get("groups")
        if isinstance(groups, list) and groups and isinstance(groups[0], dict):
            for key in MANIFEST_V3_ENTRY_KEYS:
                if key in groups[0]:
                    manifest_entry[key] = copy.deepcopy(groups[0][key])
    if not found and not manifest_entry and not plan_version:
        return None
    if plan_version:
        found["plan_version"] = str(plan_version)
    if manifest_entry:
        found["manifest_entry"] = manifest_entry
    if errors:
        found["parse_errors"] = errors
    return found


def strip_manifest_v3_keys(manifest: Any) -> Any:
    """Deep-copy an E1 manifest without plan-v3 entry keys.

    The legacy (non-v2-grant) E1 path requires the payload manifest to
    hash-equal the locally rebuilt manifest; plan v3 adds
    ``architecture_module_id`` / ``xintegr_targets`` to the group entry
    (and may add ``plan_version``), which the local manifest does not
    carry.  Stripping exactly those keys keeps the equality check
    meaningful for everything else.
    """
    if not isinstance(manifest, dict):
        return manifest
    copied = copy.deepcopy(manifest)
    copied.pop("plan_version", None)
    groups = copied.get("groups")
    if isinstance(groups, list):
        for entry in groups:
            if isinstance(entry, dict):
                for key in MANIFEST_V3_ENTRY_KEYS:
                    entry.pop(key, None)
    return copied


def resolve_delegation(
    v6: Dict[str, Any] | None,
    configured_target_branch: Optional[str] = None,
) -> Dict[str, Any]:
    """Decide delegated vs legacy delivery for one group.

    The configured branch must be supported (any explicitly configured safe
    non-main branch is accepted) and match the directive. The historical
    override of a default ``main`` directive is preserved for any explicit
    safe integration branch, not only one hardcoded personal branch name.
    """
    v6 = v6 if isinstance(v6, dict) else {}
    directive = v6.get("delivery_directive")
    directive = directive if isinstance(directive, dict) else None
    configured = _normalize_target_branch(configured_target_branch)
    responsibilities = (directive or {}).get("responsibilities") or {}
    merge_req = responsibilities.get("merge") or {}
    commit_req = responsibilities.get("commit") or {}
    directive_target = (
        str(merge_req.get("target_branch") or "").strip() or None
    ) if directive else None
    policy: Dict[str, Any] = {
        "directive_present": directive is not None,
        "directive_mode": str((directive or {}).get("mode") or "").strip().lower() or None,
        "directive_target_branch": directive_target,
        "configured_target_branch": configured,
        "effective_mode": "legacy",
        "target_branch": None,
        "refused": False,
        "refusal_code": None,
        "refusal_reason": None,
        "directive_target_mismatch": False,
        "commit_author": str(commit_req.get("author") or "execution@local"),
        "commit_message_template": str(
            commit_req.get("message_template") or "[{spec_version}] {group_id}: {summary}"
        ),
        "spec_version": (directive or {}).get("spec_version"),
        "module_ids": [str(m) for m in (directive or {}).get("module_ids") or []],
        "capabilities_required": list(DELEGATION_CAPABILITIES),
    }
    if directive is None:
        policy["effective_mode"] = "legacy"
        return policy
    if policy["directive_mode"] != "delegated":
        return policy
    allowed_branches = resolve_delegated_target_branches(
        extra=(configured,) if configured and _is_valid_target_branch(configured) else ()
    )
    if configured not in allowed_branches:
        policy.update(
            refused=True,
            refusal_code=(
                "DELEGATED_TARGET_BRANCH_NOT_CONFIGURED"
                if configured is None
                else "DELEGATED_TARGET_BRANCH_FORBIDDEN"
            ),
            refusal_reason=(
                "delivery_directive 要求 delegated 自合流到 "
                f"{directive_target or 'main'}，但执行层未显式配置 "
                f"target_branch ({', '.join(sorted(allowed_branches))})；"
                "拒绝 delegated 模式，回退 legacy E8，绝不默认直合 main。"
                if configured is None
                else f"执行层配置 target_branch={configured} 不是 "
                "受支持的交付分支；拒绝 delegated 模式，"
                "回退 legacy E8，绝不直合 main。"
            ),
        )
        return policy
    mismatch = directive_target != configured
    # Historical/legacy grants used the default main directive; the execution
    # side may already point at its explicit non-main integration branch.
    if mismatch and not (
        directive_target in (None, "main") and _is_valid_target_branch(configured)
    ):
        policy.update(
            refused=True,
            refusal_code="DELEGATED_TARGET_BRANCH_MISMATCH",
            refusal_reason=f"E1 target_branch={directive_target} 与执行层 target_branch={configured} 不一致。",
            directive_target_mismatch=True,
        )
        return policy
    policy.update(
        effective_mode="delegated",
        target_branch=configured,
        directive_target_mismatch=bool(directive_target and mismatch),
    )
    return policy


def build_v6_context(
    v6: Dict[str, Any],
    *,
    group: Dict[str, Any],
    task_ids: Sequence[str],
    configured_target_branch: Optional[str] = None,
) -> Dict[str, Any]:
    """Normalized v6 context carried in group_entry to the total merger."""
    manifest = group.get("manifest") or {}
    arch = v6.get("architecture_directive") or {}
    manifest_entry = v6.get("manifest_entry") or {}
    module_ids = [str(m) for m in arch.get("module_ids") or []]
    if manifest_entry.get("architecture_module_id"):
        module_id = str(manifest_entry["architecture_module_id"])
        if module_id not in module_ids:
            module_ids.append(module_id)
    policy = resolve_delegation(v6, configured_target_branch)
    if not policy["module_ids"]:
        policy["module_ids"] = module_ids
    return {
        "architecture_directive": copy.deepcopy(v6.get("architecture_directive")),
        "quality_directives": copy.deepcopy(v6.get("quality_directives")),
        "delivery_directive": copy.deepcopy(v6.get("delivery_directive")),
        "capabilities": list(v6.get("capabilities") or []),
        "plan_version": v6.get("plan_version"),
        "manifest_entry": copy.deepcopy(manifest_entry),
        "module_ids": module_ids,
        "task_ids": [str(t) for t in task_ids],
        "authorization_id": manifest.get("authorization_id"),
        "revision_seq": manifest.get("revision_seq"),
        # Bind to the digest frozen when the candidate package was
        # built (service._package_index publishes it as
        # manifest_sha256).  Recomputing from the live manifest here
        # drifts: the manifest mutates after delivery (rework scope,
        # restore), so the receipt would name a manifest the delivery
        # never carried and L2 validation rejects it
        # (DELEGATED_RECEIPT_REQUIRED, wave48-50 TG-M03).
        "artifact_manifest_sha256": (
            (group.get("candidate") or {}).get("manifest_sha256")
            or (group.get("delivery") or {}).get("manifest_sha256")
            or (stable_json_sha256(manifest) if manifest else None)
        ),
        "delegation": policy,
    }


def is_delegated(v6: Dict[str, Any] | None) -> bool:
    policy = (v6 or {}).get("delegation") or {}
    return (
        policy.get("effective_mode") == "delegated"
        and _is_valid_target_branch(policy.get("target_branch"))
    )


# ---------------------------------------------------------------------------
# Prompt notes (substeps / acceptance_focus / quality tier / guardrails)
# ---------------------------------------------------------------------------

def _arch_task(v6: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    arch = v6.get("architecture_directive") or {}
    for task in arch.get("tasks") or []:
        if isinstance(task, dict) and str(task.get("task_id")) == str(task_id):
            return task
    return {}


def _quality_task(v6: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    quality = v6.get("quality_directives") or {}
    tiers = quality.get("tiers") or {}
    entry = tiers.get(str(task_id)) if isinstance(tiers, dict) else None
    return entry if isinstance(entry, dict) else {}


def task_prompt_notes(
    v6: Dict[str, Any] | None,
    task_id: str,
    *,
    is_tech: bool = False,
) -> List[str]:
    """Produce/review prompt notes for one task from the v6 directives.

    TECH/bootstrap keeps skeleton scope first: substeps or acceptance
    focus items that ask for SYS business implementation do not apply
    to TECH-001.  SYS (and every other kind) gets the full text.
    Quality-tier notes always keep contract interfaces and load
    safety -- descoping may trim polish, never the contract surface.
    """
    if not isinstance(v6, dict) or not v6:
        return []
    notes: List[str] = []
    arch_task = _arch_task(v6, task_id)
    quality = _quality_task(v6, task_id)
    substeps = arch_task.get("substeps") or quality.get("substeps") or []
    focus = arch_task.get("acceptance_focus") or quality.get("acceptance_focus") or []
    if substeps:
        notes.append(
            "[v6架构指令] 按以下 substeps 组织实现顺序："
            + "；".join(f"{i + 1}. {s}" for i, s in enumerate(substeps))
        )
    if focus:
        notes.append(
            "[v6架构指令] acceptance_focus（自检清单，逐项满足）："
            + "；".join(str(f) for f in focus)
        )
    if arch_task.get("rationale"):
        notes.append(f"[v6架构指令] 模块定位：{arch_task['rationale']}")
    if quality:
        tier = quality.get("tier") or "?"
        contract = quality.get("quality_contract") or ""
        instructions = quality.get("instructions") or []
        notes.append(
            f"[v6质量指令] 本任务质量档位 {tier}"
            + (f"（{contract}）" if contract else "")
            + "：可按档位裁剪非核心打磨与内容量，但必须保留契约接口、"
            "跨模块接口与加载安全，核心链路与 acceptance_focus 不得裁剪。"
            + ("；".join(str(i) for i in instructions) if instructions else "")
        )
    arch = v6.get("architecture_directive") or {}
    symbols = sorted({
        symbol
        for link in arch.get("cross_module_links") or []
        if isinstance(link, dict)
        and str(task_id) in {str(link.get("from_task")), str(link.get("to_task"))}
        for symbol in (link.get("symbols") or [])
    })
    if symbols:
        notes.append(
            "[v6契约护栏] 以下契约符号被跨模块消费，XINTEG 联调通过前"
            "不得删除或改名：" + "、".join(symbols)
        )
    arbitration = [
        str(item.get("constraint"))
        for item in arch.get("arbitration") or []
        if isinstance(item, dict)
        and str(task_id) in {str(p) for p in item.get("participants") or []}
        and item.get("constraint")
    ]
    if arbitration:
        notes.append("[v6仲裁约束] 必须自测以下边界：" + "；".join(arbitration))
    guardrails = [str(g) for g in arch.get("lead_guardrails") or [] if g]
    if guardrails:
        notes.append("[v6护栏] " + "；".join(guardrails))
    if is_tech and notes:
        notes.append(
            "[v6口径优先] TECH/bootstrap 骨架口径优先于以上指令："
            "substeps/acceptance_focus 中涉及 SYS 业务实现的部分不适用于 "
            "TECH-001，只搭骨架、契约面与占位接线；SYS 任务仍按全量业务口径。"
        )
    return notes


def group_prompt_text(v6: Dict[str, Any] | None, task_id: str, *, is_tech: bool = False) -> str:
    notes = task_prompt_notes(v6, task_id, is_tech=is_tech)
    return (" " + " ".join(notes)) if notes else ""


# ---------------------------------------------------------------------------
# Contract-symbol guardrail + xintegr checks (deterministic self-checks)
# ---------------------------------------------------------------------------

def collect_contract_symbols(v6: Dict[str, Any] | None) -> List[Dict[str, Any]]:
    """All guarded symbols from cross_module_links and xintegr targets."""
    arch = (v6 or {}).get("architecture_directive") or {}
    entries: Dict[str, Dict[str, Any]] = {}
    for link in arch.get("cross_module_links") or []:
        if not isinstance(link, dict):
            continue
        for symbol in link.get("symbols") or []:
            entry = entries.setdefault(str(symbol), {
                "symbol": str(symbol), "link_ids": [], "node_ids": [],
                "from_tasks": [], "to_tasks": [],
            })
            if link.get("link_id"):
                entry["link_ids"].append(str(link["link_id"]))
            if link.get("from_task"):
                entry["from_tasks"].append(str(link["from_task"]))
            if link.get("to_task"):
                entry["to_tasks"].append(str(link["to_task"]))
    for target in xintegr_targets(v6):
        for symbol in target.get("symbols") or []:
            entry = entries.setdefault(str(symbol), {
                "symbol": str(symbol), "link_ids": [], "node_ids": [],
                "from_tasks": [], "to_tasks": [],
            })
            if target.get("node_id"):
                entry["node_ids"].append(str(target["node_id"]))
    return [entries[s] for s in sorted(entries)]


def xintegr_targets(v6: Dict[str, Any] | None) -> List[Dict[str, Any]]:
    """XINTEG targets from the architecture directive and/or manifest."""
    v6 = v6 or {}
    arch = v6.get("architecture_directive") or {}
    targets: List[Dict[str, Any]] = []
    seen: set = set()
    sources = list(arch.get("xintegr_targets") or [])
    manifest_entry = v6.get("manifest_entry") or {}
    sources.extend(manifest_entry.get("xintegr_targets") or [])
    for target in sources:
        if not isinstance(target, dict):
            continue
        node_id = str(target.get("node_id") or "")
        key = (node_id, stable_json_sha256(target.get("checks") or []))
        if key in seen:
            continue
        seen.add(key)
        targets.append(target)
    return targets


def scan_tree_for_symbols(root: Path, symbols: Iterable[str]) -> Dict[str, List[str]]:
    """Text-presence scan of a candidate tree for contract symbols."""
    # ASCII word boundaries: Python's ``\b`` treats CJK glyphs as word chars
    # and misses contract IDs glued to Chinese text (e.g. "状态ST_Mode切换").
    wanted = {
        str(s): re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(str(s))}(?![A-Za-z0-9_])"
        )
        for s in symbols
    }
    found: Dict[str, List[str]] = {symbol: [] for symbol in wanted}
    if not wanted:
        return found
    root = Path(root)
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(".git/") or "/.git/" in rel:
            continue
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for symbol, pattern in wanted.items():
            if pattern.search(text):
                found[symbol].append(rel)
    return found


def check_symbol_guard(
    v6: Dict[str, Any] | None,
    *,
    candidate_paths: Dict[str, List[str]],
    base_symbols: Optional[Iterable[str]] = None,
    group_task_ids: Iterable[str] = (),
    known_contract_symbols: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Guardrail verdict: guarded symbols must survive the merge.

    A symbol fails when it is absent from the candidate tree and either
    it existed in the integration base (deleted/renamed by this merge)
    or the link touches this group's tasks (this group owns producing
    or consuming it).  A symbol absent from both base and candidate
    whose link does not touch this group belongs to a not-yet-merged
    module and is recorded as ``not_yet_introduced`` instead of
    blocking an unrelated group.
    """
    group_tasks = {str(t) for t in group_task_ids}
    base = {str(s) for s in base_symbols} if base_symbols is not None else None
    results: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []
    for entry in collect_contract_symbols(v6):
        symbol = entry["symbol"]
        paths = candidate_paths.get(symbol) or []
        touches_group = bool(
            group_tasks & {*entry["from_tasks"], *entry["to_tasks"]}
        )
        if paths:
            status = "present"
        elif base is not None and symbol not in base and not touches_group:
            status = "not_yet_introduced"
        else:
            status = "missing"
        record = {**entry, "status": status, "paths": paths[:8],
                  "in_base": (symbol in base) if base is not None else None,
                  "touches_group": touches_group}
        results.append(record)
        if status == "missing":
            failures.append(record)
    known = (
        {str(s) for s in known_contract_symbols if s}
        if known_contract_symbols is not None
        else None
    )
    missing_symbols = [str(f.get("symbol")) for f in failures if f.get("symbol")]
    undeclared: List[str] = []
    suspected_prefix_matches: Dict[str, List[str]] = {}
    if known is not None:
        undeclared = sorted(s for s in missing_symbols if s not in known)
        for sym in undeclared:
            matches = sorted(
                k for k in known if len(k) > len(sym) and k.startswith(sym)
            )
            if matches:
                suspected_prefix_matches[sym] = matches
    plan_symbol_defect = bool(undeclared)
    return {
        "symbols": results,
        "failures": failures,
        "passed": not failures,
        "plan_symbol_defect": plan_symbol_defect,
        "undeclared_guarded_symbols": undeclared,
        "suspected_prefix_matches": suspected_prefix_matches,
    }


def collect_xintegr_checks(v6: Dict[str, Any] | None) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []
    for target in xintegr_targets(v6):
        node_id = str(target.get("node_id") or "XINTEG")
        for index, raw in enumerate(target.get("checks") or []):
            checks.append({"node_id": node_id, "index": index, "raw": raw})
    return checks


def filter_truncated_symbols(
    symbols: Iterable[str],
    known_symbols: Optional[Iterable[str]] = None,
) -> List[str]:
    """Drop unknown tokens that are strict prefixes of a declared contract symbol.

    Prevents prose-truncation artifacts (e.g. ``ST_DOOR_PR`` from ``ST_DOOR_PROGRESS``)
    from causing false missing-symbol failures while preserving genuinely undeclared
    symbols (e.g. ``EVT_MISSING_TEST``) so real contract gaps still FAIL.
    """
    unique = sorted({str(s) for s in symbols if s})
    if not known_symbols:
        return unique
    known_set = {str(s) for s in known_symbols if s}
    if not known_set:
        return unique
    return [
        s for s in unique
        if s in known_set or not any(k.startswith(s) and len(k) > len(s) for k in known_set)
    ]


def evaluate_xintegr_check(
    raw: Any,
    *,
    root: Path,
    candidate_paths: Dict[str, List[str]],
    known_symbols: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Execute one xintegr check deterministically, or route prose to QA-FINAL.

    Executable forms: a dict declaring kind symbol/file/command/text,
    a ``run:``/``cmd:`` command string, a string naming contract
    symbols (presence in the candidate tree), or a string naming a
    repository path (existence).  Free text is retained for review outside
    the receipt checks. Invalid commands and empty checks still fail.
    """
    root = Path(root)
    if isinstance(raw, dict):
        kind = str(raw.get("kind") or raw.get("type") or "").strip().lower()
        name = str(raw.get("name") or raw.get("check") or raw.get("description") or kind or "xintegr")
        if kind in {"symbol", "symbol_present", "contract_symbol"} or raw.get("symbol"):
            symbol = str(raw.get("symbol") or "")
            paths = candidate_paths.get(symbol) or []
            return {"name": name, "executable": True,
                    "status": "PASS" if paths else "FAIL",
                    "detail": f"契约符号 {symbol} {'存在于 ' + ', '.join(paths[:4]) if paths else '在候选树中缺失'}",
                    "evidence_ref": f"xintegr:symbol:{symbol}"}
        if kind in {"file", "file_exists", "path"} or raw.get("path"):
            rel = str(raw.get("path") or "")
            exists = bool(rel) and (root / rel).is_file()
            return {"name": name, "executable": True,
                    "status": "PASS" if exists else "FAIL",
                    "detail": f"文件 {rel} {'存在' if exists else '缺失'}",
                    "evidence_ref": f"xintegr:file:{rel}"}
        if kind in {"command", "run", "cmd"} or raw.get("command"):
            return _run_xintegr_command(str(raw.get("command") or ""), root=root, name=name)
        if kind in {"text", "text_contains"} or raw.get("text"):
            text = str(raw.get("text") or "")
            rel = str(raw.get("path") or "")
            found = False
            if rel and (root / rel).is_file():
                found = text in (root / rel).read_text(encoding="utf-8", errors="ignore")
            return {"name": name, "executable": True,
                    "status": "PASS" if found else "FAIL",
                    "detail": f"文本在 {rel or '(未指定文件)'} 中{'命中' if found else '未命中'}",
                    "evidence_ref": f"xintegr:text:{rel}"}
        raw = raw.get("check") or raw.get("description") or raw.get("name") or ""
    text = str(raw or "").strip()
    lowered = text.lower()
    for prefix in ("run:", "cmd:", "command:"):
        if lowered.startswith(prefix):
            return _run_xintegr_command(text[len(prefix):].strip(), root=root, name=text)
    symbols = filter_truncated_symbols(_SYMBOL_RE.findall(text), known_symbols)
    if symbols:
        missing = [s for s in symbols if not candidate_paths.get(s)]
        return {"name": text, "executable": True,
                "status": "PASS" if not missing else "FAIL",
                "detail": ("契约符号齐全：" + "、".join(symbols)) if not missing
                          else ("契约符号缺失：" + "、".join(missing)),
                "evidence_ref": "xintegr:symbol:" + ",".join(symbols)}
    paths = sorted(set(_PATH_RE.findall(text)))
    if paths:
        missing = [p for p in paths if not (root / p).is_file()]
        return {"name": text, "executable": True,
                "status": "PASS" if not missing else "FAIL",
                "detail": ("联调文件齐全：" + "、".join(paths)) if not missing
                          else ("联调文件缺失：" + "、".join(missing)),
                "evidence_ref": "xintegr:file:" + ",".join(paths)}
    if isinstance(raw, str) and text:
        return {"name": text, "executable": False, "status": "REVIEW_REQUIRED",
                "review_target": "QA-FINAL",
                "detail": "自由文本无法确定性执行，交 QA-FINAL 联调审阅。",
                "evidence_ref": "xintegr:manual-review"}
    return {"name": text or "(empty xintegr check)", "executable": False,
            "status": "FAIL",
            "detail": "xintegr check 为空或格式无效。",
            "evidence_ref": "xintegr:unexecutable"}


def _run_xintegr_command(command: str, *, root: Path, name: str) -> Dict[str, Any]:
    if not command or re.search(r"[;|&<>$`\n]", command):
        return {"name": name, "executable": False, "status": "FAIL",
                "detail": f"xintegr 命令不合法或含 shell 元字符：{command!r}",
                "evidence_ref": "xintegr:command:rejected"}
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return {"name": name, "executable": False, "status": "FAIL",
                "detail": f"xintegr 命令无法解析：{exc}",
                "evidence_ref": "xintegr:command:rejected"}
    try:
        proc = subprocess.run(argv, cwd=str(root), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"name": name, "executable": True, "status": "FAIL",
                "detail": f"xintegr 命令执行失败：{exc}",
                "evidence_ref": f"xintegr:command:{command}"}
    tail = (proc.stdout or proc.stderr or "").strip()[-300:]
    return {"name": name, "executable": True,
            "status": "PASS" if proc.returncode == 0 else "FAIL",
            "detail": f"命令退出码 {proc.returncode}" + (f"：{tail}" if tail else ""),
            "evidence_ref": f"xintegr:command:{command}"}


# ---------------------------------------------------------------------------
# Verification evidence + merge audit receipt
# ---------------------------------------------------------------------------

def verification_checks_from_entries(
    verification: Sequence[Dict[str, Any]],
    *,
    extra_checks: Sequence[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Map total-verifier entries to receipt checks[{name,status,evidence_ref}].

    Only an explicit PASS maps to PASS; NOT_RUN/FAIL/anything else maps
    to FAIL so a receipt can never be minted over a check that did not
    actually run (delegated mode forces build/smoke to really run).
    """
    checks: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for entry in verification or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("check_id") or entry.get("name") or "check")
        if name in seen:  # keep both, disambiguate deterministically
            seen[name] += 1
            name = f"{name}#{seen[name]}"
        else:
            seen[name] = 1
        result = str(entry.get("result") or entry.get("status") or "").upper()
        checks.append({
            "name": name,
            "status": "PASS" if result == "PASS" else "FAIL",
            "evidence_ref": f"total-verify:{name}:{stable_json_sha256(entry)[:16]}",
        })
    for extra in extra_checks or []:
        checks.append({
            "name": str(extra.get("name") or "check"),
            "status": "PASS" if str(extra.get("status") or "").upper() == "PASS" else "FAIL",
            "evidence_ref": str(extra.get("evidence_ref") or "v6:self-check"),
        })
    return checks


def build_verification_evidence(
    *,
    v6: Dict[str, Any],
    group_id: str,
    candidate_id: Optional[str],
    task_ids: Sequence[str],
    verification: Sequence[Dict[str, Any]],
    verification_mode: str,
    integration_base: Optional[str],
    candidate_tree_sha: Optional[str],
    symbol_guard: Optional[Dict[str, Any]] = None,
    xintegr_results: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """The verification_evidence object bound into the receipt by sha256.

    Built in the verifier before the candidate commit is created (the
    commit message carries this object's sha), so it must not contain
    the commit sha itself; the tree sha is known pre-commit via
    ``git write-tree``.
    """
    arch = v6.get("architecture_directive") or {}
    acceptance_focus = {
        str(task.get("task_id")): list(task.get("acceptance_focus") or [])
        for task in arch.get("tasks") or []
        if isinstance(task, dict) and task.get("task_id")
    }
    quality = v6.get("quality_directives") or {}
    tiers = quality.get("tiers") or {}
    return {
        "schema_version": VERIFICATION_EVIDENCE_SCHEMA,
        "group_id": group_id,
        "candidate_id": candidate_id,
        "task_ids": [str(t) for t in task_ids],
        "module_ids": list(v6.get("module_ids") or []),
        # Honest self-check mode (mock evidence stays labelled mock;
        # L2 rejects mock receipts -- real chain must run real QA).
        "verification_mode": verification_mode,
        "integration_base": integration_base,
        "candidate_tree_sha": candidate_tree_sha,
        "artifact_manifest_sha256": v6.get("artifact_manifest_sha256"),
        "checks": verification_checks_from_entries(verification),
        "acceptance_focus": acceptance_focus,
        "quality_tiers": {
            str(tid): {"tier": (entry or {}).get("tier"),
                       "quality_contract": (entry or {}).get("quality_contract")}
            for tid, entry in tiers.items() if isinstance(entry, dict)
        } if isinstance(tiers, dict) else {},
        "symbol_guard": (symbol_guard or {}).get("symbols") or [],
        "xintegr": [dict(r) for r in xintegr_results],
    }


def build_merge_audit_receipt(
    *,
    v6: Dict[str, Any],
    group_id: str,
    candidate_id: Optional[str],
    task_ids: Sequence[str],
    integration_base: str,
    git_commit_sha: str,
    git_tree_sha: str,
    merged_at: str,
    verification_evidence: Dict[str, Any],
    tree_files: Optional[Dict[str, str]] = None,
    managed_outputs: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Mint merge-audit-receipt/v1; raises ValueError if not mintable.

    Mintable means: delegated policy with a supported target, every
    self-check PASS (skipped=0 by construction), and well-formed
    git/evidence hashes.  A red self-check must go REWORK instead --
    callers must not catch-and-deliver around this.
    """
    policy = v6.get("delegation") or {}
    if not is_delegated(v6):
        raise ValueError(
            "非 delegated 有效模式（或 target_branch 非 "
            "受支持分支），不生成 merge_audit_receipt："
            f"{policy.get('refusal_reason') or policy.get('effective_mode')}"
        )
    checks = verification_evidence.get("checks") or []
    if not checks or any(c.get("status") != "PASS" for c in checks):
        failed = [c.get("name") for c in checks if c.get("status") != "PASS"]
        raise ValueError(f"自检未全 PASS，不生成回执，走 REWORK_NEEDED：{failed}")
    for label, value in (("integration_base", integration_base),
                         ("git_commit_sha", git_commit_sha),
                         ("git_tree_sha", git_tree_sha)):
        if not _HEX40.match(str(value or "")):
            raise ValueError(f"{label} 必须是 40 位小写十六进制：{value!r}")
    manifest_sha = str(v6.get("artifact_manifest_sha256") or "")
    if not _HEX64.match(manifest_sha):
        raise ValueError(f"artifact_manifest_sha256 必须是 64 位 sha256：{manifest_sha!r}")
    if not candidate_id:
        raise ValueError("candidate_id 缺失，不生成回执")
    receipt = {
        "schema_version": MERGE_AUDIT_RECEIPT_SCHEMA,
        "candidate_id": str(candidate_id),
        "group_id": group_id,
        "authorization_id": v6.get("authorization_id"),
        "revision_seq": v6.get("revision_seq"),
        "integration_base": integration_base,
        "git_commit_sha": git_commit_sha,
        "git_tree_sha": git_tree_sha,
        "target_branch": policy["target_branch"],
        "merged_by": policy.get("commit_author") or "execution@local",
        "merged_at": merged_at,
        "task_ids": [str(t) for t in task_ids],
        "verification_summary": {
            "total": len(checks),
            "passed": len(checks),
            "failed": 0,
            "skipped": 0,
            "checks": copy.deepcopy(checks),
        },
        "evidence_sha256": stable_json_sha256(verification_evidence),
        "artifact_manifest_sha256": manifest_sha,
        "verification_mode": "delegated_receipt",
        "self_check_mode": verification_evidence.get("verification_mode"),
    }
    if tree_files is not None:
        receipt["tree_files"] = {
            str(path): str(sha)
            for path, sha in sorted(tree_files.items())
            if isinstance(path, str) and path and isinstance(sha, str) and sha
        }
    if managed_outputs is not None:
        receipt["managed_outputs"] = sorted({
            str(path) for path in managed_outputs if isinstance(path, str) and path
        })
    return receipt


def validate_merge_audit_receipt(
    receipt: Any,
    verification_evidence: Any,
    *,
    group_id: str,
    authorization_id: Optional[str] = None,
    revision_seq: Any = None,
    task_ids: Optional[Iterable[str]] = None,
    candidate_id: Optional[str] = None,
    manifest_sha256: Optional[str] = None,
    target_branch: Optional[str] = None,
) -> Dict[str, Any]:
    """Local mirror of new-SE delegation_contract.validate_merge_audit_receipt.

    Used by the service as a final self-audit before emitting the
    delivered event, and by tests for the illegal-receipt cases.  The
    target-branch expectation accepts any valid non-protected branch by
    default (or matches ``target_branch`` exactly when supplied). A receipt
    naming ``main``/``master`` is invalid even if its hashes line up.
    """
    errors: List[str] = []
    if not isinstance(receipt, dict):
        return {"valid": False, "errors": ["merge_audit_receipt 必须是对象"]}
    missing = [k for k in REQUIRED_RECEIPT_FIELDS if k not in receipt]
    if missing:
        errors.append(f"缺少必填字段: {missing}")
    if receipt.get("group_id") != group_id:
        errors.append("group_id 不匹配")
    if authorization_id is not None and receipt.get("authorization_id") != authorization_id:
        errors.append("authorization_id 与派单授权不匹配")
    if revision_seq is not None and receipt.get("revision_seq") != revision_seq:
        errors.append("revision_seq 与派单修订不一致")
    receipt_branch = _normalize_target_branch(receipt.get("target_branch"))
    expected_branch = _normalize_target_branch(target_branch) if target_branch is not None else None
    if expected_branch is not None:
        if receipt_branch != expected_branch:
            errors.append(
                f"target_branch 与委托配置不一致: {receipt.get('target_branch')!r} != {target_branch!r}"
            )
    elif not _is_valid_target_branch(receipt_branch):
        errors.append(
            f"target_branch 不是允许的委托交付分支: {receipt.get('target_branch')!r}"
        )
    if candidate_id is not None and receipt.get("candidate_id") != candidate_id:
        errors.append("candidate_id 与交付 payload 不一致")
    if manifest_sha256 is not None and receipt.get("artifact_manifest_sha256") != manifest_sha256:
        errors.append("artifact_manifest_sha256 与交付 manifest_sha256 不一致")
    if task_ids is not None:
        got = receipt.get("task_ids")
        if not isinstance(got, list) or set(got) != {str(t) for t in task_ids}:
            errors.append("task_ids 与执行组不一致")
    for key in ("git_commit_sha", "git_tree_sha", "integration_base"):
        if not _HEX40.match(str(receipt.get(key) or "")):
            errors.append(f"{key} 必须是 40 位小写十六进制提交/树哈希")
    for key in ("evidence_sha256", "artifact_manifest_sha256"):
        if not _HEX64.match(str(receipt.get(key) or "")):
            errors.append(f"{key} 必须是 64 位小写十六进制 sha256")
    summary = receipt.get("verification_summary")
    checks: List[Dict[str, Any]] = []
    if not isinstance(summary, dict):
        errors.append("verification_summary 必须是对象")
    else:
        raw_checks = summary.get("checks")
        if not isinstance(raw_checks, list) or not raw_checks:
            errors.append("verification_summary.checks 必须是非空列表")
        else:
            checks = [dict(c) for c in raw_checks if isinstance(c, dict)]
            for i, chk in enumerate(raw_checks):
                if not isinstance(chk, dict) or chk.get("status") != "PASS":
                    errors.append(f"verification_summary.checks[{i}].status 必须为 PASS")
                elif not str(chk.get("name") or "").strip() or not str(chk.get("evidence_ref") or "").strip():
                    errors.append(f"verification_summary.checks[{i}] name/evidence_ref 必须非空")
            total, passed = summary.get("total"), summary.get("passed")
            failed, skipped = summary.get("failed"), summary.get("skipped")
            if not all(type(v) is int and v >= 0 for v in (total, passed, failed, skipped)):
                errors.append("verification_summary 计数必须是非负整数")
            else:
                if failed != 0:
                    errors.append("存在失败的自检项，不能以委托回执交付")
                if skipped != 0:
                    errors.append("委托回执不允许 skipped > 0（自检项必须全部实际执行）")
                if total != passed + failed + skipped or total != len(raw_checks):
                    errors.append("verification_summary.total 与 checks 数量不一致")
    if not isinstance(verification_evidence, dict):
        errors.append("交付 payload 必须携带 verification_evidence 对象")
    else:
        if verification_evidence.get("checks") != checks:
            errors.append("verification_evidence.checks 与回执 verification_summary.checks 不一致")
        if _HEX64.match(str(receipt.get("evidence_sha256") or "")):
            if stable_json_sha256(verification_evidence) != receipt["evidence_sha256"]:
                errors.append("evidence_sha256 与 verification_evidence 摘要不一致")
    return {"valid": not errors, "errors": errors}
