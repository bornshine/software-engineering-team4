"""Delta validation, replanning, selective rework carryover, E1 dispatch, CCR, and group packaging mixin."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from contextlib import closing
from uuid import uuid4

from se_contracts.hashing import delivery_index_matches, delivery_index_sha256, stable_json_sha256
from se_contracts.integration import INTEGRATION_OWNER_EXECUTION, INTEGRATION_OWNER_ORCHESTRATOR, TOTAL_EVENT_SOURCE
from se_contracts.protocol import IntegrationError
from se_contracts.release_plan import is_xintegr_task
from se_contracts.schemas import OrchestratorError, TaskKind, TaskStatus
from se_contracts.write_scope import is_path_allowed

from .config import DISCIPLINES
from .integ_runtime import (
    enrich_context as _enrich_integ_context,
    is_integ_task,
    write_scope_for as _integ_write_scope,
)
from .revision import artifact_input, edit_overlay, fingerprint_items, source_input
from .rework import downstream, impacted
from ._service_helpers import (
    _feedback_list,
    blockers,
    group_disciplines,
    progress,
    require,
)
from ._service_prompts import INTERFACE_VERSION, _svc

logger = logging.getLogger("execution_plane.service")


class _ServiceDispatchMixin:
    """Group dispatch, delta/replan, selective rework carryover, CCR submission, and packaging."""

    def validate_delta(self, session, bundle, graph):
        prospective = session.model_copy(update={"spec_version": graph.spec_version,
                                                 "parent_version": session.spec_version,
                                                 "tasks": {task.task_id: task for task in graph.tasks}})
        draft = self._draft(prospective, bundle)
        plan = None
        if self.database.exists():
            with closing(self._connect()) as db:
                plan = self._load(db, (session.project_id, session.spec_version))
        if draft["template"]:
            owned = {tid for entry in (plan or {}).get("groups", {}).values() for tid in entry["task_ids"]}
            for entry in draft["groups"].values():
                for tid in entry["task_ids"]:
                    task = session.tasks.get(tid)
                    if task and tid not in owned and (task.history or task.state not in (TaskStatus.PENDING, TaskStatus.READY)):
                        raise OrchestratorError("ERR_EXEC_CONFIG", f"目标规格不能接管原编排器已处理的任务 {tid}。")
        if (plan and draft["groups"] and self.integration_owner == INTEGRATION_OWNER_ORCHESTRATOR
                and self.e8_adapter is not None and self.workspace_mgr is not None):
            try:
                self.e8_adapter.check_delta_workspace(self.workspace_mgr, session)
            except IntegrationError as exc:
                raise OrchestratorError("ERR_EXEC_CONFLICT", str(exc), exc.evidence) from exc
        return draft

    def delta_reacceptance(self, session, draft):
        if not draft["groups"] or not self.database.exists():
            return None
        with closing(self._connect()) as db:
            plan = self._load(db, (session.project_id, session.spec_version))
        if not plan:
            return None
        active = self._confirmed_active(session, plan)
        new_execution_ids = {tid for entry in draft["groups"].values() for tid in entry["task_ids"]}
        return {tid for gid in active for tid in plan["groups"][gid]["task_ids"] if tid in new_execution_ids and
                session.tasks[tid].last_commit == active[gid]["candidate_commit"]}

    @staticmethod
    def _module(group):
        return group["manifest"]["groups"][0]["gdd_ref"]

    def _historical_packages(self, db, key, group):
        module = self._module(group)
        yield from group.get("revoked_deliveries", [])
        for (state,) in db.execute("SELECT state FROM execution_plans WHERE project_id=? AND spec_version<>?", key):
            for past in json.loads(state)["dispatched"].values():
                if self._module(past) != module or not group["items"].keys() & past["items"].keys():
                    continue
                receipt = past["delivery"]
                if receipt and receipt["status"] == "MILESTONE_ACTIVE":
                    yield receipt
                yield from past.get("revoked_deliveries", [])

    def _carry_delta(self, db, key, session, bundle, plan, group):
        if not session.parent_version or not bundle.diff_summary:
            return
        previous = self._load(db, (key[0], session.parent_version))
        if not previous:
            return
        group["carried_from_spec"] = session.parent_version
        old = next((past for past in previous["dispatched"].values() if self._module(past) == self._module(group)
                    and group["items"].keys() & past["items"].keys()), None)
        if not old:
            return
        unchanged = set(bundle.diff_summary.changes.unchanged_ids)
        remaining = set(group["items"])
        reused = set()
        while remaining:
            for tid in sorted(remaining):
                item = group["items"][tid]
                if remaining.intersection(item["depends_on"]):
                    continue
                remaining.remove(tid)
                past = old["items"].get(tid)
                if not past:
                    continue
                item.update({field: past[field] for field in ("god_reject_count", "machine_gap_count", "reject_round",
                                                              "round_rejects", "blocking_history") if field in past})
                item["carried_from_version"] = session.parent_version
                block = past.get("blocking")
                if block and not block.get("resolved_at"):
                    item.setdefault("blocking_history", []).append({**block, "superseded_by_spec": key[1]})
                if (item["req_id"] in unchanged and past["state"] == "APPROVED"
                        and past.get("input_fingerprint") == item["input_fingerprint"]
                        and reused.issuperset(item["depends_on"]) and past["versions"][-1].get("input_sha256")
                        == artifact_input(group, item)):
                    item["versions"] = list(past["versions"])
                    self._transition(db, key, group, item, "APPROVED", "orchestrator", carried_from_version=session.parent_version)
                    reused.add(tid)
        summary = plan["last_revision"]
        if summary.get("from_spec_version") == session.parent_version:
            summary["reused_ids"] = sorted(set(summary["reused_ids"]) | reused)
            summary["dirty_ids"] = sorted(set(summary["dirty_ids"]) | (group["items"].keys() - reused))

    @staticmethod
    def _ownership_blocker(session, entries, *, ignore_task_ids=None):
        ignored = set(ignore_task_ids or ())
        conflicts = sorted({
            tid for entry in entries for tid in entry["task_ids"]
            if tid not in ignored
            and (session.tasks[tid].state not in (TaskStatus.PENDING, TaskStatus.READY) or session.tasks[tid].history)
        })
        if conflicts:
            return {"task_ids": conflicts, "message": f"源任务 {'、'.join(conflicts)} 已由原编排器处理，保留其工程产物和状态。"}
        return None

    def _hydrate_carried_reused_items(
        self,
        db,
        key,
        session,
        bundle,
        plan,
        group,
        carried_reused_tasks,
        *,
        full_group_reused: bool = False,
    ):
        """Hydrate verified cross-version reused items into APPROVED state on L3.

        Verifies every declared file's SHA-256 against either the parent version's
        MERGED TotalMerger Git repo or parent execution_plans MILESTONE_ACTIVE
        artifacts. Never marks an item APPROVED on hash mismatch or unmerged source:
        raises ERR_EXEC_CONFLICT when ``full_group_reused=True`` (so L2 falls back
        to dirty rerun), or leaves the item QUEUED in a half-reused group.
        """
        import base64 as _b64

        if not isinstance(carried_reused_tasks, dict) or not carried_reused_tasks:
            return [], {}
        blob_store = getattr(self.remote, "blob_store", None)
        merger = self._get_total_merger() if hasattr(self, "_get_total_merger") else None
        hydrated_ids = []
        hydrated_artifacts = {}

        for tid, cred in sorted(carried_reused_tasks.items()):
            item = (group.get("items") or {}).get(tid)
            if not isinstance(item, dict) or not isinstance(cred, dict):
                continue
            from_spec = str(cred.get("from_spec_version") or session.parent_version or "").strip()
            file_hashes = cred.get("file_hashes") if isinstance(cred.get("file_hashes"), dict) else {}
            if not from_spec or from_spec == key[1] or not file_hashes:
                if full_group_reused:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", f"复用任务 {tid} 缺少有效父版本或文件哈希凭证。")
                continue

            verified_blobs = None
            source_gid = str(cred.get("source_group_id") or group["group_id"])
            last_error = ""

            # Source 1: Parent TotalMerger MERGED repo (authoritative in execution mode).
            if merger is not None and hasattr(merger, "read_parent_verified_blobs"):
                try:
                    blobs, _commit, _vmode = merger.read_parent_verified_blobs(
                        key[0],
                        from_spec,
                        source_group_id=source_gid,
                        candidate_commit=cred.get("candidate_commit"),
                        file_hashes=file_hashes,
                        allowed_scope=item["write_scope"],
                    )
                    verified_blobs = blobs
                except IntegrationError as exc:
                    last_error = str(exc)
                    if self.integration_owner == INTEGRATION_OWNER_EXECUTION:
                        if full_group_reused:
                            raise OrchestratorError("ERR_EXEC_CONFLICT", f"复用基线校验失败 ({tid}): {last_error}") from exc
                        continue

            # Source 2: Parent SQLite execution_plans (MILESTONE_ACTIVE delivery) fallback.
            if verified_blobs is None:
                previous = self._load(db, (key[0], from_spec))
                if previous:
                    past_group = (previous.get("dispatched") or {}).get(source_gid)
                    if past_group is None:
                        past_group = next(
                            (
                                pg for pg in (previous.get("dispatched") or {}).values()
                                if tid in (pg.get("items") or {})
                            ),
                            None,
                        )
                    past_delivery = (past_group or {}).get("delivery") or {}
                    past_item = ((past_group or {}).get("items") or {}).get(tid) or {}
                    past_versions = past_item.get("versions") or []
                    if (
                        past_delivery.get("status") == "MILESTONE_ACTIVE"
                        and past_item.get("state") == "APPROVED"
                        and past_versions
                    ):
                        past_files = {
                            str(f.get("path")): f
                            for f in (past_versions[-1].get("files") or [])
                            if isinstance(f, dict) and f.get("path")
                        }
                        candidate_blobs = {}
                        ok_all = True
                        for rel_path, expected_sha in sorted(file_hashes.items()):
                            norm_path = str(rel_path).replace("\\", "/").lstrip("./")
                            f_entry = past_files.get(norm_path)
                            if f_entry is None or not is_path_allowed(norm_path, item["write_scope"]):
                                ok_all = False
                                last_error = f"父版本缺少复用文件或路径越界: {norm_path}"
                                break
                            raw = _svc().artifact_bytes(f_entry, blob_store=blob_store)
                            if hashlib.sha256(raw).hexdigest() != str(expected_sha):
                                ok_all = False
                                last_error = f"父版本复用文件哈希不匹配: {norm_path}"
                                break
                            candidate_blobs[norm_path] = raw
                        if ok_all and candidate_blobs:
                            verified_blobs = candidate_blobs

            if not verified_blobs:
                if full_group_reused:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        f"复用基线校验失败 ({tid}): {last_error or '父版本未合流或缺少匹配文件'}",
                    )
                continue

            files_payload = []
            files_map = {}
            for norm_path, raw in sorted(verified_blobs.items()):
                sha = hashlib.sha256(raw).hexdigest()
                files_map[norm_path] = sha
                try:
                    text_val = raw.decode("utf-8")
                    f_obj = {"path": norm_path, "sha256": sha, "bytes": len(raw), "text": text_val}
                except UnicodeDecodeError:
                    f_obj = {
                        "path": norm_path,
                        "sha256": sha,
                        "bytes": len(raw),
                        "base64": _b64.b64encode(raw).decode("ascii"),
                    }
                files_payload.append(f_obj)

            art_sha = stable_json_sha256(files_map)
            artifact = {
                "artifact_id": tid,
                "version": 1,
                "producer": "carried_baseline",
                "worker_mode": "carried",
                "verification_mode": str(cred.get("verification_mode") or "real"),
                "input_sha256": artifact_input(group, item),
                "files": files_payload,
                "sha256": art_sha,
                "bindings": [],
                "checks": [
                    {
                        "check_id": "CARRIED.BASELINE.HASH",
                        "result": "PASS",
                        "evidence": {
                            "from_spec_version": from_spec,
                            "candidate_commit": cred.get("candidate_commit"),
                        },
                    }
                ],
                "carried_from_version": from_spec,
            }
            item["versions"] = [artifact]
            item["state"] = "APPROVED"
            item["state_revision"] = max(1, int(item.get("state_revision") or 0) + 1)
            item["carried_from_version"] = from_spec
            item["claim"] = None
            hydrated_ids.append(tid)
            hydrated_artifacts[tid] = artifact

        return hydrated_ids, hydrated_artifacts

    @staticmethod
    def _pin_upstream(group, active):
        manifest_entry = group["manifest"]["groups"][0]
        upstream = {
            gid: {field: active[gid][field] for field in ("package_sha256", "candidate_commit", "milestone_id")}
            for gid in manifest_entry["depends_on"]
        }
        if upstream != group["upstream"]:
            group["upstream"] = manifest_entry["approved_upstream"] = upstream
            for tid, fingerprint in fingerprint_items(group).items():
                group["items"][tid]["input_fingerprint"] = fingerprint

    def _replan(self, db, key, session, bundle, plan, draft, body):
        require(type(body.get("plan_revision")) is int and body["plan_revision"] == plan["revision_seq"]
                and body.get("graph_sha256") == plan["graph_sha256"], "执行计划版本已变化，请刷新后重试。")
        revised = _svc().build_execution_plan(session, bundle, template=self._template(session), overlays=edit_overlay(draft, body),
                                       grouping_projection=draft.get("grouping_projection"))
        revised["revision_seq"] = plan["revision_seq"] + 1
        old_edges, new_edges = draft["task_edges"], revised["task_edges"]
        affected = {gid for gid, entry in revised["groups"].items()
                    if entry != draft["groups"][gid] or any(old_edges[tid] != new_edges[tid] for tid in entry["task_ids"])}
        downstream_groups = set()
        for graph in (draft, revised):
            children = {gid: [other for other, row in graph["groups"].items() if gid in row["depends_on"]]
                        for gid in graph["groups"]}
            for gid in affected:
                downstream_groups.update(downstream(gid, children))
        changed_groups = affected | downstream_groups
        active = self._confirmed_active(session, plan)
        groups = plan["dispatched"]
        for gid in changed_groups & groups.keys():
            group = groups[gid]
            delivery = group["delivery"] or {}
            require(delivery.get("status") != "MILESTONE_ACTIVE" and not delivery.get("promotion_pending")
                    and not group.get("abandoned"), f"{gid} 已生效、正在发布或已终止，不能更改其输入。")
            require(group["baseline"] == _svc().integration_baseline(session), f"{gid} 技术基线已变化。")

        summary = {"from_revision": plan["revision_seq"], "to_revision": revised["revision_seq"],
                   "kind": body["kind"], "operation": body["operation"], "upstream": body["upstream"],
                   "downstream": body["downstream"], "affected_groups": sorted(changed_groups),
                   "reused_ids": [], "dirty_ids": [], "revoked_claim_ids": [], "retained_claim_ids": []}
        for gid, group in groups.items():
            if gid not in changed_groups:
                summary["retained_claim_ids"].extend(tid for tid, item in group["items"].items() if item["claim"])
                summary["reused_ids"].extend(tid for tid, item in group["items"].items() if item["state"] == "APPROVED")
                continue
            target = self._dispatch(session, bundle, revised, revised["groups"][gid], active)
            target["manifest"]["authorization_id"] = group["manifest"]["authorization_id"]
            if group.get("pending_review"):
                self._emit(db, key, group, "rework_review_invalidated", {
                    "review_id": group["pending_review"]["review_id"], "plan_revision": revised["revision_seq"],
                })
            self._invalidate_candidate(db, key, group)
            group.update(manifest=target["manifest"], upstream=target["upstream"], pending_review=None)
            group["state_revision"] += 1
            for tid, item in group["items"].items():
                fresh = target["items"][tid]
                reusable = gid not in downstream_groups and item.get("input_fingerprint") == fresh["input_fingerprint"]
                if reusable and item["state"] == "APPROVED":
                    reusable = item["versions"][-1].get("input_sha256") == artifact_input(group, item)
                for field in ("source_input", "input_fingerprint", "depends_on", "downstream_intra", "downstream_inter"):
                    if field in fresh:
                        item[field] = fresh[field]
                if reusable:
                    if item["state"] == "APPROVED":
                        summary["reused_ids"].append(tid)
                    if item["claim"]:
                        summary["retained_claim_ids"].append(tid)
                    continue
                summary["dirty_ids"].append(tid)
                if item["claim"]:
                    summary["revoked_claim_ids"].append(tid)
                item["claim"] = None
                target_state = "WAITING_DISPOSITION" if item["state"] == "WAITING_DISPOSITION" else "QUEUED"
                self._transition(db, key, group, item, target_state, "orchestrator", plan_revision=revised["revision_seq"])
            for row in progress(group):
                group["snapshot_seq"] += 1
                self._emit(db, key, group, "part_completed", {**row, "snapshot_seq": group["snapshot_seq"]})

        plan.update(revised, last_revision=summary)
        for group in groups.values():
            for item in group["items"].values():
                block = item.get("blocking")
                if block and not block.get("resolved_at"):
                    affected_items, affected_tasks, affected_groups = impacted(plan, session, group, item)
                    block.update(affected_items=affected_items, affected_tasks=affected_tasks, affected_groups=affected_groups)
        self._emit(db, key, None, "execution_plan_revised", summary, "orchestrator", "human_director")
        self._report_capacity(db, key, plan, self._capacity(db, session, plan), session=session)
        return plan

    def _require_unowned_tasks(self, session, entries, *, ignore_task_ids=None):
        blocker = self._ownership_blocker(session, entries, ignore_task_ids=ignore_task_ids)
        if blocker:
            raise OrchestratorError("ERR_EXEC_CONFLICT", blocker["message"], {"task_ids": blocker["task_ids"]})

    @staticmethod
    def _redispatchable_group(group) -> bool:
        """Whether an existing authorization may be replaced by a fresh E1 dispatch.

        Only reworkable/rejected groups qualify; active, delivered, accepted,
        milestone-active, abandoned or pending-review groups still conflict.
        """
        if not isinstance(group, dict) or group.get("abandoned") or group.get("pending_review"):
            return False
        delivery = group.get("delivery") or {}
        status = delivery.get("status") if isinstance(delivery, dict) else None
        if status == "MILESTONE_ACTIVE" and (delivery.get("e8_audit") or {}).get("status") == "TECH_REJECTED":
            return True
        if status in {"MILESTONE_ACTIVE", "TECH_ACCEPTED", "DELIVERED", "DELIVERED_TO_E8"}:
            return False
        if status in {"TECH_REJECTED", "REWORK_REQUESTED"}:
            return True
        if group.get("candidate"):
            return False
        items = group.get("items") or {}
        active_states = {"EXECUTING", "SUBMITTED", "SCREENING", "PENDING_GOD", "WAITING_DISPOSITION"}
        if any(item.get("state") in active_states for item in items.values()):
            return False
        if group.get("revoked_deliveries") or group.get("cancelled_inflight") or group.get("release_rework_receipt"):
            return True
        return any(item.get("state") in {"REJECTED_BY_GOD", "SCREEN_REJECTED"} for item in items.values())

    @staticmethod
    def _rework_scope(old_group, directive=None):
        """Resolve the L3 items that must be re-produced by a selective rework.

        The orchestrator (v6.3) sends ``rework_directive.failed_task_ids`` and
        only re-dispatches the failed subset.  We extend that seed set with
        the in-group dependency closure (including derived landing items) so
        an approved sibling is not invalidated, while anything that consumes a
        failed artifact inside the same group is still regenerated.

        Returns ``None`` only when no trustworthy scope is available, meaning
        the legacy "reset the whole group" behaviour must be kept.
        """
        items = old_group.get("items") or {}
        raw = directive if isinstance(directive, dict) else {}
        raw_ids = raw.get("failed_task_ids", raw.get("task_ids"))
        directive_present = isinstance(directive, dict) and (
            "failed_task_ids" in directive or "task_ids" in directive
        )
        seeds = {
            str(tid) for tid in (raw_ids if isinstance(raw_ids, (list, tuple, set)) else [])
            if isinstance(tid, str) and tid in items
        }
        if directive_present and not seeds:
            # A directive that names only unknown items is malformed/stale;
            # never silently substitute an older receipt for it.
            return None
        if not seeds:
            # Local coordinator dispatches may not carry rework_directive.
            # The stored E8 receipt is then the same authority the orchestrator
            # used: only trust it when it explicitly names failed task ids.
            delivery = old_group.get("delivery") or {}
            if isinstance(delivery, dict):
                delivery = delivery.get("e8_audit") or delivery
            failure = delivery.get("failure") if isinstance(delivery, dict) else None
            evidence = failure.get("evidence") if isinstance(failure, dict) else None
            if isinstance(delivery, dict) and delivery.get("status") == "TECH_REJECTED" and isinstance(evidence, dict):
                stored = evidence.get("failed_task_ids")
                seeds = {
                    str(tid) for tid in (stored if isinstance(stored, (list, tuple, set)) else [])
                    if isinstance(tid, str) and tid in items
                }
        if not seeds:
            return None
        children = {
            tid: [dep for dep in (item.get("downstream_intra") or []) if dep in items]
            for tid, item in items.items()
        }
        # Derived landing items are dependents of their source task and are
        # therefore already in downstream_intra; keeping the closure generic
        # also covers any future user-configurable deriver edge.
        scope = set(seeds)
        pending = list(seeds)
        while pending:
            current = pending.pop()
            for child in children.get(current, []):
                if child not in scope:
                    scope.add(child)
                    pending.append(child)
        return scope

    @staticmethod
    def _apply_rework_carryover(new_group, old_group, directive=None):
        """Selective rework carryover (v6.4).

        Legacy behaviour (no trustworthy scope): keep guidance/version history
        but reset every item.  With a scope from E1's rework_directive / the
        stored E8 failure, only failed items and their in-group dependents are
        reset; previously APPROVED siblings keep state and artifact versions,
        so the orchestrator's "re-dispatched subset" does not turn back into a
        full-group re-production inside L3.
        """
        old_manifest = old_group.get("manifest") or {}
        old_auth = old_manifest.get("authorization_id")
        superseded = list(old_group.get("superseded_authorizations") or [])
        if old_auth and old_auth not in superseded:
            superseded.append(old_auth)
        new_group["superseded_authorizations"] = superseded
        new_group["authorization_epoch"] = int(old_group.get("authorization_epoch") or 1) + 1
        old_items = old_group.get("items") or {}
        rework_scope = _svc().ExecutionService._rework_scope(old_group, directive)
        preserved_ids: set[str] = set()
        old_delivery = old_group.get("delivery") or {}
        old_delivery = old_delivery.get("e8_audit") or old_delivery
        e8_updated: set[str] = set()
        if (
            isinstance(old_delivery, dict)
            and old_delivery.get("status") == "TECH_REJECTED"
            and isinstance(old_delivery.get("failure"), dict)
        ):
            e8_updated = _svc()._inject_e8_failure_feedback(new_group, old_delivery["failure"])

        for tid, item in (new_group.get("items") or {}).items():
            old_item = old_items.get(tid)
            if not isinstance(old_item, dict):
                continue
            if (rework_scope is not None and tid not in rework_scope
                    and old_item.get("state") == "APPROVED"):
                # Keep the already accepted sibling exactly as approved under
                # the superseded authorization; only rebind group epoch/auth.
                for field in ("state", "state_revision", "generation", "versions",
                              "god_reject_count", "machine_gap_count",
                              "autorun_retry_count", "last_approval",
                              "model_escalation_events"):
                    if field in old_item:
                        item[field] = copy.deepcopy(old_item[field])
                item["claim"] = None
                item["feedback"] = _feedback_list(old_item.get("feedback"))
                item["guidance_notes"] = _feedback_list(old_item.get("guidance_notes"))
                item.pop("last_ai_error", None)
                preserved_ids.add(tid)
                continue
            if tid not in e8_updated and old_item.get("state") != "APPROVED":
                feedback = _feedback_list(old_item.get("feedback"))
                if feedback:
                    merged = _feedback_list(item.get("feedback"))
                    for entry in feedback:
                        if entry not in merged:
                            merged.append(entry)
                    item["feedback"] = merged
            old_guidance = _feedback_list(old_item.get("guidance_notes"))
            if old_guidance:
                guidance = _feedback_list(item.get("guidance_notes"))
                for entry in old_guidance:
                    if entry not in guidance:
                        guidance.append(entry)
                item["guidance_notes"] = guidance
            versions = old_item.get("versions")
            if isinstance(versions, list) and versions:
                item["versions"] = list(versions)
            item["autorun_retry_count"] = 0
        new_group["rework_scope"] = {
            "task_ids": sorted(rework_scope) if rework_scope is not None else sorted(old_items),
            "preserved_task_ids": sorted(preserved_ids),
            "mode": "selective" if rework_scope is not None else "legacy_full_reset",
        }
        return new_group

    @staticmethod
    def _v6_prompt_text(group, item, *, is_tech=False, review=False) -> str:
        """v6 substeps/acceptance_focus/quality text for produce/review prompts."""
        v6 = group.get("v6") if isinstance(group, dict) else None
        if not v6:
            return ""
        from .total_adapter import group_prompt_text
        text = group_prompt_text(
            v6, item.get("source_task_id") or item.get("task_id"), is_tech=is_tech
        )
        if text and review:
            text += " 审校时逐项核对 acceptance_focus 与质量档位裁剪口径；契约符号被删除/改名判 FAIL。"
        return text

    def _apply_v6_directives(self, group, v6, session):
        """Persist parsed v6 directives on the group + prompt notes per item."""
        if not v6:
            return None
        from .total_adapter import resolve_delegation, task_prompt_notes
        v6["delegation"] = resolve_delegation(v6, self.delegation_target_branch)
        group["v6"] = v6
        for tid, item in (group.get("items") or {}).items():
            source_task = session.tasks.get(item.get("source_task_id") or tid)
            notes = task_prompt_notes(
                v6, item.get("source_task_id") or tid,
                is_tech=bool(source_task and source_task.kind == TaskKind.TECH),
            )
            if not notes:
                continue
            guidance = _feedback_list(item.get("guidance_notes"))
            feedback = _feedback_list(item.get("feedback"))
            for note in notes:
                if note not in guidance:
                    guidance.append(note)
                if note not in feedback:
                    feedback.append(note)
            item["guidance_notes"] = guidance
            item["feedback"] = feedback
        return v6

    @staticmethod
    def _merge_guidance_notes(group, attachment):
        """Merge L2 guidance_notes delivered in an E1 grant into L3 item feedback/guidance."""
        if not isinstance(attachment, dict):
            return
        contexts = attachment.get("task_contexts")
        contexts = contexts if isinstance(contexts, dict) else {}
        fallback_notes = attachment.get("guidance_notes")
        for tid, item in (group.get("items") or {}).items():
            ctx = contexts.get(tid)
            notes = ctx.get("guidance_notes") if isinstance(ctx, dict) else None
            if notes is None:
                notes = fallback_notes
            notes = _feedback_list(notes)
            if not notes:
                continue
            guidance = _feedback_list(item.get("guidance_notes"))
            feedback = _feedback_list(item.get("feedback"))
            for note in notes:
                if note not in guidance:
                    guidance.append(note)
                if note not in feedback:
                    feedback.append(note)
            item["guidance_notes"] = guidance
            item["feedback"] = feedback

    @staticmethod
    def _dispatch(session, bundle, plan, entry, active):
        group_id = entry["group_id"]
        source_ids = set(entry["task_ids"])
        sources = [session.tasks[tid] for tid in entry["task_ids"]]
        program_ids = [task.task_id for task in sources if task.kind == TaskKind.SYS]
        upstream = {
            gid: {key: active[gid][key] for key in ("package_sha256", "candidate_commit", "milestone_id")}
            for gid in entry["depends_on"] if gid in active
        }
        items = {}
        for task in sources:
            discipline = DISCIPLINES[task.kind]
            policy = entry.get("item_policies", {}).get(task.task_id, {})
            rigidity = policy.get("rigidity", "RIGID" if task.kind in (TaskKind.ART, TaskKind.AUD) else "AUTO")
            landing = policy.get("landing", "required" if task.kind == TaskKind.NAR else "none")
            ctx = _svc().pack_task_context(session, bundle, task, published_plan=plan.get("published_plan"))
            if is_integ_task(task.task_id):
                _enrich_integ_context(ctx, session, bundle)
                # 联调写域按引擎定版：计划/模板/任务记录可能仍带 HTML 写域，
                # Godot 项目必须在派发处覆盖为 Godot 写域（静态门同口径）。
                policy = {**policy, "write_scope": _integ_write_scope(
                    getattr(session.tech_profile, "engine_plugin_id", None))}
            guidance = _feedback_list(ctx.get("guidance_notes"))
            items[task.task_id] = {
                "task_id": task.task_id, "req_id": task.req_id, "title": task.title,
                "discipline": discipline, "rigidity": rigidity, "source_task_id": task.task_id,
                "depends_on": [dep for dep in plan["task_edges"][task.task_id] if dep in source_ids],
                "source_input": source_input(session, bundle, task, entry["external_tasks"],
                                             published_plan=plan.get("published_plan")),
                "write_scope": policy.get("write_scope") or task.writable_paths, "acceptance_criteria": ctx["acceptance_criteria"],
                "guidance_notes": guidance, "feedback": list(guidance),
                "downstream_inter": sorted(t.task_id for t in session.tasks.values()
                                           if not is_xintegr_task(t.task_id) and t.task_id not in source_ids
                                           and task.task_id in plan["task_edges"][t.task_id]),
            }
            if rigidity == "SAMPLE":
                value = stable_json_sha256([session.project_id, session.spec_version, group_id,
                                            task.task_id, entry["sample_seed"]])
                items[task.task_id]["sampled"] = int(value, 16) % 100 < entry["sample_rates"][discipline]
            if landing != "required":
                continue
            landing_id = f"SYS-LND-{task.task_id}"
            items[task.task_id]["landing"] = {"task_id": landing_id}
            items[landing_id] = {
                "task_id": landing_id, "req_id": task.req_id, "title": "内容落地与运行时索引",
                "discipline": "system", "rigidity": "AUTO", "source_task_id": task.task_id,
                "derived": True, "depends_on": [*program_ids, task.task_id],
                "write_scope": [f"game/data/landings/{task.task_id.lower()}/"],
                "acceptance_criteria": [{"ac_id": f"{landing_id}-AC1", "text": (
                    "运行时索引引用本组已批准的叙事文件及版本。" if task.kind == TaskKind.NAR
                    else "运行时索引引用本组已批准的内容文件及版本。") }],
                "downstream_inter": [],
            }
        for item in items.values():
            item["downstream_intra"] = [other["task_id"] for other in items.values()
                                        if item["task_id"] in other["depends_on"]]
        manifest = {
            "schema_version": "exec_task_manifest/v2",
            "interface_version": INTERFACE_VERSION,
            "project_id": session.project_id,
            "spec_version": session.spec_version,
            "authorization_id": str(uuid4()),
            "revision_seq": plan["revision_seq"],
            "graph_sha256": plan["graph_sha256"],
            "grouping_rule": {"basis": "GDD_MODULE", "max_items": plan.get("max_items", 60)},
            "groups": [{"group_id": group_id, "disciplines_present": group_disciplines(entry),
                        "sample_rates": entry.get("sample_rates", {}), "sample_seed": entry.get("sample_seed", 0), "gdd_ref": entry["gdd_ref"],
                        "depends_on": entry["depends_on"], "approved_upstream": upstream,
                        "checkpoint": entry["checkpoint"], "business_milestones": entry["business_milestones"]}],
            "tasks": [{**{k: v for k, v in item.items() if k != "write_scope"}, "group_id": group_id}
                      for item in items.values()],
        }
        if plan.get("template"):
            manifest["template"] = plan["template"]
        group = {
            "group_id": group_id, "manifest": manifest, "baseline": _svc().integration_baseline(session),
            "checkpoint": entry["checkpoint"], "upstream": upstream,
            "snapshot_seq": 0, "state_revision": 1, "candidate": None, "delivery": None,
            "items": {tid: {**item, "state": "QUEUED", "state_revision": 0, "generation": 0,
                            "versions": [], "claim": None,
                            "feedback": _feedback_list(item.get("feedback")),
                            "god_reject_count": 0, "machine_gap_count": 0, "autorun_retry_count": 0}
                      for tid, item in items.items()},
        }
        for tid, fingerprint in fingerprint_items(group).items():
            group["items"][tid]["input_fingerprint"] = fingerprint
        return group

    @staticmethod
    def _criteria_change_pending(group, task_id=None):
        if not task_id:
            return False
        return any(row.get("status") in {"AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2"}
                   and (row.get("request") or {}).get("task_id") == task_id
                   for row in (group.get("criteria_change_requests") or {}).values())

    @staticmethod
    def _pending_criteria_changes(group):
        pending = []
        for rid, row in (group.get("criteria_change_requests") or {}).items():
            if row.get("status") not in {"AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2"}:
                continue
            request = row.get("request") or {}
            pending.append({
                "request_id": rid, "task_id": request.get("task_id"),
                "ac_id": request.get("ac_id"),
                "change_type": request.get("change_type"),
                "status": row.get("status"),
                "request_sha256": row.get("request_sha256"),
                "submitted_at": row.get("submitted_at"),
            })
        return sorted(pending, key=lambda item: str(item.get("request_id")))

    def _submit_criteria_change_request(self, db, key, plan, group, body):
        from se_contracts.acceptance_contract import validate_change_request

        self._require_not_paused_or_revoked(plan, "提交 CCR")
        request = body.get("request") or {}
        task_id = request.get("task_id") if isinstance(request, dict) else None
        binding = group.get("acceptance_binding") or {}
        require(binding and binding.get("plan_sha256") == plan.get("graph_sha256"),
                "此执行组沿用原授权，验收版本已改变，请由 L2 核对后提交。")
        validate_change_request(request, plan.get("published_plan"), task_id)
        item = group["items"].get(task_id) or {}
        require(item.get("source_task_id") == task_id and not item.get("derived"),
                "CCR 必须指向此授权下的生产任务。")
        require(body.get("expected_revision") == group["state_revision"] and not group.get("delivery"),
                "组已变化或已交付，无法在当前尝试提交 CCR。")
        versions = item.get("versions") or []
        version = versions[-1] if versions else {}
        require(version.get("version") == request["attempt"] and request["attempt_count"] <= len(versions),
                "CCR 尝试编号与已记录产物不符。")
        files = {file["path"]: file["sha256"] for file in version.get("files") or []}
        failed = {check.get("check_id") for check in version.get("checks") or []
                  if check.get("result") == "FAIL"}
        require(all(files.get(ref["path"]) == ref["sha256"] and ref["check_id"] in failed
                    for ref in request["evidence"]), "CCR 缺少对应当前失败检查的真实产物证据。")
        rows = group.setdefault("criteria_change_requests", {})
        digest = stable_json_sha256(request)
        known = rows.get(request["request_id"])
        require(known is None or known["request_sha256"] == digest, "CCR 编号已绑定其他内容。")
        if known is not None:
            return
        require(not self._criteria_change_pending(group, task_id), "该任务已有待裁决 CCR。")
        rows[request["request_id"]] = {
            "request": copy.deepcopy(request), "request_sha256": digest, "status": "AWAITING_DECISION",
            "submitted_at": _svc().utc_now_iso(),
        }
        group["state_revision"] += 1
        self._emit(db, key, group, "criteria_change_request",
                   {**rows[request["request_id"]], **group["acceptance_binding"],
                    "evidence_files": dict(files),
                    "failed_checks": sorted(failed)})

    def _candidate_matches(self, group, candidate):
        index = self._package_index(group)
        if "merge_revision" in candidate and "package_revision" not in candidate:
            if index.get("package_revision") != candidate["merge_revision"]:
                return False
            index.pop("package_revision", None)
        return delivery_index_matches(candidate, index)

    def _package_index(self, group):
        require(not blockers(group), "合流门未满足，仍有缺件、待批或阻塞。")
        blob_store = getattr(self.remote, "blob_store", None)
        index = {}
        paths = set()
        for item in group["items"].values():
            artifact = item["versions"][-1]
            files = {}
            # 旧授权联调写域可能仍是 HTML 版；候选校验按引擎写域并集放行。
            _scope = item["write_scope"]
            if is_integ_task(item["task_id"]):
                _scope = sorted(set(_scope) | set(_integ_write_scope("godot4-2d"))
                                | set(_integ_write_scope(None)))
            for file in artifact["files"]:
                path = file["path"]
                require(path not in paths and is_path_allowed(path, _scope), "候选包存在路径冲突或越界。")
                require(hashlib.sha256(_svc().artifact_bytes(file, blob_store=blob_store)).hexdigest() == file["sha256"], "候选包文件哈希无效。")
                paths.add(path)
                files[path] = file["sha256"]
            require(files and stable_json_sha256(files) == artifact["sha256"], "候选包产物摘要无效。")
            file_bases = {file["path"]: file["base_sha256"] for file in artifact["files"]
                          if "base_sha256" in file}
            index[item["task_id"]] = {
                "artifact_version": artifact["version"], "sha256": artifact["sha256"],
                "state_revision": item["state_revision"], "files": files, "checks": artifact["checks"],
                "verification_mode": artifact.get("verification_mode")
                or ("mock" if artifact.get("worker_mode") == "mock" or artifact.get("producer") == "deterministic_mock" else "real"),
                **({"file_base_sha256": file_bases} if file_bases else {}),
            }
        bindings = [binding for item in group["items"].values() for binding in item["versions"][-1]["bindings"]]
        for binding in bindings:
            source = index[binding["source_task_id"]]
            require(source["artifact_version"] == binding["source_version"] and source["sha256"] == binding["source_sha256"]
                    and all(source["files"].get(ref["path"]) == ref["sha256"] for ref in binding["references"]),
                    "落地索引引用了过期产物。")
        package = {"items": index, "bindings": bindings, "baseline": group["baseline"],
                   "manifest_sha256": stable_json_sha256(group["manifest"])}
        revision = group.get("package_revision", group.get("merge_revision"))
        if revision is not None:
            package["package_revision"] = revision
        return package

    def _tech_rejected(self, db, key, group, error, *, count=True):
        if count:
            group["machine_gap_count"] = group.get("machine_gap_count", 0) + 1
        delivery = group["delivery"]
        failure_payload = {"code": error.code, "detail": str(error), "evidence": error.evidence}
        delivery.update(status="TECH_REJECTED", failure=failure_payload, rejected_at=_svc().utc_now_iso())
        _svc()._inject_e8_failure_feedback(group, failure_payload)
        source = TOTAL_EVENT_SOURCE if self.integration_owner == INTEGRATION_OWNER_EXECUTION else "orchestrator"
        self._emit(db, key, group, "task_package_tech_result", delivery, source, source)

    def _verify_production_e8(self, session, bundle, plan, group):
        receipt = group["delivery"]
        if not self.e8_check_config:
            if receipt.get("production_evidence_required"):
                raise IntegrationError("E8_CHECK_CONFIG", "正式 E8 必须保留真实证据门配置。")
            return
        require(self.e8_adapter is not None, "独立执行层不负责 E8 证据校验。")
        scope = self.e8_adapter.replay_scope(plan, session, group)
        try:
            self.e8_adapter.verify_e8_checks(self.workspace_mgr, session, group, receipt, self.e8_check_config(session, bundle), scope)
        except (OSError, ValueError, OrchestratorError) as exc:
            raise IntegrationError("E8_CHECK_CONFIG", str(exc)) from exc

    def _group_action(self, db, key, plan, group, session, bundle, action, body, *, prepare_e8, checked_e8,
                      roster=None, checked_ai=None):
        require(not group.get("pending_review"), "请先确认待裁决的打回记录。")
        revision = body.get("expected_revision")
        require(type(revision) is int and group["state_revision"] == revision, "执行组已变化，请刷新后重试。")
        candidate = group["candidate"]
        delivery = group["delivery"]
        if action == "candidate":
            require(not candidate and not delivery, "当前组已生成候选包。")
            package = self._package_index(group)
            # Repack approved legacy bytes as a new version. Keep historical
            # versions immutable and rerun deterministic checks before merge AI.
            for item in group["items"].values():
                task = session.tasks.get(item.get("source_task_id", item["task_id"]))
                if item.get("derived") or not task or task.kind != TaskKind.SYS:
                    continue
                updated = copy.deepcopy(item["versions"][-1])
                if not _svc()._normalize_sys_artifact(task, bundle, updated, getattr(self.remote, "blob_store", None), session=session):
                    continue
                updated["version"] += 1
                checks = self._restore_deterministic_checks(
                    session, bundle, group, item, updated["files"], updated["bindings"], updated["version"])
                require(all(c["result"] == "PASS" for c in checks), "SYS 规范化后确定性检查失败。")
                for check in updated["checks"]:
                    if check["check_id"] == "AI.REVIEW.v1":
                        check.setdefault("evidence", {})["carried_from_version"] = updated["version"] - 1
                        checks.append(check)
                updated["checks"] = checks
                updated["created_at"] = _svc().utc_now_iso()
                item["versions"].append(updated)
                package = self._package_index(group)
            digest = delivery_index_sha256(package)
            if roster is not None:
                return {"prepared_ai": {"roster": roster, "group": group, "package": package,
                                        "package_sha256": digest, "budget": self._capacity(db, session, plan)["budget"]}}
            if checked_ai is not None:
                require(digest == checked_ai["package_sha256"], "候选包内容已变化，请重新合流。")
            candidate = {"candidate_id": str(uuid4()), "package_sha256": digest, **package,
                         **({"merge_ai": checked_ai["merge_ai"]} if checked_ai else {})}
            group["candidate"] = candidate
            self._emit(db, key, group, "candidate_ready", candidate)
        else:
            require(candidate and candidate["candidate_id"] == body.get("candidate_id")
                    and candidate["package_sha256"] == body.get("package_sha256"), "候选包版本或摘要已变化。")
            require(self._candidate_matches(group, candidate), "候选包资格已变化。")
            if action == "deliver":
                require(not delivery, "任务包已交付。")
                group["delivery"] = {**candidate, "status": "DELIVERED", "delivered_at": _svc().utc_now_iso()}
                pending_ccrs = self._pending_criteria_changes(group)
                if pending_ccrs:
                    group["delivery"]["pending_criteria_changes"] = pending_ccrs
                attachment = None
                if self.remote_role(session):
                    raw_artifacts = {tid: item["versions"][-1] for tid, item in group["items"].items()}
                    if getattr(self.remote, "blob_store", None) is not None:
                        raw_artifacts = _svc().externalize_package_artifacts(
                            {"items": raw_artifacts},
                            self.remote.blob_store,
                            force_external=bool(getattr(self.remote, "shared_blob_mode", False)),
                        )["items"]
                    attachment = {"artifacts": raw_artifacts}
                deliver_payload = dict(group["delivery"])
                pending_ccrs = self._pending_criteria_changes(group)
                if pending_ccrs:
                    deliver_payload["pending_criteria_changes"] = pending_ccrs
                self._emit(db, key, group, "task_package_delivered", deliver_payload,
                           actor="human_director", attachment=attachment)
            elif action == "receive":
                require(self.e8_adapter is not None, "E8 技术接收由编排层执行。")
                allowed = {"DELIVERED", "TECH_REJECTED"}
                if self.e8_check_config and delivery and delivery["status"] == "TECH_ACCEPTED" and not delivery.get("promotion_pending"):
                    try:
                        self._verify_production_e8(session, bundle, plan, group)
                    except IntegrationError:
                        allowed.add("TECH_ACCEPTED")
                require(delivery and delivery["status"] in allowed, "需要先由人类终验并交付，或既有证据已失效。")
                require(self.e8_check_config or not delivery.get("production_evidence_required"),
                        "正式 E8 必须保留真实证据门配置。")
                for field in ("candidate_commit", "candidate_tree", "integration_base", "verification", "accepted_at", "failure",
                              "tree_files", "managed_outputs", "check_version", "e8_evidence"):
                    delivery.pop(field, None)
                try:
                    if not self.e8_check_config or prepare_e8:
                        # Legacy E8 consumes a group instead of an artifact map.
                        review_group = copy.deepcopy(group)
                        for tid, artifact in self._total_artifacts(group, session, bundle).items():
                            review_group["items"][tid]["versions"][-1] = artifact
                    if not self.e8_check_config:
                        receipt = self.e8_adapter.prepare_package(self.workspace_mgr, session, bundle, review_group,
                                                                  self._historical_packages(db, key, group))
                    elif prepare_e8:
                        config = self.e8_check_config(session, bundle)
                        candidate_receipt = self.e8_adapter.prepare_package(self.workspace_mgr, session, bundle, review_group,
                                                                            self._historical_packages(db, key, group), formal=True)
                        candidate_receipt.update(candidate_id=delivery["candidate_id"], package_sha256=delivery["package_sha256"])
                        target = self.e8_adapter.e8_target(session, group, candidate_receipt, config,
                                                           self.e8_adapter.replay_scope(plan, session, group), uuid4().hex)
                        return {"prepared_e8": candidate_receipt, "target": target, "check_config": config}
                    else:
                        delivery["production_evidence_required"] = True
                        if isinstance(checked_e8, IntegrationError):
                            raise checked_e8
                        if not checked_e8:
                            raise IntegrationError("E8_EVIDENCE_STALE", "缺少本次正式验收的候选证据。")
                        receipt = checked_e8
                        if any(receipt[field] != delivery[field] for field in ("candidate_id", "package_sha256")):
                            raise IntegrationError("E8_EVIDENCE_STALE", "本次证据的任务包已变化。")
                        config = self.e8_check_config(session, bundle)
                        self.e8_adapter.verify_e8_checks(self.workspace_mgr, session, group, receipt, config,
                                                         self.e8_adapter.replay_scope(plan, session, group))
                        self.e8_adapter.verify_prepared_package(self.workspace_mgr, session, receipt)
                except IntegrationError as exc:
                    if self.e8_check_config:
                        delivery["production_evidence_required"] = True
                    self._tech_rejected(db, key, group, exc)
                except (OSError, ValueError, OrchestratorError) as exc:
                    if self.e8_check_config:
                        delivery["production_evidence_required"] = True
                    self._tech_rejected(db, key, group, IntegrationError("INTEG_IO", str(exc)))
                else:
                    delivery.update(status="TECH_ACCEPTED", accepted_at=_svc().utc_now_iso(), **receipt)
                    self._emit(db, key, group, "task_package_tech_result", delivery, "orchestrator", "orchestrator")
            elif action == "activate":
                require(delivery and delivery["status"] == "TECH_ACCEPTED", "技术接收完成后才可确认里程碑。")
                require(delivery["candidate_commit"] == body.get("integration_commit")
                        and delivery["integration_base"] == body.get("integration_base"),
                        "技术接收回执版本已变化。")
                approver = str(body.get("approved_by") or body.get("actor") or "").strip()
                audit_id = str(body.get("audit_id") or "").strip()
                require(bool(approver) and bool(audit_id),
                        "activate 需要显式人工批准 actor/approved_by 与 audit_id，禁止自动写 human_director。")
                try:
                    self._verify_production_e8(session, bundle, plan, group)
                except IntegrationError as exc:
                    self._tech_rejected(db, key, group, exc)
                else:
                    delivery["promotion_pending"] = {
                        "approved_by": approver,
                        "approved_at": _svc().utc_now_iso(),
                        "audit_id": audit_id,
                    }
            else:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "未知执行操作。")
        group["state_revision"] += 1

