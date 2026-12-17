"""Backward-compatible shim: implementation sank to ``se_contracts.integration_workspace``.

The sunk ``WorkspaceManager`` takes ``(workspace_root, state_root,
evidence_log_writer)`` and knows nothing about the orchestrator ``StateStore``.
This shim keeps the legacy call shape ``WorkspaceManager(workspace_root, store)``
working (engine.py, tests) by translating the store into
``(store.state_root, store.write_evidence_log)`` and keeping ``.store`` attached
for existing callers (e.g. ``execution_plane/service.py`` reads
``workspace_mgr.store.guard`` / ``.load_session``). The new call shape
``WorkspaceManager(workspace_root, state_root, evidence_log_writer)`` is also
accepted here; new code should import from ``se_contracts.integration_workspace``
directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from se_contracts.integration_workspace import (  # noqa: F401  (re-exported names)
    EvidenceLogWriter,
    IntegrationWorkspace,
    _contained_child,
    _safe_identifier,
    _safe_relative_parts,
    _snapshot_tree,
)
from se_contracts.integration_workspace import WorkspaceManager as _SunkWorkspaceManager

from .state_store import StateStore  # noqa: F401  (legacy module-level name)

__all__ = [
    "WorkspaceManager",
    "IntegrationWorkspace",
    "EvidenceLogWriter",
    "StateStore",
]


class WorkspaceManager(_SunkWorkspaceManager):
    """Legacy-signature adapter over the sunk integration workspace manager."""

    def __init__(
        self,
        workspace_root: Path,
        store_or_state_root: Any,
        evidence_log_writer: Optional[EvidenceLogWriter] = None,
    ) -> None:
        if hasattr(store_or_state_root, "state_root") and hasattr(
            store_or_state_root, "write_evidence_log"
        ):
            store = store_or_state_root
            super().__init__(
                workspace_root,
                store.state_root,
                evidence_log_writer or store.write_evidence_log,
            )
            self.store = store
        else:
            super().__init__(workspace_root, store_or_state_root, evidence_log_writer)
            self.store = None
