"""Backward-compatible shim: implementation sank to ``se_contracts.harness_bootstrap``.

The old module path is aliased to the sunk module object (not merely re-exported)
so identity and monkeypatching (e.g. ``TEMPLATE_PATH``) behave as before the move.
"""

import sys as _sys

from se_contracts import harness_bootstrap as _impl
from se_contracts.harness_bootstrap import (  # noqa: F401  (explicit public names)
    CANONICAL_REPLAY_CMD,
    HARNESS_REL_PATH,
    TEMPLATE_PATH,
    inject_authoritative_replay_harness,
)

_sys.modules[__name__] = _impl
