"""Closed transport schema names for the internal Assist/Progress boundary."""

from __future__ import annotations


ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA = (
    "assist_public_project_work_delta_request.v3"
)
ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA = (
    "assist_public_project_work_delta_response.v3"
)
WORK_VIEW_TOKEN_SCHEMA = "work_view_token.v1"
PUBLIC_WORK_CONTINUATION_SCHEMA = "public_work_continuation.v1"


__all__ = [
    "ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA",
    "ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA",
    "PUBLIC_WORK_CONTINUATION_SCHEMA",
    "WORK_VIEW_TOKEN_SCHEMA",
]
