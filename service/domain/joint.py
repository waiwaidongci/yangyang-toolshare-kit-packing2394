"""Joint (multi-event) packing entry point.

The implementation lives in :mod:`service.domain.batch`; this module is a
stable import alias for callers that think of the feature as joint packing.
"""
from .batch import (
    MAX_REQUESTS,
    build_context,
    configure,
    history,
    hold_all as hold_batch,
    issue as recommend,
    issue as recommend_batch,
    optimize as solve,
    optimize as solve_batch,
    plan_batch,
    read as read_batch,
    rearrange as rearrange_batch,
    status as batch_status,
)

__all__ = [
    "configure", "build_context", "plan_batch", "optimize", "solve", "solve_batch",
    "issue", "recommend", "recommend_batch", "read", "read_batch", "status",
    "batch_status", "history", "hold_all", "hold_batch", "rearrange",
    "rearrange_batch", "MAX_REQUESTS",
]
