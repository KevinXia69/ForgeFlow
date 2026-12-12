"""Compatibility imports for the shared control-database quotas."""
from ..control.quotas import GLOBAL_TENANT, KINDS, QuotaError, QuotaLimits, QuotaStore

__all__ = ["GLOBAL_TENANT", "KINDS", "QuotaError", "QuotaLimits", "QuotaStore"]
