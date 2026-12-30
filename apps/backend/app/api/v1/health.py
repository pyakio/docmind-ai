"""Compatibility module for health router.

Provides backward compatibility for existing imports from app.api.v1.health.
Canonical path: app.api.v1.endpoints.health
"""

from app.api.v1.endpoints.health import router, health_check

__all__ = ["router", "health_check"]
