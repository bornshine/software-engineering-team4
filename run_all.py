"""One-command launcher spinning up independent L2 (Orchestrator), L3 (Execution Plane), and Studio portal."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import yaml

KEY_ENV_SEND = "SE_ORCHESTRATOR_KEY"
KEY_ENV_RECEIVE = "SE_EXECUTION_KEY"
CHANNEL_KEY_DIR = ".channel_keys"


def _valid_key(value: str | None) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{64}", value or ""))


def _first_explicit_key(base_env: dict[str, str], names: tuple[str, ...]) -> str | None:
    """Return the first non-empty valid 32-byte hex key from explicit env names."""
    for name in names:
        value = str(base_env.get(name) or "").strip()
        if _valid_key(value):
            return value
    return None


def _channel_key_path(spool_dir: Path, channel_id: str) -> Path:
    # channel_id is validated by _resolve_channel_id before this helper is called.
    return spool_dir / CHANNEL_KEY_DIR / f"{channel_id}.json"


def _read_channel_keys(path: Path) -> tuple[str, str] | None:
    try:
        if not path.is_file():
            return None
        # Tighten permissions on legacy key files as well (best effort on Windows).
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        orch_key = str(data.get("orchestrator_key") or "").strip()
        exec_key = str(data.get("execution_key") or "").strip()
        if not _valid_key(orch_key) or not _valid_key(exec_key):
            return None
        if orch_key.lower() == exec_key.lower():
            return None
        return orch_key.lower(), exec_key.lower()
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _write_channel_keys(path: Path, channel_id: str, orch_key: str, exec_key: str) -> None:
    """Persist per-channel keys atomically with owner-only permissions, never logging them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    payload = json.dumps(
        {
            "version": 1,
            "channel_id": channel_id,
            "orchestrator_key": orch_key,
            "execution_key": exec_key,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_spool_channel_keys(
    spool_dir: Path,
    channel_id: str,
    base_env: dict[str, str],
) -> tuple[str, str]:
    """Resolve or create the protocol key pair bound to one spool channel.

    Explicit env configuration always wins (ORCHESTRATOR_API_TOKEN /
    SE_ORCHESTRATOR_KEY for the orchestrator send key and SE_EXECUTION_KEY for
    the execution send key).  When a side is not explicitly configured, the
    previously persisted key for the same channel is reused so restarting with
    the same channel keeps verifying earlier spool messages instead of rotating
    keys on every launch.  Only the existing 32-byte hex HMAC scheme is used.
    """
    key_path = _channel_key_path(spool_dir, channel_id)
    stored = _read_channel_keys(key_path)
    stored_orch, stored_exec = stored if stored else (None, None)
    explicit_orch = _first_explicit_key(base_env, ("ORCHESTRATOR_API_TOKEN", KEY_ENV_SEND))
    explicit_exec = _first_explicit_key(base_env, (KEY_ENV_RECEIVE,))
    orch_key = explicit_orch or stored_orch or secrets.token_hex(32)
    exec_key = explicit_exec or stored_exec or secrets.token_hex(32)
    if exec_key.lower() == orch_key.lower():
        # Direction keys must differ (execution remote rejects equal keys).
        exec_key = secrets.token_hex(32)
    orch_norm, exec_norm = orch_key.lower(), exec_key.lower()
    if stored is None or stored[0] != orch_norm or stored[1] != exec_norm:
        _write_channel_keys(key_path, channel_id, orch_norm, exec_norm)
    resolved_orch = explicit_orch if explicit_orch is not None and explicit_orch.lower() == orch_norm else orch_norm
    resolved_exec = explicit_exec if explicit_exec is not None and explicit_exec.lower() == exec_norm else exec_norm
    return resolved_orch, resolved_exec


def _resolve_channel_id(spool_dir: Path, requested: str) -> str:
    if requested:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", requested):
            raise SystemExit("通道 ID 须为 1 至 64 位字母、数字、下划线或连字符。")
        return requested
    marker = spool_dir / ".channel_id"
    if marker.is_file():
        saved = marker.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", saved):
            return saved
    channel_id = uuid4().hex
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(channel_id + "\n", encoding="utf-8")
    return channel_id


def _load_base_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def build_runtime_configs(
    base_dir: Path,
    *,
    mock: bool,
    l2_state: Path | None,
    l2_workspace: Path | None,
    l3_state: Path | None,
    handoff_root: Path | None,
    template_cfg: dict | None = None,
) -> tuple[dict, dict]:
    """构建 run_all 临时 L2 / L3 运行配置（纯函数，便于防回归单测）。

    安全约束：
    - ``--runtime-root`` 下 L3 与 L2 共享同一 ``handoff_root``，否则 L3 会以
      仓库默认白名单拒绝 runtime-root 内生成的交接包；
    - 仅 ``--mock`` 时允许写入 ``allow_mock_verification_for_tests``，非 mock
      模式即使原始 yaml 残留该测试开关也必须强制剥离。
    """
    l2_cfg = _load_base_yaml(base_dir / "orchestrator_runtime.yaml")
    if l2_state is not None:
        l2_cfg["state_root"] = str(l2_state)
        l2_cfg["workspace_root"] = str(l2_workspace)
        l2_cfg["handoff_root"] = str(handoff_root)
    if mock:
        test_mode = l2_cfg.get("test_mode")
        if not isinstance(test_mode, dict):
            test_mode = {}
            l2_cfg["test_mode"] = test_mode
        test_mode["allow_mock_verification_for_tests"] = True
    else:
        test_mode = l2_cfg.get("test_mode")
        if isinstance(test_mode, dict):
            test_mode.pop("allow_mock_verification_for_tests", None)
    l2_cfg.update(dict(template_cfg or {}))
    l2_cfg.pop("execution_remote", None)

    l3_cfg: dict = {
        "state_root": str(l3_state) if l3_state is not None else ".execution_plane/",
        **dict(template_cfg or {}),
    }
    if handoff_root is not None:
        l3_cfg["handoff_root"] = str(handoff_root)
    # 可选运营覆盖：基础配置中显式声明的 total_release_contracts 原样透传给
    # L3；缺省时不注入，由 L3 从权威冻结 published_plan 自动派生通用合同。
    operator_contracts = l2_cfg.get("total_release_contracts")
    if isinstance(operator_contracts, list) and operator_contracts:
        l3_cfg["total_release_contracts"] = [
            dict(item) if isinstance(item, dict) else item for item in operator_contracts
        ]
    return l2_cfg, l3_cfg


def configure_execution_integration(l2_cfg: dict, l3_cfg: dict, base_dir: Path) -> None:
    from orchestrator.integration_contract import resolve_integration_owner

    owner = resolve_integration_owner(l2_cfg)
    l2_cfg["integration_owner"] = l3_cfg["integration_owner"] = owner
    if owner == "execution":
        l3_cfg["delegation"] = dict(l2_cfg.get("delegation") or {})
        l2_cfg["delegated_git_root"] = str(
            (base_dir / l3_cfg["state_root"] / "total_integration").resolve()
        )


def prepare_runtime_env(
    base_env: dict[str, str],
    shared_blob_dir: Path,
) -> dict[str, str]:
    """Build child-process env with a consistent orchestrator token / protocol key.

    ``orchestrator/server.py`` reads ``ORCHESTRATOR_API_TOKEN`` while the
    protocol bridge / legacy docs use ``SE_ORCHESTRATOR_KEY``.  Keep both names
    bound to the same secret so a single run_all launch has coherent auth, and
    preserve an existing value from either name (or fall back to
    ``SE_EXECUTION_KEY`` / a fresh random secret) for backward compatibility.
    ``SE_EXECUTION_KEY`` remains a separate directional key when not supplied.
    """
    env = dict(base_env)
    shared_token = (
        str(env.get("ORCHESTRATOR_API_TOKEN") or "").strip()
        or str(env.get("SE_ORCHESTRATOR_KEY") or "").strip()
        or str(env.get("SE_EXECUTION_KEY") or "").strip()
        or secrets.token_hex(32)
    )
    env["ORCHESTRATOR_API_TOKEN"] = shared_token
    env["SE_ORCHESTRATOR_KEY"] = shared_token
    if not str(env.get("SE_EXECUTION_KEY") or "").strip():
        env["SE_EXECUTION_KEY"] = secrets.token_hex(32)
    env["SE_SHARED_BLOB_DIR"] = str(shared_blob_dir)
    return env


def _inspect_persisted_l3_binding(l3_state_dir: Path) -> tuple[str | None, list | None, bool]:
    """Inspect existing execution.sqlite3 binding and whether any project data exists."""
    import sqlite3

    db_path = l3_state_dir / "execution.sqlite3"
    if not db_path.is_file():
        return None, None, False
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_remote_binding'"
            ).fetchone()
            parsed = None
            mode = None
            if tbl:
                row = con.execute("SELECT binding FROM execution_remote_binding WHERE slot=1").fetchone()
                if row and row[0]:
                    candidate = json.loads(row[0])
                    if isinstance(candidate, list) and candidate:
                        parsed = candidate
                        proto = str(candidate[0] or "").strip().lower()
                        if proto == "http-bridge/v1":
                            mode = "http"
                        elif proto == "exec-protocol/v2":
                            mode = "spool"
            has_data = False
            for table in (
                "execution_plans",
                "execution_groups",
                "execution_outbox",
                "execution_inbox",
                "total_packages",
            ):
                exists = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if exists and con.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    has_data = True
                    break
            return mode, parsed, has_data
        finally:
            con.close()
    except (OSError, ValueError, sqlite3.Error):
        return None, None, False


def _clear_empty_l3_binding(l3_state_dir: Path) -> bool:
    """Clear a stale empty spool binding so auto mode can upgrade cleanly to multi-project http."""
    import sqlite3

    db_path = l3_state_dir / "execution.sqlite3"
    if not db_path.is_file():
        return False
    try:
        con = sqlite3.connect(str(db_path))
        try:
            with con:
                con.execute("DELETE FROM execution_remote_binding WHERE slot=1")
            return True
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return False


def _detect_persisted_l3_transport(l3_state_dir: Path) -> str | None:
    """Inspect existing execution.sqlite3 binding to prevent silent transport mismatch 500s."""
    mode, _, _ = _inspect_persisted_l3_binding(l3_state_dir)
    return mode


def main() -> None:
    parser = argparse.ArgumentParser(description="一键拉起独立解耦的三层服务（L1+L2+L3 + Studio 轻聚合门户）")
    parser.add_argument("--studio-port", type=int, default=8080, help="Studio 统一门户端口 (默认 8080)")
    parser.add_argument(
        "--exec-port",
        "--execution-port",
        dest="exec_port",
        type=int,
        default=8081,
        help="独立第三层执行服务端口 (默认 8081；兼容 --execution-port)",
    )
    parser.add_argument("--shared-blob-dir", default=".shared_artifacts", help="HTTP 模式共享产物目录（默认 .shared_artifacts）")
    parser.add_argument(
        "--transport",
        choices=("auto", "spool", "http"),
        default="auto",
        help="L2↔L3 传输模式：auto（默认，新库/空旧库用多项目 http，带数据旧库自动匹配已有绑定）/ spool / http",
    )
    parser.add_argument("--mock", action="store_true", help="Mock 离线仿真模式")
    parser.add_argument("--execution-demo", action="store_true", help="两端加载内置西游执行模板（同一模板）")
    parser.add_argument("--execution-template", action="append", metavar="YAML", help="两端显式加载同一执行模板 YAML")
    parser.add_argument("--demo-seed", action="store_true", help="预置第一层演示项目")
    parser.add_argument(
        "--project-id",
        default="",
        help="仅 spool 单项目通道使用：绑定的项目 ID（显式传入时自动选择 spool；未传且走 spool 时回退 xiyou-nverguo）",
    )
    parser.add_argument("--spec-version", default="", help="仅 spool 单项目通道使用：绑定的规格版本（默认 v1.0.0）")
    parser.add_argument("--channel-id", default="", help="仅 spool 单项目通道使用：可选固定通道 ID；默认在通道目录内持久生成")
    parser.add_argument("--runtime-root", default="", help="隔离状态根目录；留空沿用仓库默认状态目录")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    runtime_root = Path(args.runtime_root).resolve() if args.runtime_root else None
    if runtime_root is not None:
        runtime_root.mkdir(parents=True, exist_ok=True)
        spool_dir = runtime_root / "spool"
        l2_state = runtime_root / "orchestrator" / "state"
        l2_workspace = runtime_root / "orchestrator" / "workspace"
        l3_state = runtime_root / "execution" / "state"
        l1_state = runtime_root / "deliberation" / "state"
        l1_memory = runtime_root / "deliberation" / "memory"
        handoff_root = runtime_root / "handoff"
    else:
        spool_dir = base_dir / ".runtime_spool"
        l2_state = None
        l2_workspace = None
        l3_state = None
        l1_state = None
        l1_memory = None
        handoff_root = None
    l3_state_dir = l3_state if l3_state is not None else (base_dir / ".execution_plane")
    persisted_transport, persisted_binding, persisted_has_data = _inspect_persisted_l3_binding(l3_state_dir)
    explicit_spool_args = bool(str(args.project_id or "").strip() or str(args.channel_id or "").strip())
    if args.transport == "auto":
        if explicit_spool_args:
            if persisted_transport == "http" and persisted_has_data:
                raise SystemExit(
                    f"[run_all] 传输模式冲突：目标状态库 {l3_state_dir / 'execution.sqlite3'} 已绑定 "
                    f"多项目 'http'，但本次显式传入了 spool 参数（--project-id / --channel-id）。"
                    f"请移除这些参数，或指定 '--transport spool --runtime-root <新目录>'。"
                )
            if persisted_transport == "http" and not persisted_has_data:
                _clear_empty_l3_binding(l3_state_dir)
            effective_transport = "spool"
        elif persisted_transport == "spool":
            if persisted_has_data:
                effective_transport = "spool"
                saved_chan = str(persisted_binding[1]) if persisted_binding and len(persisted_binding) > 1 else ""
                saved_proj = str(persisted_binding[3]) if persisted_binding and len(persisted_binding) > 3 else ""
                saved_spec = str(persisted_binding[4]) if persisted_binding and len(persisted_binding) > 4 else ""
                if not args.channel_id and saved_chan:
                    args.channel_id = saved_chan
                if not args.project_id and saved_proj:
                    args.project_id = saved_proj
                if not args.spec_version and saved_spec:
                    args.spec_version = saved_spec
                print(
                    f"[run_all] Detected existing spool L3 binding with data ({args.project_id}@{args.spec_version}) "
                    f"in {l3_state_dir / 'execution.sqlite3'}; reusing it. Pass --runtime-root <new_dir> for multi-project http mode.",
                    flush=True,
                )
            else:
                if _clear_empty_l3_binding(l3_state_dir):
                    print(
                        f"[run_all] Cleared stale empty spool binding in {l3_state_dir / 'execution.sqlite3'}; "
                        f"upgrading default transport to multi-project 'http'.",
                        flush=True,
                    )
                effective_transport = "http"
        else:
            effective_transport = "http"
    else:
        if persisted_transport and args.transport != persisted_transport:
            if not persisted_has_data and _clear_empty_l3_binding(l3_state_dir):
                print(
                    f"[run_all] Cleared empty '{persisted_transport}' binding in {l3_state_dir / 'execution.sqlite3'}; "
                    f"switching to '--transport {args.transport}'.",
                    flush=True,
                )
            else:
                raise SystemExit(
                    f"[run_all] 传输模式冲突：目标状态库 {l3_state_dir / 'execution.sqlite3'} 已绑定 "
                    f"'{persisted_transport}'，但本次显式指定了 '--transport {args.transport}'。"
                    f"请改用 '--transport {persisted_transport}'，或指定一个新的 '--runtime-root' 隔离目录。"
                )
        effective_transport = args.transport
    args.transport = effective_transport
    if not str(args.project_id or "").strip():
        args.project_id = "xiyou-nverguo"
    if not str(args.spec_version or "").strip():
        args.spec_version = "v1.0.0"

    shared_blob_dir = spool_dir / "artifacts" if args.transport == "spool" else Path(args.shared_blob_dir)
    if not shared_blob_dir.is_absolute():
        shared_blob_dir = ((runtime_root or base_dir) / shared_blob_dir).resolve()
    shared_blob_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("SE_EXEC_LEAN_VERIFY", "1")
    os.environ.setdefault("SE_SCENARIO_LEAN_MODE", "1")
    env = prepare_runtime_env(os.environ, shared_blob_dir)
    env.setdefault("SE_EXEC_LEAN_VERIFY", "1")
    env.setdefault("SE_SCENARIO_LEAN_MODE", "1")
    env.setdefault("MAGPIE_MAX_CONCURRENCY", "4")

    if args.transport == "spool":
        channel_id = _resolve_channel_id(spool_dir, args.channel_id)
        orch_key, exec_key = resolve_spool_channel_keys(spool_dir, channel_id, os.environ)
    else:
        orch_key, exec_key = resolve_spool_channel_keys(shared_blob_dir, "http-bridge", os.environ)
    env[KEY_ENV_SEND] = orch_key
    env[KEY_ENV_RECEIVE] = exec_key
    env["ORCHESTRATOR_API_TOKEN"] = orch_key

    templates = [str(Path(path).resolve()) for path in (args.execution_template or [])]
    if args.execution_demo:
        demo_tpl = str((base_dir / "examples" / "execution" / "xiyou_v2_full.yaml").resolve())
        if demo_tpl not in templates:
            templates.append(demo_tpl)
    template_cfg: dict = {}
    if templates:
        template_cfg["execution_templates"] = templates

    if args.transport == "spool":
        common_remote = {
            "project_id": args.project_id,
            "spec_version": args.spec_version,
            "channel_id": channel_id,
            "directory": str(spool_dir),
            "protocol": "exec-protocol/v2",
        }
        l2_remote = {
            **common_remote,
            "role": "orchestrator",
            "send_key_env": KEY_ENV_SEND,
            "receive_key_env": KEY_ENV_RECEIVE,
        }
        l3_remote = {
            **common_remote,
            "role": "execution",
            "send_key_env": KEY_ENV_RECEIVE,
            "receive_key_env": KEY_ENV_SEND,
        }

    l2_cfg, l3_cfg = build_runtime_configs(
        base_dir,
        mock=bool(args.mock),
        l2_state=l2_state,
        l2_workspace=l2_workspace,
        l3_state=l3_state,
        handoff_root=handoff_root,
        template_cfg=template_cfg,
    )
    configure_execution_integration(l2_cfg, l3_cfg, base_dir)

    if args.transport == "spool":
        l2_cfg["execution_remote"] = l2_remote
        l3_cfg["execution_remote"] = l3_remote

    config_dir = Path(tempfile.mkdtemp(prefix="se-run-all-"))
    try:
        l2_cfg_path = config_dir / "orchestrator_runtime.generated.yaml"
        l3_cfg_path = config_dir / "execution_plane.generated.yaml"
        l2_cfg_path.write_text(yaml.safe_dump(l2_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        l3_cfg_path.write_text(yaml.safe_dump(l3_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

        studio_cmd = [
            sys.executable,
            "-B",
            "studio_app.py",
            "--port",
            str(args.studio_port),
            "--execution-url",
            f"http://127.0.0.1:{args.exec_port}",
            *(["--shared-blob-dir", str(shared_blob_dir)] if args.transport == "http" else []),
            "--orchestrator-config",
            str(l2_cfg_path),
            *(["--mock"] if args.mock else []),
            *(["--demo-seed"] if args.demo_seed else []),
        ]
        if runtime_root is not None:
            d_cfg = _load_base_yaml(base_dir / "deliberation_runtime.yaml")
            d_cfg["state_root"] = str(l1_state)
            d_cfg["memory_root"] = str(l1_memory)
            d_cfg["handoff_root"] = str(handoff_root)
            d_cfg_path = config_dir / "deliberation_runtime.generated.yaml"
            d_cfg_path.write_text(yaml.safe_dump(d_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
            studio_cmd.extend(["--deliberation-config", str(d_cfg_path)])

        l3_cmd = [
            sys.executable,
            "-B",
            "execution_app.py",
            "--port",
            str(args.exec_port),
            *(["--http-bridge", "--shared-blob-dir", str(shared_blob_dir)] if args.transport == "http" else []),
            "--config",
            str(l3_cfg_path),
            *(["--mock"] if args.mock else []),
        ]

        print(f"[run_all] Starting independent L3 Execution Plane on :{args.exec_port} ...", flush=True)
        p_l3 = subprocess.Popen(l3_cmd, cwd=base_dir, env=env)
        time.sleep(1.0)
        print(
            f"[run_all] Starting Studio Portal (L1 + L2 + proxy -> L3 :{args.exec_port}) on :{args.studio_port} ...",
            flush=True,
        )
        p_studio = subprocess.Popen(studio_cmd, cwd=base_dir, env=env)

        try:
            while p_l3.poll() is None and p_studio.poll() is None:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            for proc in (p_studio, p_l3):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
    finally:
        for leftover in sorted(config_dir.rglob("*"), reverse=True):
            if leftover.is_file():
                leftover.unlink(missing_ok=True)
            elif leftover.is_dir():
                leftover.rmdir()
        config_dir.rmdir()


if __name__ == "__main__":
    main()
