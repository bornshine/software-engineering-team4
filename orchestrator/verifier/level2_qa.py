"""Backward-compatible shim: implementation sank to ``se_contracts.level2_qa``.

The old module path is aliased to the sunk module object (not merely re-exported)
so existing monkeypatch targets such as
``orchestrator.verifier.level2_qa.open_http_request`` keep patching the globals
that ``run_level2_qa`` actually reads, exactly as before the move.
"""

import sys as _sys

from se_contracts import level2_qa as _impl
from se_contracts.level2_qa import (  # noqa: F401  (explicit public names)
    build_l2_review_messages,
    collect_artifact_excerpts,
    run_level2_qa,
    should_require_spot_check,
)

_sys.modules[__name__] = _impl
