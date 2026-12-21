"""Input fingerprints for executable items and validated overlay revisions."""

from __future__ import annotations

from se_contracts.context import pack_task_context
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError

CONTEXT_INPUTS = (
    "requirement",
    "discipline_global_constraints",
    "gdd_module",
    "state_event_contract",
    "asset_schema",
    "canon_entries",
    "adr_entries",
    "reference_images",
    "reuse_references",
    "writable_paths",
    "acceptance_criteria",
    "system_interaction_matrix",
)


def source_input(session, bundle, task, external, *, published_plan=None):
    context = pack_task_context(session, bundle, task, published_plan=published_plan)
    return stable_json_sha256(
        {
            "context": {key: context.get(key) for key in CONTEXT_INPUTS},
            "technical_profile": session.tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"}),
            "external": {
                tid: {
                    "commit": session.tasks[tid].last_commit,
                    "artifacts": [item.model_dump(mode="json") for item in session.tasks[tid].artifacts],
                }
                for tid in external
            },
        }
    )


def fingerprint_items(group):
    """Hash both dependency topology and the inputs inherited from each predecessor."""
    items = group["items"]
    fingerprints = {}

    def fingerprint(tid):
        if tid not in fingerprints:
            item = items[tid]
            fingerprints[tid] = stable_json_sha256(
                {
                    "task_id": tid,
                    "source_input": item.get("source_input"),
                    "write_scope": item["write_scope"],
                    "criteria": item["acceptance_criteria"],
                    "rigidity": item["rigidity"],
                    **({"sampled": item["sampled"]} if "sampled" in item else {}),
                    "upstream_groups": group["manifest"]["groups"][0]["depends_on"],
                    "upstream_receipts": group["upstream"],
                    "prerequisites": {dep: fingerprint(dep) for dep in item["depends_on"]},
                }
            )
        return fingerprints[tid]

    for tid in items:
        fingerprint(tid)
    return fingerprints


def artifact_input(group, item):
    return stable_json_sha256(
        {
            "input": item.get("input_fingerprint"),
            "artifacts": {
                dep: {key: group["items"][dep]["versions"][-1][key] for key in ("version", "sha256")}
                for dep in item["depends_on"]
            },
        }
    )


def edit_overlay(plan, body):
    kind, operation = body.get("kind"), body.get("operation")
    upstream, follower = body.get("upstream"), body.get("downstream")
    if not (isinstance(upstream, str) and isinstance(follower, str) and upstream != follower):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "运行期依赖需要两个不同的有效节点。")
    if kind not in ("group", "task") or operation not in ("add", "remove"):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "请选择增删组或组内任务依赖。")
    groups = plan["groups"]
    if kind == "group":
        valid = upstream in groups and follower in groups
        exists = valid and upstream in groups[follower]["depends_on"]
    else:
        valid = any({upstream, follower}.issubset(entry["task_ids"]) for entry in groups.values())
        exists = valid and upstream in plan["task_edges"][follower]
    if not valid:
        raise OrchestratorError(
            "ERR_EXEC_CONFLICT",
            "任务依赖只能在同一执行组内修改。" if kind == "task" else "组依赖引用了未知执行组。",
        )
    overlays = {category: [list(edge) for edge in edges] for category, edges in plan["overlays"].items()}
    edge = [upstream, follower]
    if operation == "add" and not exists:
        overlays[kind].append(edge)
    elif operation == "remove" and edge in overlays[kind]:
        overlays[kind].remove(edge)
    else:
        raise OrchestratorError("ERR_EXEC_CONFLICT", "依赖已存在或属于基础编排，不能执行此修改。")
    overlays[kind].sort()
    return overlays
