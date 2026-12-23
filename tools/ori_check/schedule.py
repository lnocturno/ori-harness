"""Schedule resource-limited stages after the project has chosen the tasks."""

import concurrent.futures
import math

from .common import say


def run_tasks(tasks, cpus, width, fixed_jobs, task, *, dependencies, ram_gib, max_jobs=None,
              shared_budget=False):
    """Launch ready stages in priority order. The run slice owns the CPU budget."""
    for name, count in fixed_jobs.items():
        if type(count) is not int or not 1 <= count <= cpus:
            raise ValueError(f"{name} requested {count} CPUs with a run budget of {cpus}")
    limits = max_jobs or {}
    capacity = 2 * (ram_gib - 1)
    if capacity < 1:
        raise ValueError("the host cannot fit one compiler job")
    # Open dependencies before spending slots on independent leaf tasks.
    pending = sorted(tasks, key=lambda name: name not in dependencies.values())
    completed = set()
    active = {}

    def pool_size(name):
        if name in fixed_jobs:
            return fixed_jobs[name]
        limit = min(cpus, limits.get(name, cpus))
        if shared_budget:
            if limit == 1:
                return 1
            # Each tool sizes its pool once. Share CPUs among peers released by
            # the same dependency. Readers can use the full budget as earlier
            # jobs drain, without spawning a host-sized pool for every tool.
            peers = sum(dependencies.get(stage) == dependencies.get(name)
                        and limits.get(stage) != 1 for stage in tasks if stage not in completed)
            return min(limit, math.ceil(cpus / min(width, peers)))
        running = sum(count for stage, count in active.values()
                      if stage not in fixed_jobs and count > 1)
        ready = [stage for stage in pending
                 if stage not in fixed_jobs and limits.get(stage) != 1
                 and dependencies.get(stage) in completed | {None}]
        pools = max(1, min(len(ready), width - len(active)))
        share = max(1, math.ceil((cpus - running) / pools))
        return min(share, capacity, limit)

    with concurrent.futures.ThreadPoolExecutor(width) as pool:
        while pending or active:
            for name in pending.copy():
                if len(active) == width:
                    break
                if name in dependencies and dependencies[name] not in completed:
                    continue
                jobs = pool_size(name)
                active[pool.submit(task, name, jobs)] = (name, jobs)
                pending.remove(name)
            if not active:
                raise ValueError(f"unresolvable stage dependencies: {pending}")
            done, _ = concurrent.futures.wait(
                active, timeout=60, return_when=concurrent.futures.FIRST_COMPLETED
            )
            if not done:
                say(f"Progress: {len(completed)}/{len(tasks)} stages complete")
            for future in done:
                future.result()
                completed.add(active.pop(future)[0])
