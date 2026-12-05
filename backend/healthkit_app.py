"""Compatibility ASGI entrypoint for the unified Personal Health Hub API.

HealthKit routes are mounted by ``app.main.create_app`` and share the existing
runtime database and migration lifecycle. This module does not create a second
HealthKit database or a parallel production API.
"""

from app.main import app

__all__ = ["app"]
