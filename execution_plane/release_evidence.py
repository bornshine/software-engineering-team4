"""Independent artifact receipts and first-parent verification for total releases."""

from __future__ import annotations

import subprocess

from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import ERR_GIT_ERROR, ERR_TOTAL_QA_FINAL_NOT_PASSED, IntegrationError
from se_contracts.write_scope import is_seam_scenario_path

from .total_verify import _blob_digest, _git_bytes, head_tree, run_git

_PLATFORM_MANAGED_HARNESS_PATHS = frozenset({
    "game/tools/scenario_replay.gd",
    "game/tools/scenario_replay.mjs",
    "game/tools/rule_runtime.gd",
    "game/tools/rule_runtime.mjs",
    "game/src/platform/rule_runtime.mjs",
    "game/src/platform/html5_media_runtime.mjs",
})


def _deny(reason, **evidence):
    print(f"[release-evidence] deny reason={reason} evidence={str(evidence)[:800]}", flush=True)
    detail = "发布证据校验失败。"
    if reason == "shared_path_base_mismatch" and evidence.get("path"):
        detail = (
            f"发布证据校验失败：共享路径 {evidence.get('path')} 的 base_sha256 缺失或不匹配"
            f"（expected={evidence.get('expected')}）；覆盖总工程已有文件时 files 条目必须声明"
            " total_write_scope_base_sha256 中的 base_sha256。"
        )
    raise IntegrationError(
        ERR_TOTAL_QA_FINAL_NOT_PASSED, detail,
        {"reason": reason, **evidence},
    )


def _tree_entries(git, commit):
    entries = {}
    folded = {}
    for entry in _git_bytes(git, ["ls-tree", "-r", "-z", commit]).split(b"\x00"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        mode, kind, oid = meta.decode("ascii").split()
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            _deny("invalid_release_tree_path", commit=commit)
        if mode not in {"100644", "100755"} or kind != "blob":
            _deny("unsupported_release_tree_entry", path=path, mode=mode, commit=commit)
        parts = path.split("/")
        for length in range(1, len(parts) + 1):
            prefix = "/".join(parts[:length])
            earlier = folded.setdefault(prefix.casefold(), prefix)
            if earlier != prefix:
                _deny("ambiguous_release_tree_path", path=path, other_path=earlier, commit=commit)
        entries[path] = (mode, oid)
    return entries


def _changes(git, base, commit):
    parents = run_git(git, ["rev-list", "--parents", "-n", "1", commit]).split()
    if parents != [commit, base]:
        _deny("candidate_parent_mismatch", commit=commit, expected_base=base)
    before = _tree_entries(git, base)
    after = _tree_entries(git, commit)
    changes = {}
    for path in sorted(before.keys() | after.keys()):
        old_entry, new_entry = before.get(path), after.get(path)
        if old_entry == new_entry:
            continue
        old_sha = _blob_digest(git, base, path) if old_entry else None
        new_sha = _blob_digest(git, commit, path) if new_entry else None
        if (old_entry and not old_sha) or (new_entry and not new_sha):
            _deny("unreadable_release_tree_blob", path=path, commit=commit)
        changes[path] = {
            "before_sha256": old_sha, "after_sha256": new_sha,
            "before_mode": old_entry[0] if old_entry else None,
            "after_mode": new_entry[0] if new_entry else None,
            "before_blob": old_entry[1] if old_entry else None,
            "after_blob": new_entry[1] if new_entry else None,
        }
    return changes


def _identity(group_id, package_sha256, candidate_id, base, commit, tree):
    return {
        "group_id": group_id, "package_sha256": package_sha256,
        "candidate_id": candidate_id, "integration_base": base,
        "candidate_commit": commit, "candidate_tree": tree,
    }


def _row_identity(row):
    return _identity(*(row.get(key) for key in (
        "group_id", "package_sha256", "candidate_id", "integration_base",
        "candidate_commit", "candidate_tree",
    )))


def _declared_files(artifacts):
    return {
        file["path"]: (tid, artifact.get("version"), file)
        for tid, artifact in artifacts.items() for file in artifact["files"]
    }


def verify_scenario_binding(git, commit, approved, *, complete):
    actual = {path for path in _tree_entries(git, commit) if path.startswith("game/tests/scenarios/")}
    if actual - set(approved) or (complete and actual != set(approved)):
        _deny("release_scenario_set_mismatch", commit=commit,
              unexpected=sorted(actual - set(approved)), missing=sorted(set(approved) - actual))
    for path in actual:
        if _blob_digest(git, commit, path) != approved[path]:
            _deny("release_scenario_digest_mismatch", commit=commit, path=path)


def build_candidate_receipt(git, row, outcome, group_entry, artifacts, removed, previous, *,
                            contract=None, reverified_commit=None):
    commit, base = outcome.candidate_commit, outcome.integration_base
    identity = _identity(row["group_id"], row["package_sha256"], row.get("candidate_id"),
                         base, commit, outcome.candidate_tree)
    authorization = group_entry.get("release_authorization")
    if not authorization or not authorization.get("authorization_id") or not identity["candidate_id"]:
        _deny("candidate_authorization_missing", group_id=row["group_id"])
    if contract:
        if (authorization.get("graph_sha256") not in
                {contract.plan_sha256, *contract.superseded_plan_sha256s}
                or row["group_id"] not in contract.required_groups + contract.optional_groups):
            _deny("candidate_plan_authorization_mismatch", group_id=row["group_id"])
        verify_scenario_binding(git, reverified_commit or commit, contract.scenario_files,
                                complete=reverified_commit is not None)
    changes = _changes(git, base, commit)
    declared = _declared_files(artifacts)
    if contract:
        missing = sorted(set(contract.group_required_files.get(row["group_id"], [])) - declared.keys())
        if missing:
            _deny("release_required_output_missing", group_id=row["group_id"], paths=missing)
    managed_paths = set(outcome.managed_outputs or ())
    unchanged_managed = {}
    for path, (_, _, file) in declared.items():
        actual = _blob_digest(git, commit, path)
        if actual == file["sha256"]:
            continue
        # Deterministic managed injection (authoritative replay harness /
        # package.json script normalization) legitimately rewrites a declared
        # file before the candidate commit is created.  Its final blob must be
        # exactly the managed output recorded by the verifier.
        if path in managed_paths and outcome.tree_files.get(path) == actual:
            if path not in changes:
                unchanged_managed[path] = {"declared_sha256": file["sha256"], "verified_sha256": actual}
            continue
        # Audit backfill: the historical candidate blob may carry an old
        # deterministic normalization rewrite that was never recorded as
        # managed.  The reverification just re-landed the declared artifact
        # and its verified tree matches the declared sha exactly, which is
        # the audit proof; accept and record both digests.
        if reverified_commit and outcome.tree_files.get(path) == file["sha256"]:
            unchanged_managed[path] = {"declared_sha256": file["sha256"],
                                       "verified_sha256": actual,
                                       "backfill_reverified_sha256": file["sha256"]}
            continue
        # Audit backfill, authoritative replay harness: the plugin
        # template legitimately changed after the historical merge
        # (e.g. replay-semantics alignment), so neither the declared
        # artifact nor the reverified managed tree equals the
        # historical blob.  The harness is merger-managed (see the
        # changes loop below) and reverification just re-ran with the
        # current template; accept and record all three digests.
        # Only the two harness paths qualify — producer content
        # mismatch still denies above/below.
        if reverified_commit and path in managed_paths and path in _PLATFORM_MANAGED_HARNESS_PATHS \
                and outcome.tree_files.get(path):
            unchanged_managed[path] = {
                "declared_sha256": file["sha256"],
                "verified_sha256": actual,
                "backfill_reverified_sha256": outcome.tree_files[path],
                "harness_template_drift": True}
            continue
        print(f"[release-evidence] mismatch path={path} declared={file['sha256']} "
              f"actual={actual} managed={path in managed_paths} "
              f"tree_file={outcome.tree_files.get(path)}", flush=True)
        _deny("candidate_artifact_mismatch", path=path, commit=commit)
    for path, change in changes.items():
        prior = previous.get(path)
        if prior and "after_sha256" in prior and prior["after_sha256"] != change["before_sha256"]:
            _deny("unattributed_change_since_previous_writer", path=path, group_id=row["group_id"])
        if path in declared:
            tid, version, file = declared[path]
            if (path in managed_paths and outcome.tree_files.get(path) == change["after_sha256"]
                    and change["after_sha256"] != file["sha256"]):
                change.update(writer="merger_managed", task_id=tid, artifact_version=version,
                              declared_base_sha256=change["before_sha256"],
                              managed_over_declared_sha256=file["sha256"])
                continue
            declared_base = file.get("base_sha256")
            cross_group = prior and prior["group_id"] != row["group_id"]
            if change["before_sha256"] is not None and (cross_group or prior is None):
                if declared_base != change["before_sha256"]:
                    _deny("shared_path_base_mismatch", path=path, declared=declared_base,
                          expected=change["before_sha256"], group_id=row["group_id"])
            elif declared_base is not None and declared_base != change["before_sha256"]:
                _deny("shared_path_base_mismatch", path=path, declared=declared_base,
                      expected=change["before_sha256"], group_id=row["group_id"])
            change.update(writer="artifact", task_id=tid, artifact_version=version,
                          declared_base_sha256=declared_base)
        elif path in managed_paths and outcome.tree_files.get(path) == change["after_sha256"]:
            change.update(writer="merger_managed", declared_base_sha256=change["before_sha256"])
        elif path in {"contracts/tech_profile.yaml", "contracts/state_events.json",
                      "contracts/asset_schemas.json"}:
            # Authoritative contract files written by the merger/workspace
            # (write_contracts_to_main), not by the producing group; their
            # digests are bound by plan/contract hashes elsewhere.
            change.update(writer="contract_managed", declared_base_sha256=change["before_sha256"])
        elif path.startswith("game/src/generated/"):
            # Merger-generated indexes (narrative/audio/art registries).
            change.update(writer="merger_managed", declared_base_sha256=change["before_sha256"])
        elif path in _PLATFORM_MANAGED_HARNESS_PATHS:
            # Authoritative replay harness & shared platform runtimes injected by the engine plugin.
            change.update(writer="merger_managed", declared_base_sha256=change["before_sha256"])
        elif contract and (path in (contract.scenario_files or {}) or (is_seam_scenario_path(path) and path in (contract.scenario_files or {}))):
            # Approved scenario files (incl. game/tests/scenarios/seams/*) are authored by
            # the scenario process, not the producing group; their digest is bound by the
            # release contract (verify_scenario_binding above).
            change.update(writer="scenario_managed", declared_base_sha256=change["before_sha256"])
        elif "/.godot/" in f"/{path}" or path.startswith(".godot/") or path.endswith((".import",".uid")):
            # Godot editor/build 生成目录（.godot/.gdignore 等）非生产者内容，
            # 归属为引擎生成件，不要求生产者声明。
            change.update(writer="engine_generated", declared_base_sha256=change["before_sha256"])
        elif path in removed and change["after_sha256"] is None and (
                prior and prior["group_id"] == row["group_id"]):
            change.update(writer="replacement", declared_base_sha256=change["before_sha256"])
        else:
            _deny("unattributed_candidate_change", path=path, group_id=row["group_id"])
    result = {
        **identity, "schema_version": "total-release-receipt/v1", "origin": "native",
        "authorization": authorization, "changes": changes,
        "release_binding": contract.identity if contract else None,
        "artifact_files_sha256": stable_json_sha256({path: file["sha256"]
                                                     for path, (_, _, file) in declared.items()}),
        "verification_sha256": stable_json_sha256(outcome.verification),
    }
    if unchanged_managed:
        result["unchanged_managed"] = unchanged_managed
    return {**result, "receipt_sha256": stable_json_sha256(result)}


def previous_writers(git, head, packages, *, extra_receipts=()):
    by_commit = {row.get("candidate_commit"): row for row in packages}
    extras = {receipt["candidate_commit"]: receipt for receipt in extra_receipts}
    writers = {}
    for commit in run_git(git, ["rev-list", "--first-parent", "--reverse", head]).splitlines()[1:]:
        row = by_commit.get(commit)
        receipt = ((row.get("receipt") or {}).get("release_receipt") if row else extras.get(commit)) or {}
        for path, change in (receipt.get("changes") or {}).items():
            writers[path] = {"group_id": receipt["group_id"], "after_sha256": change["after_sha256"]}
    return writers


def verify_release_history(git, head, packages, *, extra_receipts=()):
    """Check every landed delta, including superseded writes, against its receipt."""
    by_commit = {row.get("candidate_commit"): row for row in packages if row.get("candidate_commit")}
    extras = {receipt["candidate_commit"]: receipt for receipt in extra_receipts}
    commits = run_git(git, ["rev-list", "--first-parent", "--reverse", head]).splitlines()
    base = commits[0]
    writers = {}
    evidence = []
    path_history = {}
    for commit in commits[1:]:
        row = by_commit.get(commit)
        receipt = ((row.get("receipt") or {}).get("release_receipt") if row else extras.get(commit))
        if not isinstance(receipt, dict):
            _deny("release_receipt_missing", commit=commit, group_id=row.get("group_id") if row else None)
        checked = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
        if receipt.get("receipt_sha256") != stable_json_sha256(checked):
            _deny("release_receipt_digest_mismatch", commit=commit)
        if row and any(receipt.get(key) != value for key, value in _row_identity(row).items()):
            _deny("release_receipt_identity_mismatch", commit=commit)
        if row:
            payload = row.get("payload") or {}
            authorization = ((payload.get("group_entry") or {}).get("release_authorization"))
            if receipt.get("origin") == "audit_backfill":
                authorization = (row.get("receipt") or {}).get("backfill_original_authorization")
            if not authorization or receipt.get("authorization") != authorization:
                _deny("release_receipt_authorization_mismatch", commit=commit)
            declared = _declared_files(payload.get("artifacts") or {})
            recorded_changes = receipt.get("changes") or {}
            unchanged_managed = receipt.get("unchanged_managed") or {}
            declared_map = {path: file["sha256"]
                            for path, (_, _, file) in declared.items()}
            if receipt.get("artifact_files_sha256") != stable_json_sha256(declared_map):
                # Audit backfill: reverification re-normalizes SYS artifacts
                # deterministically, so the receipt binds the normalized
                # declared digests while the immutable payload keeps the
                # originals.  unchanged_managed records both digests per
                # path (receipt-digest bound); reconstruct and compare.
                substituted = dict(declared_map)
                for path, entry in unchanged_managed.items():
                    if path in substituted and isinstance(entry, dict) \
                            and entry.get("backfill_reverified_sha256") \
                            and entry.get("declared_sha256") == entry["backfill_reverified_sha256"]:
                        substituted[path] = entry["declared_sha256"]
                if receipt.get("artifact_files_sha256") != stable_json_sha256(substituted):
                    _deny("release_receipt_artifact_mismatch", commit=commit)
            used_unchanged = set()
            for path, (_, _, file) in declared.items():
                actual = _blob_digest(git, commit, path)
                if actual == file["sha256"]:
                    entry = unchanged_managed.get(path)
                    if isinstance(entry, dict) \
                            and entry.get("verified_sha256") == actual \
                            and entry.get("backfill_reverified_sha256") \
                            and entry.get("declared_sha256") == entry["backfill_reverified_sha256"]:
                        used_unchanged.add(path)
                    continue
                recorded = recorded_changes.get(path) or {}
                if (recorded.get("writer") == "merger_managed"
                        and recorded.get("after_sha256") == actual
                        and recorded.get("managed_over_declared_sha256") == file["sha256"]):
                    continue
                if (path not in recorded_changes and actual is not None
                        and unchanged_managed.get(path) == {
                            "declared_sha256": file["sha256"], "verified_sha256": actual}
                        and _blob_digest(git, base, path) == actual
                        and (writers.get(path) or {}).get("writer") == "merger_managed"):
                    used_unchanged.add(path)
                    continue
                entry = unchanged_managed.get(path)
                if (path in _PLATFORM_MANAGED_HARNESS_PATHS
                        and isinstance(entry, dict)
                        and entry.get("harness_template_drift") is True
                        and entry.get("declared_sha256") == file["sha256"]
                        and entry.get("verified_sha256") == actual
                        and entry.get("backfill_reverified_sha256")):
                    # 回放 harness 模板在历史合流后升级：回填回执
                    # 三摘要齐备（声明/历史 blob/复验模板），接受。
                    used_unchanged.add(path)
                    continue
                _deny("release_receipt_artifact_mismatch", commit=commit, path=path)
            if set(unchanged_managed) != used_unchanged:
                _deny("release_receipt_managed_binding_mismatch", commit=commit)
        elif receipt.get("origin") != "optional_withdrawal" or not receipt.get("authorization"):
            _deny("unknown_release_receipt_origin", commit=commit)
        if (receipt.get("integration_base"), receipt.get("candidate_tree")) != (base, head_tree(git, commit)):
            _deny("release_receipt_tree_mismatch", commit=commit)
        changes = _changes(git, base, commit)
        recorded = receipt.get("changes") or {}
        if set(recorded) != set(changes):
            _deny("release_receipt_change_set_mismatch", commit=commit)
        for path, change in changes.items():
            event = recorded[path]
            if any(event.get(key) != value for key, value in change.items()):
                _deny("release_receipt_path_mismatch", commit=commit, path=path)
            if row and event.get("writer") == "artifact":
                source = declared.get(path)
                if not source or (event.get("task_id"), event.get("artifact_version"),
                                   event.get("declared_base_sha256")) != (
                                       source[0], source[1], source[2].get("base_sha256")):
                    _deny("release_receipt_write_authorization_mismatch", commit=commit, path=path)
            prior = writers.get(path)
            if (event.get("writer") == "artifact" and change["before_sha256"] is not None
                    and (prior is None or prior["group_id"] != receipt["group_id"])
                    and event.get("declared_base_sha256") != change["before_sha256"]):
                _deny("shared_path_base_mismatch", commit=commit, path=path)
            writers[path] = {**event, "group_id": receipt["group_id"], "commit": commit,
                             "integration_base": base}
            path_history.setdefault(path, []).append(writers[path])
        evidence.append(receipt["receipt_sha256"])
        base = commit
    for path, event in writers.items():
        if _blob_digest(git, head, path) != event["after_sha256"]:
            _deny("release_head_file_mismatch", path=path, commit=head)
    return {"head_commit": head, "receipts": evidence, "last_writes": writers,
            "path_history": path_history}


def optional_withdrawal_paths(history, group_id):
    restore = {}
    for path, events in history["path_history"].items():
        if path == ".se-total.json":
            continue
        affected = [index for index, event in enumerate(events)
                    if event["group_id"] == group_id and event["writer"] != "withdrawal"]
        if not affected:
            continue
        start = affected[0]
        if any(event["group_id"] != group_id for event in events[start:]):
            _deny("optional_withdrawal_shared_path", group_id=group_id, path=path)
        restore[path] = events[start]["integration_base"] if events[start]["before_sha256"] else None
    return restore


def build_withdrawal_receipt(git, group_id, base, commit, sources, contract, failure_sha256):
    changes = _changes(git, base, commit)
    for path, change in changes.items():
        if path == ".se-total.json":
            change.update(writer="withdrawal_metadata", declared_base_sha256=change["before_sha256"])
            continue
        if path not in sources:
            _deny("optional_withdrawal_unattributed_change", group_id=group_id, path=path)
        source = sources[path]
        expected = _blob_digest(git, source, path) if source else None
        if change["after_sha256"] != expected:
            _deny("optional_withdrawal_restore_mismatch", group_id=group_id, path=path)
        change.update(writer="withdrawal", declared_base_sha256=change["before_sha256"],
                      restored_from=source)
    result = {
        "schema_version": "total-release-receipt/v1", "origin": "optional_withdrawal",
        "group_id": group_id, "candidate_commit": commit, "integration_base": base,
        "candidate_tree": head_tree(git, commit), "authorization": contract.identity,
        "failure_sha256": failure_sha256, "changes": changes,
    }
    return {**result, "receipt_sha256": stable_json_sha256(result)}


HTML_ENTRY_ENGINES = {"html5-web", "web-canvas-ts"}
GODOT_ENTRY_ENGINE = "godot4-2d"
RELEASE_ENTRY_ENGINES = HTML_ENTRY_ENGINES | {GODOT_ENTRY_ENGINE}
#: 真实入口验证强度等级（写入发布证据并在文档明示差异）：
#: HTML 经真实浏览器指针点击并观察 DOM 状态；Godot 无头脚本直调 se_drive(action)
#: 方法（未注入 InputEvent，属不同强度等级，不能等同浏览器真实点击）。
ENTRY_VERIFICATION_STRENGTH = {
    "html5-web": "REAL_BROWSER_POINTER_CLICK_OBSERVED_STATE",
    "web-canvas-ts": "REAL_BROWSER_POINTER_CLICK_OBSERVED_STATE",
    "godot4-2d": "HEADLESS_DIRECT_SE_DRIVE_CALL",
}


def entry_verification_strength(engine):
    return ENTRY_VERIFICATION_STRENGTH.get(str(engine or ""), "UNKNOWN")
RELEASE_ENTRY_PATHS = {
    "html5-web": "game/index.html",
    "web-canvas-ts": "game/index.html",
    GODOT_ENTRY_ENGINE: "game/project.godot",
}


def expected_entry_steps(contract):
    """Approved entry steps in evidence shape, for accept-time comparison."""
    cases = contract.godot_cases if contract.engine == GODOT_ENTRY_ENGINE else contract.html_cases
    return [
        {"case": case.id, "step": step.id, "outcome": step.outcome}
        for case in cases for step in case.steps
    ]


def run_release_entry(checkout, contract):
    """Run the real-entry gate for the contract's engine.

    Returns ``(entry_path, completed_steps)``.  Unsupported engines and
    missing/failing entry evidence raise; nothing passes by default.
    """
    if contract.engine in HTML_ENTRY_ENGINES:
        from .html_release_entry import run_html_entry

        steps = run_html_entry(
            checkout, contract.html_cases,
            browser_executable=contract.browser_executable,
            verify_playability=True)
    elif contract.engine == GODOT_ENTRY_ENGINE:
        from .godot_release_entry import run_godot_entry

        steps = run_godot_entry(
            checkout, contract.godot_cases,
            godot_executable=contract.godot_executable)
    else:
        _deny("release_entry_unsupported", engine=contract.engine)
    if steps != expected_entry_steps(contract):
        _deny("real_entry_evidence_missing_or_stale", engine=contract.engine)
    return RELEASE_ENTRY_PATHS[contract.engine], steps


def verify_entry_evidence(contract, evidence, gate, head_commit, head_tree_value):
    """Accept-time re-check that entry evidence matches this contract/tree."""
    if (
        any(evidence.get(key) != value for key, value in gate.items())
        or evidence.get("head_commit") != head_commit
        or evidence.get("head_tree") != head_tree_value
        or evidence.get("engine") != contract.engine
        or evidence.get("entry") != RELEASE_ENTRY_PATHS.get(contract.engine)
        or evidence.get("entry_result") != "PASS"
        or evidence.get("steps") != expected_entry_steps(contract)
        or not expected_entry_steps(contract)
        or (evidence.get("verification_strength") is not None
            and evidence.get("verification_strength") != entry_verification_strength(contract.engine))
    ):
        _deny("real_entry_evidence_missing_or_stale", engine=contract.engine)
    return True


def create_verified_tag(git, tag, head):
    """Verify main and create a new tag in the same Git ref transaction."""
    commands = f"start\nverify refs/heads/main {head}\ncreate refs/tags/{tag} {head}\nprepare\ncommit\n"
    try:
        # Feed raw LF bytes: text-mode stdin on Windows translates newlines to
        # CRLF and Git's --stdin protocol rejects every command line.
        result = subprocess.run(["git", "update-ref", "--stdin"], cwd=git.repo_dir,
                                input=commands.encode("utf-8"), capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError(ERR_GIT_ERROR, str(exc)) from exc
    if result.returncode:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        _deny("release_tag_transaction_failed", head_commit=head, detail=detail)
