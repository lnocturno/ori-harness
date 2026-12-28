"""Schedule resource-limited stages after the project has chosen the tasks."""

import concurrent.futures
import math

from .common import say


def run_tasks(tasks, cpus, fixed_jobs, task, *, dependencies, max_jobs=None):
    """Start each stage once its prerequisite finishes. The slice shares CPU time."""
    for name, count in fixed_jobs.items():
        if type(count) is not int or not 1 <= count <= cpus:
            raise ValueError(f"{name} requested {count} CPUs with a run budget of {cpus:g}")
    limits = max_jobs or {}
    pending = sorted(tasks, key=lambda name: name not in dependencies.values())
    completed = set()
    active = {}

    def pool_size(name):
        if name in fixed_jobs:
            return fixed_jobs[name]
        if limits.get(name) == 1:
            return 1
        # Each tool sizes its pool once. Share the budget among parallel tools
        # released by the same prerequisite, independently of other groups.
        peers = sum(dependencies.get(stage) == dependencies.get(name)
                    and stage not in fixed_jobs and limits.get(stage) != 1 for stage in tasks)
        jobs = math.ceil(cpus / peers)
        return min(jobs, limits.get(name, jobs))

    with concurrent.futures.ThreadPoolExecutor(len(tasks)) as pool:
        while pending or active:
            for name in pending.copy():
                if name in dependencies and dependencies[name] not in completed:
                    continue
                jobs = pool_size(name)
                active[pool.submit(task, name, jobs)] = name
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
                completed.add(active.pop(future))
