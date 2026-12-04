"""Batch packing alias module for the station-wide joint recommendation."""
from .batch import (
    build_context,
    configure,
    hold_all,
    issue,
    optimize,
    plan_batch,
    read,
    rearrange,
    status,
)

recommend_batch = issue
batch_recommendation = read
hold_batch = hold_all
rearrange_batch = rearrange
batch_status = status
solve_batch = optimize

__all__ = [
    "configure", "build_context", "plan_batch", "optimize", "issue",
    "recommend_batch", "read", "batch_recommendation", "status", "batch_status",
    "hold_all", "hold_batch", "rearrange", "rearrange_batch",
]
