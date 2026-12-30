"""Run review assignments with bounded concurrency between groups."""

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event
from typing import TypeVar


_Result = TypeVar("_Result")


class GroupWorkerPool:
    def __init__(self, max_concurrent_groups: int = 2):
        if type(max_concurrent_groups) is not int or max_concurrent_groups < 1:
            raise ValueError("max_concurrent_groups must be a positive integer")
        self.max_concurrent_groups = max_concurrent_groups

    def run(self, assignments: Iterable[dict], worker: Callable[[dict], _Result]) -> Iterator[_Result]:
        """Yield in first-seen group order and preserve assignment order within each group."""
        work = list(assignments)
        order = deque(dict.fromkeys(item["group_id"] for item in work))
        ready = {}
        for group_id, results in self.run_groups(work, worker, Event()):
            ready[group_id] = results
            while order and order[0] in ready:
                yield from ready.pop(order.popleft())

    def run_groups(
        self, assignments: Iterable[dict], worker: Callable[[dict], _Result], stop: Event,
    ) -> Iterator[tuple[str, list[_Result]]]:
        """Bound outstanding work and drain started workers when the shared budget runs out."""
        groups: dict[str, list[dict]] = {}
        for assignment in assignments:
            groups.setdefault(assignment["group_id"], []).append(assignment)

        def run_group(group: list[dict]) -> list[_Result]:
            results = []
            for assignment in group:
                if stop.is_set():
                    break
                results.append(worker(assignment))
            return results

        pending = iter(groups.items())
        active = {}
        with ThreadPoolExecutor(max_workers=self.max_concurrent_groups) as executor:
            while True:
                while len(active) < self.max_concurrent_groups and not stop.is_set():
                    entry = next(pending, None)
                    if entry is None:
                        break
                    group_id, group = entry
                    active[executor.submit(run_group, group)] = group_id
                if not active:
                    return
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    group_id = active.pop(future)
                    results = future.result()
                    if results:
                        yield group_id, results
