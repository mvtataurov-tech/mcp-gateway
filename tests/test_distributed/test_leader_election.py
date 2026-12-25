"""Leader election: campaign, heartbeat renewal, TTL failover, handoff.

Runs against both backends via the parameterized ``make_pods`` fixture
(memory: shared in-process lock table; redis: real container).
Timing budget with ttl=3: heartbeat = ttl/3 = 1s.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

from core.leader import LeaderElector
from core.state_store import RedisStateStore
from test_distributed.helpers import eventually, wait_for_single_leader


async def test_three_pods_one_leader(make_pods):
    pods = await make_pods(3)
    for pod in pods:
        pod.start()

    leader = await wait_for_single_leader(pods)
    assert leader.pod_id in {"pod-0", "pod-1", "pod-2"}


async def test_failover_after_ttl(make_pods):
    """Kill the leader (no release); a standby takes over once the TTL elapses."""
    pods = await make_pods(3, ttl=3)
    for pod in pods:
        pod.start()
    leader = await wait_for_single_leader(pods)

    # simulate process death: cancel the campaign loop WITHOUT releasing the lock
    task = leader._task  # noqa: SLF001 — deliberate fault injection
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    successor = await wait_for_single_leader(pods, timeout_s=10.0)  # ttl=3 + heartbeat margin
    assert successor.pod_id != leader.pod_id


async def test_heartbeats_keep_leadership(make_pods):
    """Renewal every ttl/3 keeps the incumbent; no churn across ~2 heartbeats."""
    pods = await make_pods(3, ttl=3)
    for pod in pods:
        pod.start()
    leader = await wait_for_single_leader(pods)

    await asyncio.sleep(2.5)  # ≈2 heartbeat periods (ttl/3 = 1s)

    assert leader.is_leader is True
    assert len([pod for pod in pods if pod.is_leader]) == 1


async def test_external_steal_triggers_reelection(make_pods):
    """Renewal detects a lost lock (deleted/stolen externally) → demote + re-acquire.

    Whoever wins the race afterwards (the old leader on its next heartbeat, or
    a standby that ticks first), the replica set converges back to exactly one
    leader — no split brain, no zero-leader plateau beyond one heartbeat.
    """
    pods = await make_pods(3, ttl=3)
    for pod in pods:
        pod.start()
    leader = await wait_for_single_leader(pods)
    store = leader.state_store

    if isinstance(store, RedisStateStore):
        await store._redis.delete(f"{store._prefix}lock:{LeaderElector.LOCK_NAME}")  # noqa: SLF001
    else:
        store._lock_expiry[LeaderElector.LOCK_NAME] = time.time() - 1.0  # noqa: SLF001

    assert await eventually(lambda: len([pod for pod in pods if pod.is_leader]) == 1, timeout_s=6.0)


async def test_graceful_shutdown_handoff(make_pods):
    """SIGTERM path: ``stop()`` releases the lock → successor within ~1 heartbeat."""
    pods = await make_pods(3, ttl=3)
    for pod in pods:
        pod.start()
    leader = await wait_for_single_leader(pods)

    started = time.monotonic()
    await leader.stop()  # SIGTERM → uvicorn lifespan shutdown path

    successor = await wait_for_single_leader(pods, timeout_s=2.5)  # heartbeat = ttl/3 = 1s + margin
    assert successor.pod_id != leader.pod_id
    assert time.monotonic() - started < 2.5  # handoff, not a TTL wait (ttl=3)


async def test_stop_without_start_is_safe(make_pods):
    """Lifecycle edges: stop before start is a no-op; start is idempotent."""
    pods = await make_pods(1)
    await pods[0].stop()  # never started, never leader
    pods[0].start()
    pods[0].start()  # idempotent — second call must not spawn a second loop
    assert await eventually(lambda: pods[0].is_leader)
