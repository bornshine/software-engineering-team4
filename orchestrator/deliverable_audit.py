"""交付物真实性审计 shim：实现已下沉 se_contracts.deliverable_audit（v6.2 SSOT 口径）。"""

from se_contracts.deliverable_audit import ENGINE_SELECTION_ALLOWED, audit_deliverable

__all__ = ["ENGINE_SELECTION_ALLOWED", "audit_deliverable"]
