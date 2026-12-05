"""Opt-in analytics-candidate route registrar for staging applications.

This module deliberately has no dependency on the production app factory. A
staging composition root must opt in and provide both read and write
permissions explicitly; rollback is the absence of registration.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import Depends, FastAPI, Response

from .hubanalytics.api_routes import PRIVATE

_ENABLED = {"1", "true", "yes"}


def _private_response(response: Response) -> None:
    response.headers.update(PRIVATE)


def register_candidate_routes(
    app: FastAPI,
    connection: Any,
    read_auth: list,
    *,
    write_auth: list,
    enabled: bool | None = None,
) -> bool:
    """Register candidate reads and confirmation only when staging is enabled.

    ``write_auth`` is intentionally mandatory and must be non-empty. The
    registrar never derives write permission from read permission or from an
    environment token. Returning ``False`` is the rollback-safe no-op path.
    """
    if not read_auth:
        raise ValueError("candidate_read_authentication_required")
    if not write_auth:
        raise ValueError("candidate_write_authentication_required")
    if enabled is None:
        enabled = os.environ.get("PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES", "").lower() in _ENABLED
    if not enabled:
        return False

    from .hubanalytics.body_mass import register_body_mass_routes
    from .hubanalytics.durability import register_durability_routes
    from .hubanalytics.heart_zones import register_heart_zone_routes
    from .hubanalytics.weekly_load import register_weekly_load_routes

    candidate_read_auth = [*read_auth, Depends(_private_response)]
    register_body_mass_routes(app, connection, candidate_read_auth)
    register_durability_routes(app, connection, candidate_read_auth)
    register_heart_zone_routes(app, connection, candidate_read_auth, write_auth=write_auth)
    register_weekly_load_routes(app, connection, candidate_read_auth)
    return True
