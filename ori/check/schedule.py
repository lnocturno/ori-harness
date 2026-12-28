"""Schedule resource-limited stages after the project has chosen the tasks."""

import concurrent.futures

from .common import say


def run_tasks(tasks, task, *, dependencies):
    """Start each stage once its prerequisite finishes."""
    pending = sorted(tasks, key=lambda name: name not in dependencies.values())
    completed = set()
    active = {}

    with concurrent.futures.ThreadPoolExecutor(len(tasks)) as pool:
        while pending or active:
            for name in pending.copy():
                if name in dependencies and dependencies[name] not in completed:
                    continue
                active[pool.submit(task, name)] = name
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
