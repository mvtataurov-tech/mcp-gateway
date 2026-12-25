"""Shared helpers for the distributed suite.

Cross-pod delivery (real Redis pub/sub, heartbeat ticks) needs real I/O hops,
so assertions poll with :func:`eventually` instead of ``sleep(0)`` yields.
"""

from __future__ import annotations

import asyncio
import time


async def eventually(predicate, timeout_s: float = 8.0) -> bool:
    """Poll ``predicate()`` every 20ms until true or the deadline passes."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


async def wait_for_single_leader(pods, timeout_s: float = 8.0):
    """Poll until exactly one pod reports leadership; returns it or raises."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        leaders = [pod for pod in pods if pod.is_leader]
        if len(leaders) == 1:
            return leaders[0]
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"expected exactly one leader, got {[p.pod_id for p in pods if p.is_leader]}"
    )
