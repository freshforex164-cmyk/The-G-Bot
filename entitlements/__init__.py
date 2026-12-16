"""G-Bot Entitlement and Access Control Package."""
from __future__ import annotations

from .config import EntitlementConfig, load_entitlement_config
from .models import AccessResult, EntitlementStatus, Feature, UserEntitlement
from .repository import (
    EntitlementRepository,
    InMemoryEntitlementRepository,
    PostgresEntitlementRepository,
)
from .service import EntitlementService

__all__ = [
    "AccessResult",
    "EntitlementConfig",
    "EntitlementRepository",
    "EntitlementService",
    "EntitlementStatus",
    "Feature",
    "InMemoryEntitlementRepository",
    "PostgresEntitlementRepository",
    "UserEntitlement",
    "load_entitlement_config",
]
