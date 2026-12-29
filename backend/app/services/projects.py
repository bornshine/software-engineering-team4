from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from app.config import Settings
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.common import (
    ActiveJobInfo,
    AttentionItem,
    DeleteProjectResponse,
    EventListResponse,
    EventRecord,
    ProjectCreateRequest,
    ProjectListResponse,
    ProjectOverview,
    ProjectSummary,
    ScreenSnapshotResponse,
)
from app.models.l1 import HardConstraints, L1State, PillarSelection
from app.models.l2 import L2State
from app.models.l3 import L3State
from app.services.locks import LockManager

L1_STAGE_PROGRESS = {
    "STEP0_BOUNDARY": 5.0,
    "STEP1_IDEATION": 15.0,
    "STEP2_SKELETON": 24.0,
    "STEP3_FILL": 32.0,
    "STEP4_AUDIT": 36.0,
    "STEP5_REVIEW": 38.0,
    "FROZEN": 40.0,
}


def safe_rmtree(path: Path, retries: int = 5, delay_sec: float = 0.12) -> None:
    """Windows-tolerant directory removal handling brief file handle release delays."""
    if not path.exists():
        return
    for attempt in range(retries):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt + 1 >= retries:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(delay_sec * (attempt + 1))


class ProjectService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        event_bus: EventBus,
        locks: LockManager,
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self.locks = locks

    def _require_row(self, project_id: str) -> dict[str, Any]:
        row = self.db.get_project_row(project_id)
        if row is None:
            raise WorkbenchError("PROJECT_NOT_FOUND", details={"project_id": project_id})
        return row

    def load_all(self, project_id: str) -> tuple[dict[str, Any], L1State, L2State, L3State]:
        row = self._require_row(project_id)
        l1 = L1State.model_validate(json.loads(row["l1_state_json"]))
        l1.revision = int(row["l1_revision"])
        l2 = L2State.model_validate(json.loads(row["l2_state_json"]))
        l2.revision = int(row["l2_revision"])
        l3 = L3State.model_validate(json.loads(row["l3_state_json"]))
        l3.revision = int(row["l3_revision"])
        return row, l1, l2, l3

    def create_project(self, req: ProjectCreateRequest) -> ProjectOverview:
        project_id = f"proj_{uuid.uuid4().hex[:10]}"
        constraints = HardConstraints(
            mode="diverge",
            reference_works=list(req.reference_works),
            session_duration=req.session_duration or "3-5 分钟",
            art_style_lock=req.art_style_lock,
            taboos=list(req.taboos),
            time_budget_minutes=req.time_budget_minutes,
        )
        l1 = L1State(
            stage="STEP0_BOUNDARY",
            hard_constraints=constraints,
            pillars={p: PillarSelection(pillar=p) for p in constraints.pillar_order},
            revision=1,
        )
        l2 = L2State(status="IDLE", revision=0)
        l3 = L3State(
            status="IDLE",
            workspace_dir=str((self.settings.workspaces_dir / project_id).resolve()),
            revision=0,
        )
        row = self.db.create_project_row(
            project_id=project_id,
            project_name=req.project_name.strip(),
            idea_text=req.idea_text.strip(),
            execution_mode=req.execution_mode,
            time_budget_minutes=req.time_budget_minutes,
            l1_state=l1.model_dump(mode="json"),
            l2_state=l2.model_dump(mode="json"),
            l3_state=l3.model_dump(mode="json"),
        )
        mode_label = "离线演示模式" if req.execution_mode == "mock" else "真实 API 模式"
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="project_created",
            actor="工作台",
            title="项目已创建",
            message=f"已建立「{req.project_name.strip()}」（{mode_label}，时间预算 {req.time_budget_minutes:.0f} 分钟）。",
        )
        overview = self.build_overview(row)
        self.event_bus.emit_overview(project_id, overview.model_dump(mode="json"))
        return overview

    def list_projects(self) -> ProjectListResponse:
        rows = self.db.list_projects()
        items: list[ProjectSummary] = []
        for row in rows:
            ov = self.build_overview(row)
            items.append(
                ProjectSummary(
                    project_id=ov.project_id,
                    project_name=ov.project_name,
                    idea_text=ov.idea_text,
                    execution_mode=ov.execution_mode,
                    time_budget_minutes=ov.time_budget_minutes,
                    current_layer=ov.current_layer,
                    status=ov.status,
                    progress_percent=ov.progress_percent,
                    l1_stage=ov.l1_stage,
                    l2_status=ov.l2_status,
                    l3_status=ov.l3_status,
                    selected_engine=ov.selected_engine,
                    pending_attention_count=len(ov.attention_items),
                    created_at=ov.created_at,
                    updated_at=ov.updated_at,
                )
            )
        return ProjectListResponse(items=items)

    def get_overview(self, project_id: str) -> ProjectOverview:
        row = self._require_row(project_id)
        return self.build_overview(row)

    def delete_project(self, project_id: str) -> DeleteProjectResponse:
        self._require_row(project_id)
        deleted = self.db.delete_project(project_id)
        for base in (
            self.settings.specs_dir / project_id,
            self.settings.workspaces_dir / project_id,
            self.settings.sandboxes_dir / project_id,
            self.settings.history_dir / project_id,
        ):
            safe_rmtree(base)
        return DeleteProjectResponse(deleted=deleted, project_id=project_id)

    def list_events(self, project_id: str, limit: int = 120) -> EventListResponse:
        self._require_row(project_id)
        records = [EventRecord.model_validate(item) for item in self.db.list_events(project_id, limit=limit)]
        return EventListResponse(project_id=project_id, items=records)

    def _project_attention_items(
        self,
        row: dict[str, Any],
        l1: L1State,
        l2: L2State,
        l3: L3State,
    ) -> list[AttentionItem]:
        now = row["updated_at"]
        persisted_raw = json.loads(row.get("attention_items_json") or "[]")
        persisted_model_failures = [
            AttentionItem.model_validate(item)
            for item in persisted_raw
            if item.get("kind") == "model_failure"
        ]
        projected: list[AttentionItem] = []

        if l2.status == "AWAITING_ENGINE":
            projected.append(
                AttentionItem(
                    item_id=f"gate_engine:{l2.spec_version or 'v1'}",
                    kind="gate_engine",
                    layer="l2",
                    blocking=True,
                    title="门禁 1 · 请选择游戏交付引擎",
                    summary="L1 冻结策划包已通过交接安检，请选定 HTML5 Web 或 Godot 4 后再进入垂直切片排期。",
                    payload={"spec_version": l2.spec_version},
                    created_at=now,
                )
            )
        elif l2.status == "AWAITING_PLAN_APPROVAL":
            projected.append(
                AttentionItem(
                    item_id=f"gate_plan:{l2.revision}",
                    kind="gate_plan",
                    layer="l2",
                    blocking=True,
                    title="门禁 2 · 请批准排期、时间预算与验收场景",
                    summary=(
                        f"已拆解 {len(l2.nodes)} 个垂直切片节点，"
                        f"预计总耗时 {l2.schedule.estimated_total_minutes:.1f} 分钟，"
                        f"请确认默认切片检验模式并批准进入执行。"
                        if l2.schedule
                        else "请审阅排期与验收场景后批准进入执行。"
                    ),
                    payload={
                        "engine_id": l2.selected_engine,
                        "node_count": len(l2.nodes),
                        "scenario_count": len(l2.acceptance_scenarios),
                        "estimated_total_minutes": l2.schedule.estimated_total_minutes if l2.schedule else 0.0,
                        "time_budget_minutes": l2.schedule.time_budget_minutes if l2.schedule else float(row["time_budget_minutes"]),
                        "slice_inspect_mode": l2.slice_inspect_mode,
                    },
                    created_at=now,
                )
            )
        elif l2.status == "AWAITING_SLICE_INSPECT":
            for node in l2.nodes:
                if node.status == "awaiting_inspect":
                    projected.append(
                        AttentionItem(
                            item_id=f"slice_inspect:{node.node_id}:{l2.revision}",
                            kind="highlight_slice_inspect",
                            layer="l2",
                            blocking=True,
                            title=f"大粒度亮点切片就绪 · {node.highlight_anchor_title or node.title}",
                            summary=node.player_check_hint or f"切片「{node.title}」已合流并更新试玩，请检验通过、跳过或提出限域微调。",
                            payload={
                                "group_id": node.node_id,
                                "title": node.title,
                                "anchor_id": node.highlight_anchor_id,
                                "anchor_title": node.highlight_anchor_title,
                                "player_check_hint": node.player_check_hint,
                                "preview_ready": l3.preview_ready,
                                "preview_url": l3.preview_url,
                            },
                            created_at=now,
                        )
                    )
        elif l2.status == "AWAITING_ADJUDICATION":
            open_cases = [c for c in l2.adjudication_cases if c.status == "open"]
            for case in open_cases:
                projected.append(
                    AttentionItem(
                        item_id=f"adjudication:{case.case_id}",
                        kind="l2_adjudication",
                        layer="l2",
                        blocking=True,
                        title=f"L2 紧急裁决室 · {case.title}",
                        summary=case.problem_statement,
                        payload=case.model_dump(mode="json"),
                        created_at=case.created_at,
                    )
                )

        if l3.status == "AWAITING_MANUAL_REVIEW":
            for task in l3.tasks.values():
                if task.status == "awaiting_manual_review":
                    projected.append(
                        AttentionItem(
                            item_id=f"l3_review:{task.task_id}:v{task.current_version}",
                            kind="l3_manual_review",
                            layer="l3",
                            blocking=True,
                            title=f"L3 实物人工审阅 · {task.title}",
                            summary=f"任务「{task.title}」产出文件已就绪，请审阅实物后决定批准或退回重做。",
                            payload={
                                "task_id": task.task_id,
                                "group_id": task.group_id,
                                "discipline": task.discipline,
                                "files_written": task.files_written,
                                "asset_ids": task.asset_ids,
                            },
                            created_at=now,
                        )
                    )

        if l2.status == "AWAITING_RELEASE" or l3.status == "AWAITING_RELEASE_GATE":
            projected.append(
                AttentionItem(
                    item_id=f"gate_release:{l3.revision}",
                    kind="gate_release",
                    layer="l3",
                    blocking=True,
                    title="门禁 4 · 试玩验收与正式封版",
                    summary="全部必需切片已合流并完成总终验，请亲自试玩后决定正式封版或打回指定模块返工。",
                    payload={
                        "preview_ready": l3.preview_ready,
                        "preview_url": l3.preview_url,
                        "verdict_truth": l3.final_report.verdict_truth if l3.final_report else "none",
                        "release_ready": l3.final_report.release_ready if l3.final_report else False,
                        "blocking_issues": l3.final_report.blocking_issues if l3.final_report else [],
                        "group_ids": [n.node_id for n in l2.nodes if n.kind in ("pilot_slice", "feature_slice")],
                    },
                    created_at=now,
                )
            )

        return persisted_model_failures + projected

    def build_overview(self, row: dict[str, Any]) -> ProjectOverview:
        l1 = L1State.model_validate(json.loads(row["l1_state_json"]))
        l1.revision = int(row["l1_revision"])
        l2 = L2State.model_validate(json.loads(row["l2_state_json"]))
        l2.revision = int(row["l2_revision"])
        l3 = L3State.model_validate(json.loads(row["l3_state_json"]))
        l3.revision = int(row["l3_revision"])

        progress = L1_STAGE_PROGRESS.get(l1.stage, 0.0)
        if l2.status != "IDLE":
            progress = max(progress, 44.0)
            if l2.nodes:
                active_nodes = [n for n in l2.nodes if n.status != "cut"]
                merged_count = sum(1 for n in active_nodes if n.status == "merged")
                if active_nodes:
                    progress = 45.0 + (merged_count / len(active_nodes)) * 45.0
            if l3.final_report and l3.final_report.release_ready:
                progress = max(progress, 95.0)
            if l2.status == "RELEASED" or l3.status == "RELEASED":
                progress = 100.0

        elapsed_minutes = round(sum(r.actual_minutes for r in l3.receipts), 2)
        if l2.schedule is not None:
            remaining_minutes = round(max(0.0, l2.schedule.estimated_remaining_minutes), 2)
            elapsed_minutes = round(max(elapsed_minutes, l2.schedule.elapsed_minutes), 2)
        else:
            remaining_minutes = round(max(0.0, float(row["time_budget_minutes"]) - elapsed_minutes), 2)

        active_job = self.locks.get_active_job(row["project_id"])
        active_job_info = (
            ActiveJobInfo(
                job_id=active_job.job_id,
                layer=active_job.layer,
                operation=active_job.operation,
                actor=active_job.actor,
                started_at=active_job.started_at,
            )
            if active_job
            else None
        )
        attention_items = self._project_attention_items(row, l1, l2, l3)
        verdict_truth = l3.final_report.verdict_truth if l3.final_report else "none"

        return ProjectOverview(
            project_id=row["project_id"],
            project_name=row["project_name"],
            idea_text=row["idea_text"],
            execution_mode=row["execution_mode"],
            time_budget_minutes=float(row["time_budget_minutes"]),
            current_layer=row["current_layer"],
            status=row["status"],
            progress_percent=round(progress, 1),
            elapsed_minutes=elapsed_minutes,
            estimated_remaining_minutes=remaining_minutes,
            is_running=active_job is not None,
            active_actor=active_job.actor if active_job else "空闲待命",
            active_operation=active_job.operation if active_job else "等待指令",
            active_job=active_job_info,
            l1_stage=l1.stage,
            l1_revision=int(row["l1_revision"]),
            l2_status=l2.status,
            l2_revision=int(row["l2_revision"]),
            l3_status=l3.status,
            l3_revision=int(row["l3_revision"]),
            selected_engine=l2.selected_engine,
            slice_inspect_mode=l2.slice_inspect_mode,
            preview_ready=l3.preview_ready,
            preview_url=l3.preview_url,
            preview_key=l3.preview_key,
            verdict_truth=verdict_truth,
            attention_items=attention_items,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def save_l1(
        self,
        project_id: str,
        l1: L1State,
        *,
        current_layer: str | None = None,
        time_budget_minutes: float | None = None,
    ) -> L1State:
        rev = self.db.update_layer_state(
            project_id,
            layer="l1",
            state=l1.model_dump(mode="json"),
            current_layer=current_layer,
            time_budget_minutes=time_budget_minutes,
        )
        l1.revision = rev
        self.event_bus.emit_layer_sync(project_id, "l1", rev)
        overview = self.get_overview(project_id)
        self.event_bus.emit_overview(project_id, overview.model_dump(mode="json"))
        return l1

    def save_l2(
        self,
        project_id: str,
        l2: L2State,
        *,
        current_layer: str | None = None,
        status: str | None = None,
    ) -> L2State:
        rev = self.db.update_layer_state(
            project_id,
            layer="l2",
            state=l2.model_dump(mode="json"),
            current_layer=current_layer,
            status=status,
        )
        l2.revision = rev
        self.event_bus.emit_layer_sync(project_id, "l2", rev)
        overview = self.get_overview(project_id)
        self.event_bus.emit_overview(project_id, overview.model_dump(mode="json"))
        return l2

    def save_l3(
        self,
        project_id: str,
        l3: L3State,
        *,
        current_layer: str | None = None,
        status: str | None = None,
    ) -> L3State:
        rev = self.db.update_layer_state(
            project_id,
            layer="l3",
            state=l3.model_dump(mode="json"),
            current_layer=current_layer,
            status=status,
        )
        l3.revision = rev
        self.event_bus.emit_layer_sync(project_id, "l3", rev)
        overview = self.get_overview(project_id)
        self.event_bus.emit_overview(project_id, overview.model_dump(mode="json"))
        return l3

    def record_model_failure_attention(
        self,
        project_id: str,
        *,
        layer: str,
        slot: str,
        error: WorkbenchError,
    ) -> None:
        row = self.db.get_project_row(project_id)
        if row is None:
            return
        existing = [
            item
            for item in json.loads(row.get("attention_items_json") or "[]")
            if item.get("kind") != "model_failure" or item.get("payload", {}).get("slot") != slot
        ]
        existing.append(
            AttentionItem(
                item_id=f"model_failure:{slot}:{uuid.uuid4().hex[:6]}",
                kind="model_failure",
                layer=layer,
                blocking=True,
                title=error.envelope.title,
                summary=error.envelope.meaning,
                payload={
                    "slot": slot,
                    "error_code": error.envelope.code,
                    "action": error.envelope.action,
                    "details": error.envelope.details,
                },
                created_at=utc_now_iso(),
            ).model_dump(mode="json")
        )
        self.db.update_attention_items(project_id, existing)
        overview = self.get_overview(project_id)
        self.event_bus.emit_overview(project_id, overview.model_dump(mode="json"))

    def clear_model_failure_attention(self, project_id: str, item_id: str | None = None, slot: str | None = None) -> None:
        row = self.db.get_project_row(project_id)
        if row is None:
            return
        items = json.loads(row.get("attention_items_json") or "[]")
        filtered = [
            item
            for item in items
            if not (
                item.get("kind") == "model_failure"
                and (
                    (item_id is not None and item.get("item_id") == item_id)
                    or (slot is not None and item.get("payload", {}).get("slot") == slot)
                    or (item_id is None and slot is None)
                )
            )
        ]
        self.db.update_attention_items(project_id, filtered)
        overview = self.get_overview(project_id)
        self.event_bus.emit_overview(project_id, overview.model_dump(mode="json"))

    def build_screen_snapshot(self, project_id: str) -> ScreenSnapshotResponse:
        row, l1, l2, l3 = self.load_all(project_id)
        overview = self.build_overview(row)
        events = [EventRecord.model_validate(e) for e in self.db.list_events(project_id, limit=30)]
        anchors = [a.model_dump(mode="json") for a in l1.skeleton.highlight_anchors]
        if l1.frozen_bundle:
            anchors = [a.model_dump(mode="json") for a in l1.frozen_bundle.highlight_anchors]
        active_nodes = [n for n in l2.nodes if n.status != "cut"]
        merged_count = sum(1 for n in active_nodes if n.status == "merged")
        workspace = Path(l3.workspace_dir) if l3.workspace_dir else (self.settings.workspaces_dir / project_id)
        artifact_count = 0
        if workspace.exists():
            artifact_count = sum(1 for p in workspace.rglob("*") if p.is_file())
        return ScreenSnapshotResponse(
            overview=overview,
            l1_stage=l1.stage,
            l2_status=l2.status,
            l3_status=l3.status,
            highlight_anchors=anchors,
            dag_nodes=[n.model_dump(mode="json") for n in l2.nodes],
            dag_edges=[e.model_dump(mode="json") for e in l2.edges],
            recent_events=events,
            artifact_count=artifact_count,
            merged_group_count=merged_count,
            total_group_count=len(active_nodes),
        )
