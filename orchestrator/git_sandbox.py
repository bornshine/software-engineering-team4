"""Backward-compatible shim: implementation sank to ``se_contracts.git_sandbox``.

The old module path is aliased to the sunk module object (not merely re-exported)
so identity, monkeypatching and ``isinstance`` behave exactly as before the move.
"""

import sys as _sys

from se_contracts import git_sandbox as _impl
from se_contracts.git_sandbox import GitSandbox  # noqa: F401  (explicit public name)

_sys.modules[__name__] = _impl
