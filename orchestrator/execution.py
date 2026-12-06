"""Persist the local execution pilot beside the orchestrator project session."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .context_packer import pack_task_context
from .handoff_loader import canonical_file_bytes, compute_file_sha256, stable_json_sha256
from .schemas import OrchestratorError, ProjectState, TaskKind, TaskStatus
from .state_store import utc_now_iso
from .verifier import author_scenarios_for_sys, run_level1_checks
from .workers import MockWorker
from .workspace_manager import is_path_allowed

INTERFACE_VERSION = "exec-v2"
CLAIM_SECONDS = 120
MUTABLE_PROJECT_STATES = {ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.AWAITING_RELEASE}


def require(condition, message):
    if not condition:
        raise OrchestratorError("ERR_EXEC_CONFLICT", message)


def integration_baseline(session):
    return stable_json_sha256({
        "canonical_sha256": session.canonical_sha256,
        "contracts": session.contract_sha256,
        "tech_base": session.tasks["TECH-001"].last_commit,
    })


def dispatch_blocker(session):
    if session.project_state != ProjectState.RUNNING:
        return "resume" if session.project_state == ProjectState.PAUSED else "project_gate"
    tech = session.tasks.get("TECH-001")
    if not (tech and tech.state == TaskStatus.SUCCEEDED and tech.last_commit and session.state_events):
        return "tech_task"
    return None


def progress(group):
    rows = []
    for discipline in group["manifest"]["groups"][0]["disciplines_present"]:
        items = [item for item in group["items"].values() if item["discipline"] == discipline]
        rows.append({
            "discipline": discipline,
            "total": len(items),
            "approved": sum(item["state"] == "APPROVED" for item in items),
            "objective": sum(item["state"] == "APPROVED" and item["rigidity"] != "RIGID" for item in items),
            "pending": sum(item["state"] == "PENDING_GOD" for item in items),
            "missing": sum(item["state"] == "QUEUED" for item in items),
            "executing": sum(item["state"] == "EXECUTING" for item in items),
            "blocked": sum(item["state"] in {"REJECTED_BY_GOD", "SCREEN_REJECTED"} for item in items),
            "waived": 0,
            "auto_approved": 0,
        })
    return rows


def blockers(group):
    return [item["task_id"] for item in group["items"].values() if item["state"] != "APPROVED"]


class ExecutionService:
    def __init__(self, state_root: Path):
        self.database = state_root / "execution.sqlite3"

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS execution_groups (
                project_id TEXT, spec_version TEXT, state TEXT NOT NULL,
                PRIMARY KEY (project_id, spec_version)
            );
            CREATE TABLE IF NOT EXISTS execution_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT, spec_version TEXT, event TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS execution_event_lookup
                ON execution_events(project_id, spec_version, seq);
            CREATE TABLE IF NOT EXISTS execution_commands (
                project_id TEXT, spec_version TEXT, command_id TEXT, fingerprint TEXT NOT NULL,
                PRIMARY KEY (project_id, spec_version, command_id)
            );
        """)
        return db

    @staticmethod
    def _load(db, key):
        row = db.execute(
            "SELECT state FROM execution_groups WHERE project_id=? AND spec_version=?", key
        ).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _events(db, key, since, limit=100):
        return [
            {"seq": seq, **json.loads(event)}
            for seq, event in db.execute(
                "SELECT seq, event FROM execution_events WHERE project_id=? AND spec_version=? "
                "AND seq>? ORDER BY seq LIMIT ?", (*key, since, limit)
            )
        ]

    def read_events(self, session, since):
        with closing(self._connect()) as db:
            return self._events(db, (session.project_id, session.spec_version), since)

    def reset_project(self, project_id):
        if not self.database.exists():
            return
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM execution_groups WHERE project_id=?", (project_id,))
            db.execute("DELETE FROM execution_commands WHERE project_id=?", (project_id,))
            db.execute("DELETE FROM execution_events WHERE project_id=?", (project_id,))

    def snapshot(self, session):
        key = (session.project_id, session.spec_version)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            return self._snapshot(db, key, session)

    def _snapshot(self, db, key, session):
        group = self._load(db, key)
        cursor = db.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM execution_events WHERE project_id=? AND spec_version=?", key
        ).fetchone()[0]
        mutable = session.project_state in MUTABLE_PROJECT_STATES
        if group:
            mutable = mutable and group["baseline"] == integration_baseline(session)
            group["progress"] = progress(group)
            group["blockers"] = blockers(group)
            for item in group["items"].values():
                current = item["versions"][-1] if item["versions"] else None
                if current:
                    item["artifact"] = {
                        **current,
                        "files": [
                            {"path": f["path"], "sha256": f["sha256"], "preview": f["text"][:6000]}
                            for f in current["files"]
                        ],
                    }
                item["can_claim"] = self._can_claim(group, item)
                del item["versions"]
            group["timeline"] = list(reversed([
                {"seq": seq, **json.loads(event)}
                for seq, event in db.execute(
                    "SELECT seq, event FROM execution_events WHERE project_id=? AND spec_version=? "
                    "ORDER BY seq DESC LIMIT 40", key
                )
            ]))
        return {
            "interface_version": INTERFACE_VERSION,
            "project_id": key[0],
            "spec_version": key[1],
            "worker_mode": "deterministic_mock",
            "can_dispatch": not group and dispatch_blocker(session) is None,
            "dispatch_blocker": dispatch_blocker(session) if not group else None,
            "mutable": mutable,
            "last_event_seq": cursor,
            "group": group,
        }

    def _emit(self, db, key, group, event_type, payload, source="execution", actor="execution"):
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION,
            "source": source,
            "project_id": key[0],
            "spec_version": key[1],
            "emitted_at": utc_now_iso(),
            "emitted_by": actor,
            "payload": {
                "group_id": group["group_id"],
                "authorization_id": group["manifest"]["authorization_id"],
                "revision_seq": group["manifest"]["revision_seq"],
                **payload,
            },
        }
        db.execute(
            "INSERT INTO execution_events(project_id,spec_version,event) VALUES (?,?,?)",
            (*key, json.dumps(event, ensure_ascii=False)),
        )

    def command(self, session, bundle, action, body):
        key = (session.project_id, session.spec_version)
        command_id = body.get("command_id")
        require(isinstance(command_id, str) and 0 < len(command_id) <= 128, "需要有效的 command_id。")
        require(body.get("spec_version") == key[1], "规格版本已变化，请刷新后再操作。")
        signature = stable_json_sha256({"action": action, "body": body})
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT fingerprint FROM execution_commands WHERE project_id=? AND spec_version=? AND command_id=?",
                (*key, command_id),
            ).fetchone()
            if previous:
                require(previous[0] == signature, "此命令编号已用于另一操作。")
                return {**self._snapshot(db, key, session), "replayed": True}

            group = self._load(db, key)
            before = progress(group) if group else []
            if action == "dispatch":
                require(group is None, "每个规格只派发一个试点组。")
                require(dispatch_blocker(session) is None, "请先通过 G1、完成 TECH-001 并恢复编排。")
                group = self._dispatch(session, bundle)
                self._emit(db, key, group, "group_dispatched", {"manifest": group["manifest"]}, "orchestrator", "orchestrator")
            else:
                require(group is not None, "请先派发执行组。")
                require(group["manifest"]["authorization_id"] == body.get("authorization_id"),
                        "执行组授权已变化，请刷新后重试。")
                require(session.project_state in MUTABLE_PROJECT_STATES, "当前编排状态不允许修改执行组。")
                require(group["baseline"] == integration_baseline(session), "技术契约或基线已变化，当前执行组已锁定。")
                if action in {"claim", "submit", "approve", "reject", "revoke"}:
                    self._item_action(db, key, group, session, bundle, action, body)
                else:
                    self._group_action(db, key, group, action, body)

            after = progress(group)
            for row in after:
                if row not in before:
                    group["snapshot_seq"] += 1
                    self._emit(db, key, group, "part_completed", {**row, "snapshot_seq": group["snapshot_seq"]})
            db.execute(
                "INSERT INTO execution_groups VALUES (?,?,?) ON CONFLICT(project_id,spec_version) "
                "DO UPDATE SET state=excluded.state",
                (*key, json.dumps(group, ensure_ascii=False)),
            )
            db.execute("INSERT INTO execution_commands VALUES (?,?,?,?)", (*key, command_id, signature))
            return {**self._snapshot(db, key, session), "replayed": False}

    @staticmethod
    def _dispatch(session, bundle):
        tasks = sorted(session.tasks.values(), key=lambda task: task.task_id)
        system, narrative = next(
            ((sys, nar) for sys in tasks if sys.kind == TaskKind.SYS
             for nar in tasks if nar.kind == TaskKind.NAR and nar.gdd_ref == sys.gdd_ref),
            (None, None),
        )
        require(system and narrative, "试点需要同一 GDD 模块内的程序与叙事任务。")
        group_id = f"TG-{system.gdd_ref}-PILOT"
        # Keep the original task DAG as the scheduling authority. The trial group
        # uses an explicit subset of that module and has its own item prerequisites.
        source_ids = {system.task_id, narrative.task_id}
        items = {}
        for task, discipline, rigidity in [(system, "system", "AUTO"), (narrative, "narrative", "RIGID")]:
            for dep in task.depends_on:
                require(dep in source_ids or session.tasks[dep].state == TaskStatus.SUCCEEDED,
                        f"源任务 {task.task_id} 的编排前置 {dep} 尚未通过。")
            ctx = pack_task_context(session, bundle, task)
            items[task.task_id] = {
                "task_id": task.task_id, "req_id": task.req_id, "title": task.title,
                "discipline": discipline, "rigidity": rigidity, "source_task_id": task.task_id,
                "depends_on": [dep for dep in task.depends_on if dep in source_ids],
                "write_scope": task.writable_paths, "acceptance_criteria": ctx["acceptance_criteria"],
                "downstream_inter": [t.task_id for t in tasks if task.task_id in t.depends_on and t.task_id not in source_ids],
            }
        landing_id = f"SYS-LND-{narrative.task_id}"
        items[narrative.task_id]["landing"] = {"task_id": landing_id}
        items[landing_id] = {
            "task_id": landing_id, "req_id": narrative.req_id, "title": "叙事落地与运行时索引",
            "discipline": "system", "rigidity": "AUTO", "source_task_id": narrative.task_id,
            "derived": True, "depends_on": [system.task_id, narrative.task_id],
            "write_scope": [f"game/data/landings/{narrative.task_id.lower()}/"],
            "acceptance_criteria": [{"ac_id": f"{landing_id}-AC1", "text": "运行时索引引用本组已批准的叙事文件及版本。"}],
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
            "revision_seq": 1,
            "grouping_rule": {"basis": "MANUAL", "max_items": 60},
            "groups": [{"group_id": group_id, "disciplines_present": ["system", "narrative"],
                        "sample_rates": {}, "sample_seed": 0, "gdd_ref": system.gdd_ref}],
            "tasks": [{**{k: v for k, v in item.items() if k != "write_scope"}, "group_id": group_id}
                      for item in items.values()],
        }
        return {
            "group_id": group_id, "manifest": manifest, "baseline": integration_baseline(session),
            "snapshot_seq": 0, "state_revision": 1, "candidate": None, "delivery": None,
            "items": {tid: {**item, "state": "QUEUED", "state_revision": 0, "generation": 0,
                            "versions": [], "claim": None, "feedback": "",
                            "god_reject_count": 0, "machine_gap_count": 0}
                      for tid, item in items.items()},
        }

    @staticmethod
    def _can_claim(group, item):
        claimable = item["state"] in {"QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"} or (
            item["state"] == "EXECUTING" and item["claim"]["expires_at"] <= time.time()
        )
        return not group["delivery"] and claimable and all(
            group["items"][dep]["state"] == "APPROVED" for dep in item["depends_on"]
        )

    def _transition(self, db, key, group, item, target, actor, **extra):
        previous = item["state"]
        item["state"] = target
        item["state_revision"] += 1
        version = item["versions"][-1] if item["versions"] else {}
        self._emit(db, key, group, "artifact_state_changed", {
            "task_id": item["task_id"], "from_state": previous, "to_state": target,
            "state_revision": item["state_revision"], "artifact_version": version.get("version"),
            "sha256": version.get("sha256"), **extra,
        }, actor=actor)

    def _item_action(self, db, key, group, session, bundle, action, body):
        task_id = body.get("task_id")
        item = group["items"].get(task_id) if isinstance(task_id, str) else None
        require(item is not None and not group["delivery"], "执行子项不存在或任务包已锁定。")
        revision = body.get("expected_revision")
        require(type(revision) is int and item["state_revision"] == revision, "子项已变化，请刷新后重试。")
        if action == "claim":
            require(self._can_claim(group, item), "前置审批未完成，或子项已有有效领取。")
            item["generation"] += 1
            item["claim"] = {
                "generation": item["generation"], "token": str(uuid4()),
                "expires_at": time.time() + CLAIM_SECONDS,
            }
            self._emit(db, key, group, "item_authorized", {
                "task_id": task_id, "write_scope": item["write_scope"],
                "source_task_id": item["source_task_id"], "generation": item["generation"],
                "previous_feedback": item["feedback"],
            }, "orchestrator", "orchestrator")
            self._transition(db, key, group, item, "EXECUTING", "deterministic_mock", generation=item["generation"])
        elif action == "submit":
            claim = item["claim"]
            require(item["state"] == "EXECUTING" and claim and claim["expires_at"] > time.time()
                    and claim["generation"] == body.get("generation") and claim["token"] == body.get("claim_token"),
                    "领取凭证已过期或已被替换。")
            artifact = self._produce(session, bundle, group, item)
            item["versions"].append(artifact)
            item["claim"] = None
            self._transition(db, key, group, item, "SUBMITTED", "deterministic_mock", generation=item["generation"])
            self._transition(db, key, group, item, "SCREENING", "execution")
            passed = all(check["result"] == "PASS" for check in artifact["checks"])
            if not passed:
                item["machine_gap_count"] += 1
            target = ("PENDING_GOD" if item["rigidity"] == "RIGID" else "APPROVED") if passed else "SCREEN_REJECTED"
            self._transition(db, key, group, item, target, "execution", checks=artifact["checks"])
        else:
            current = item["versions"][-1] if item["versions"] else {}
            require(bool(current) and current["version"] == body.get("artifact_version")
                    and current["sha256"] == body.get("sha256"), "审批只适用于当前产物版本和摘要。")
            if action == "revoke":
                require(item["rigidity"] == "RIGID" and item["state"] == "APPROVED", "只有当前人工批准可以撤销。")
            else:
                require(item["state"] == "PENDING_GOD", "只有待批件可以审批或打回。")
            feedback = str(body.get("reason", "")).strip()
            require(action != "reject" or feedback, "请填写打回原因。")
            require(len(feedback) <= 2000, "审批说明最多 2000 字。")
            item["feedback"] = feedback
            if action == "reject":
                item["god_reject_count"] += 1
            target = {"approve": "APPROVED", "reject": "REJECTED_BY_GOD", "revoke": "PENDING_GOD"}[action]
            self._transition(db, key, group, item, target, "human_director", reason=feedback)
            if action == "revoke":
                for dependent in group["items"].values():
                    if item["task_id"] in dependent["depends_on"] and dependent["state"] != "QUEUED":
                        dependent["claim"] = None
                        self._transition(db, key, group, dependent, "QUEUED", "execution", invalidated_by=item["task_id"])
                if group["candidate"]:
                    self._emit(db, key, group, "candidate_invalidated", {"candidate_id": group["candidate"]["candidate_id"]})
                    group["candidate"] = None
        group["state_revision"] += 1

    @staticmethod
    def _produce(session, bundle, group, item):
        version = len(item["versions"]) + 1
        with TemporaryDirectory(prefix="se-exec-") as directory:
            root = Path(directory)
            if item.get("derived"):
                source = group["items"][item["source_task_id"]]["versions"][-1]
                references = [{"path": f["path"], "sha256": f["sha256"]} for f in source["files"]]
                payload = {"source_task_id": item["source_task_id"], "source_version": source["version"],
                           "source_sha256": source["sha256"], "references": references}
                path = f'{item["write_scope"][0]}index.json'
                file = root / path
                file.parent.mkdir(parents=True)
                file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
                declared = {path: compute_file_sha256(file)}
                checks = []
            else:
                task = session.tasks[item["source_task_id"]]
                scenarios = []
                if task.kind == TaskKind.SYS:
                    authored, _ = author_scenarios_for_sys(
                        bundle, next(s for s in bundle.system_requirements.stage_deliverables if s.req_id == task.req_id),
                        session.state_events, root,
                    )
                    scenarios = [scenario.model_dump(mode="json") for scenario in authored]
                ctx = pack_task_context(session, bundle, task, scenario_payloads=scenarios)
                ctx.update(attempt=version, injected_faults=[], previous_feedback=item["feedback"])
                result = MockWorker(task.role).run(ctx, root, 30)
                require(result.ok and result.manifest is not None, "模拟 Worker 未生成有效的产物清单。")
                declared = {entry.path: entry.sha256 for entry in result.manifest.files}
                report = run_level1_checks(session, bundle, task, result.manifest, root, list(declared))
                checks = [{
                    "check_id": f"{task.kind.value}.L1.v1",
                    "result": "PASS" if report.passed and not report.manual_required else "FAIL",
                    "detail": "共享编排 L1 确定性检查",
                    "evidence": report.model_dump(mode="json"),
                }]
            files = []
            for path, sha in declared.items():
                require(is_path_allowed(path, item["write_scope"]), "Worker 产物超出子项写域。")
                raw = canonical_file_bytes(root / path)
                require(hashlib.sha256(raw).hexdigest() == sha, "Worker 产物与声明哈希不匹配。")
                files.append({"path": path, "sha256": sha, "text": raw.decode("utf-8")})
            require(bool(files), "产物清单不能为空。")
        bindings = []
        if item.get("derived"):
            bindings.append(payload)
            checks.append({"check_id": "SYS.LANDING.REF.v1", "result": "PASS",
                           "detail": "已生成指向当前已批叙事的运行时索引", "evidence": payload})
        checks.append({"check_id": "FILE.MANIFEST.v1", "result": "PASS", "detail": "已核对文件、SHA-256 与写域",
                       "evidence": [{"path": f["path"], "sha256": f["sha256"]} for f in files]})
        sha256 = stable_json_sha256(declared)
        return {"version": version, "sha256": sha256, "files": files, "bindings": bindings,
                "checks": checks, "created_at": utc_now_iso(), "producer": "deterministic_mock"}

    @staticmethod
    def _package_index(group):
        require(not blockers(group), "合流门未满足，仍有缺件、待批或阻塞。")
        index = {}
        paths = set()
        for item in group["items"].values():
            artifact = item["versions"][-1]
            files = {}
            for file in artifact["files"]:
                path = file["path"]
                require(path not in paths and is_path_allowed(path, item["write_scope"]), "候选包存在路径冲突或越界。")
                require(hashlib.sha256(file["text"].encode("utf-8")).hexdigest() == file["sha256"], "候选包文件哈希无效。")
                paths.add(path)
                files[path] = file["sha256"]
            require(files and stable_json_sha256(files) == artifact["sha256"], "候选包产物摘要无效。")
            index[item["task_id"]] = {
                "artifact_version": artifact["version"], "sha256": artifact["sha256"],
                "state_revision": item["state_revision"], "files": files, "checks": artifact["checks"],
            }
        bindings = [binding for item in group["items"].values() for binding in item["versions"][-1]["bindings"]]
        for binding in bindings:
            source = index[binding["source_task_id"]]
            require(source["artifact_version"] == binding["source_version"] and source["sha256"] == binding["source_sha256"]
                    and all(source["files"].get(ref["path"]) == ref["sha256"] for ref in binding["references"]),
                    "落地索引引用了过期产物。")
        return {"items": index, "bindings": bindings, "baseline": group["baseline"],
                "manifest_sha256": stable_json_sha256(group["manifest"])}

    def _group_action(self, db, key, group, action, body):
        revision = body.get("expected_revision")
        require(type(revision) is int and group["state_revision"] == revision, "执行组已变化，请刷新后重试。")
        candidate = group["candidate"]
        delivery = group["delivery"]
        if action == "candidate":
            require(not candidate and not delivery, "当前组已生成候选包。")
            package = self._package_index(group)
            candidate = {"candidate_id": str(uuid4()), "package_sha256": stable_json_sha256(package), **package}
            group["candidate"] = candidate
            self._emit(db, key, group, "candidate_ready", candidate)
        else:
            require(candidate and candidate["candidate_id"] == body.get("candidate_id")
                    and candidate["package_sha256"] == body.get("package_sha256"), "候选包版本或摘要已变化。")
            require(stable_json_sha256(self._package_index(group)) == candidate["package_sha256"], "候选包资格已变化。")
            if action == "deliver":
                require(not delivery, "任务包已交付。")
                group["delivery"] = {**candidate, "status": "DELIVERED", "delivered_at": utc_now_iso()}
                self._emit(db, key, group, "task_package_delivered", group["delivery"], actor="human_director")
            elif action == "receive":
                require(delivery and delivery["status"] == "DELIVERED", "需要先由人类终验并交付。")
                delivery.update(status="TECH_ACCEPTED", accepted_at=utc_now_iso(), verification=[
                    {"check_id": "PACKAGE.DIGEST.v1", "result": "PASS", "detail": "已复算文件、写域与任务包摘要"},
                    {"check_id": "PACKAGE.BINDINGS.v1", "result": "PASS", "detail": "已复验落地绑定和版本闭合"},
                    {"check_id": "PROJECT.BUILD", "result": "NOT_RUN", "detail": "离线试点未运行实际项目构建或冒烟"},
                ])
                self._emit(db, key, group, "task_package_tech_result", delivery, "orchestrator", "orchestrator")
            elif action == "activate":
                require(delivery and delivery["status"] == "TECH_ACCEPTED", "技术接收完成后才可确认里程碑。")
                delivery.update(status="MILESTONE_ACTIVE", milestone_id=f'{group["group_id"]}-M1',
                                activated_at=utc_now_iso(), approved_by="human_director")
                self._emit(db, key, group, "project_review_result", delivery, "orchestrator", "human_director")
            else:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "未知执行操作。")
        group["state_revision"] += 1
