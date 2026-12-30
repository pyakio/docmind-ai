"""Compatibility module for auth router and dependencies.

Provides backward compatibility for existing imports from app.api.v1.auth.
Canonical paths:
- Router: app.api.v1.endpoints.auth.router
- Dependencies: app.api.deps
"""

from app.api.v1.endpoints.auth import router, register, login, read_current_user, forgot_password, google_login
from app.api.deps import (
    get_current_user,
    oauth2_scheme,
    check_register_rate_limit,
    check_login_rate_limit,
)

__all__ = [
    "router",
    "register",
    "login",
    "read_current_user",
    "forgot_password",
    "google_login",
    "get_current_user",
    "oauth2_scheme",
    "check_register_rate_limit",
    "check_login_rate_limit",
]
