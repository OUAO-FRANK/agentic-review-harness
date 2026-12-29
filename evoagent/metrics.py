import threading
import time
from collections import defaultdict
from contextlib import contextmanager


class Metrics:
    buckets = (0.01, 0.1, 0.5, 1, 2, 5, 15, 30, 60, 120, 300, 900)

    def __init__(self):
        self._lock = threading.Lock()
        self.counters = defaultdict(float)
        self.duration_sum = defaultdict(float)
        self.duration_count = defaultdict(int)
        self.distribution = defaultdict(lambda: [0] * len(self.buckets))

    def inc(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            self.counters[name] += value

    @contextmanager
    def timer(self, name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            self.observe(name, time.monotonic() - started)

    def observe(self, name, elapsed):
        with self._lock:
            self.duration_sum[name] += elapsed
            self.duration_count[name] += 1
            counts = self.distribution[name]
            for i, limit in enumerate(self.buckets):
                if elapsed <= limit:
                    counts[i] += 1

    def prometheus(self) -> str:
        with self._lock:
            lines = []
            for name, value in sorted(self.counters.items()):
                lines.extend(["# TYPE evoagent_%s counter" % name, "evoagent_%s %s" % (name, value)])
            for name, value in sorted(self.duration_sum.items()):
                base = f"evoagent_{name}_seconds"
                lines.append(f"# TYPE {base} histogram")
                for limit, count in zip(self.buckets, self.distribution[name], strict=True):
                    lines.append(f'{base}_bucket{{le="{limit}"}} {count}')
                lines.extend([
                    f'{base}_bucket{{le="+Inf"}} {self.duration_count[name]}',
                    "evoagent_%s_seconds_sum %s" % (name, value),
                    "evoagent_%s_seconds_count %s" % (name, self.duration_count[name]),
                ])
        return "\n".join(lines) + "\n"


metrics = Metrics()

