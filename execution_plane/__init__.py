"""Independent L3 Execution Plane package (zero imports from orchestrator or deliberation)."""

from .ai import Calls, ExecutionAiRunner, Model, Producer, ProjectWorkers, Roster, materialize, validated_roster
from .artifacts import artifact_bytes, artifact_file, artifact_preview, artifact_text
from .asset_synth import materialize_assets, synthesize_svg_bytes, synthesize_wav_bytes
from .config import DISCIPLINES, ExecutionTemplate, GroupPolicy, ItemPolicy, load_templates
from .escalation import EscalationPolicy, default_escalation_policies, resolve_escalation, rework_breakdown
from .mock_producer import MockWorker, ProducerResult, mock_output_paths
from .plan import build_execution_plan, group_blockers
from .remote import ExecutionSpool, payload_bytes
from .server import ExecutionHTTPServer, ExecutionRequestHandler, StandaloneExecutionRuntime, is_local_operator
from .service import ExecutionService, dispatch_blocker, integration_baseline

__all__ = [
    "DISCIPLINES",
    "Calls",
    "ExecutionAiRunner",
    "ExecutionHTTPServer",
    "ExecutionRequestHandler",
    "ExecutionService",
    "ExecutionSpool",
    "EscalationPolicy",
    "ExecutionTemplate",
    "GroupPolicy",
    "ItemPolicy",
    "MockWorker",
    "Model",
    "Producer",
    "ProducerResult",
    "ProjectWorkers",
    "Roster",
    "StandaloneExecutionRuntime",
    "TotalMerger",
    "MergeReceipt",
    "QaFinalReport",
    "FinalDelivery",
    "IntegrationSnapshot",
    "artifact_bytes",
    "artifact_file",
    "artifact_preview",
    "artifact_text",
    "build_execution_plan",
    "dispatch_blocker",
    "group_blockers",
    "integration_baseline",
    "is_local_operator",
    "load_templates",
    "materialize",
    "materialize_assets",
    "mock_output_paths",
    "payload_bytes",
    "synthesize_svg_bytes",
    "synthesize_wav_bytes",
    "validated_roster",
]


_LAZY_EXPORTS = {
    # TotalMerger is imported lazily so the package stays importable before
    # execution_plane/total_merger.py lands (bornshinenew integration window).
    "TotalMerger": (".total_merger", "TotalMerger"),
    "MergeReceipt": ("se_contracts.integration", "MergeReceipt"),
    "QaFinalReport": ("se_contracts.integration", "QaFinalReport"),
    "FinalDelivery": ("se_contracts.integration", "FinalDelivery"),
    "IntegrationSnapshot": ("se_contracts.integration", "IntegrationSnapshot"),
}


def __getattr__(name):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(target[0], __package__)
    return getattr(module, target[1])
